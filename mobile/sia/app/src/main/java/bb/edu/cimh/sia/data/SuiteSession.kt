package bb.edu.cimh.sia.data

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.Serializable
import kotlinx.serialization.serializer
import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64

/** The mobile sign-in routes of identity-svc (identity.openapi.yaml `/auth/mobile/...`), plus `/me` for a handle. */
class SuiteAuthApi(baseUrl: String, client: OkHttpClient) {
    private val api = ApiClient(baseUrl, "identity", client)

    fun startUrl(challenge: String, state: String): HttpUrl = api.url(
        "auth/mobile/start",
        "code_challenge" to challenge,
        "code_challenge_method" to "S256",
        "state" to state,
    )

    suspend fun exchange(code: String, verifier: String): ExchangeResponse =
        api.post(api.url("auth/mobile/exchange"), ExchangeRequest(code, verifier), serializer(), serializer())

    suspend fun signOut(handle: String): SignOutResponse =
        api.post(api.url("auth/mobile/sign-out"), SignOutRequest(handle), serializer(), serializer())

    suspend fun me(handle: String): Account {
        val request = Request.Builder().url(api.url("me")).header("Authorization", "Bearer $handle").build()
        return api.execute(request) { ApiJson.decodeFromString(serializer<Account>(), it.body.string()) }
    }
}

@Serializable
data class ExchangeRequest(val code: String, val codeVerifier: String)

@Serializable
data class ExchangeResponse(val sessionHandle: String, val expiresAt: String? = null)

@Serializable
data class SignOutRequest(val sessionHandle: String)

@Serializable
data class SignOutResponse(val redirectTo: String? = null)

/** A sign-in the browser is busy with. Stored (sealed), because Android may end the app in the meantime. */
@Serializable
data class PendingSignIn(val verifier: String, val state: String)

/**
 * M-01 through the suite's sign-in service. The system browser does the signing in; the app keeps only a session
 * handle ([store], sealed like today's refresh token) and sends it as Bearer. There is no refresh: the session
 * lasts a week from the sign-in, and a 401 means signing in again.
 *
 * 1. [begin] stores a PKCE verifier and a random state and returns the address to open.
 * 2. The browser comes back to [appLink] with that state and a one-time code; [complete] trades code + verifier
 *    for the handle. The code is useless to another app: it does not have the verifier.
 *
 * Scans in the offline queue are not touched by any of this: they wait for the same account.
 */
class SuiteSession(
    private val api: SuiteAuthApi,
    private val store: TokenStore,
    private val pending: TokenStore,
    private val appLink: HttpUrl,
    private val random: SecureRandom = SecureRandom(),
) : UserSession {
    private val _state = MutableStateFlow<SessionState>(SessionState.Unknown)
    override val state: StateFlow<SessionState> = _state.asStateFlow()

    @Volatile
    private var handle: String? = null
    override val bearer: String? get() = handle

    private val mutex = Mutex()

    override suspend fun restore() = mutex.withLock {
        // The way back from the browser may have been faster (or have failed with a message to show).
        if (_state.value == SessionState.Unknown) resume()
    }

    /**
     * The sign-in button. The address to open in the browser, or null when there is a stored session to go on with
     * (the app had started without a network).
     */
    suspend fun begin(): String? = mutex.withLock {
        if (store.load() != null) {
            resume()
            // Signed in after all, or still no network: a browser would not help (the state says so).
            if (_state.value.let { it is SessionState.SignedIn || it == SessionState.Ended(SessionManager.OFFLINE) }) return null
        }
        val next = PendingSignIn(verifier = token(64), state = token(32))
        pending.save(ApiJson.encodeToString(serializer<PendingSignIn>(), next))
        return api.startUrl(challengeOf(next.verifier), next.state).toString()
    }

    /** The browser came back: [link] is the address the app was opened with. */
    suspend fun complete(link: String?) = mutex.withLock {
        val url = link?.toHttpUrlOrNull()
        val waiting = pending.load()?.let { text ->
            runCatching { ApiJson.decodeFromString(serializer<PendingSignIn>(), text) }.getOrNull()
        }
        if (url == null || waiting == null || !isOurs(url) || !same(url.queryParameter("state"), waiting.state)) {
            // Not the sign-in this phone started (a link from somewhere else, or the same one again). It must not
            // disturb a session or a sign-in under way.
            if (_state.value.let { it == SessionState.SignedOut || it is SessionState.Ended }) {
                _state.value = SessionState.Ended(NOT_OURS)
            }
            return@withLock
        }
        pending.clear() // used up, whatever happens next
        val code = url.queryParameter("code")
        if (code == null) {
            _state.value = SessionState.Ended(messageFor(url.queryParameter("error")))
            return@withLock
        }
        _state.value = SessionState.Unknown
        try {
            store.save(api.exchange(code, waiting.verifier).sessionHandle)
        } catch (e: ApiException) {
            _state.value = SessionState.Ended(FAILED)
            return@withLock
        } catch (e: NetworkException) {
            _state.value = SessionState.Ended(SessionManager.OFFLINE)
            return@withLock
        }
        resume()
    }

    override suspend fun ensureAccessToken(): Boolean {
        if (state.value == SessionState.Unknown) restore()
        return handle != null
    }

    /** A call made with [sent] was answered 401: that session is over. Queued scans stay. */
    fun ended(sent: String) {
        synchronized(this) {
            if (handle != sent) return // an older session's call, answered late
            end(SessionState.Ended(ENDED))
        }
    }

    /** Ends the session here first: signing out works without a network. */
    override suspend fun logout(): String? {
        val old = mutex.withLock {
            (handle ?: store.load()).also {
                pending.clear()
                end(SessionState.SignedOut)
            }
        } ?: return null
        return signOutOnServer(old)
    }

    /** The handle in [store], checked with the server. */
    private suspend fun resume() {
        val stored = store.load() ?: run {
            _state.value = SessionState.SignedOut
            return
        }
        try {
            val account = api.me(stored)
            if (account.isStaff) {
                handle = stored
                _state.value = SessionState.SignedIn(account)
            } else {
                end(SessionState.Ended(STAFF_ONLY))
                signOutOnServer(stored)
            }
        } catch (e: ApiException) {
            if (e.status == 401) end(SessionState.Ended(ENDED)) else _state.value = SessionState.Ended(UNAVAILABLE)
        } catch (e: NetworkException) {
            // Keep the handle: the sign-in button (or the next start) tries it again.
            _state.value = SessionState.Ended(SessionManager.OFFLINE)
        }
    }

    private suspend fun signOutOnServer(old: String): String? = withTimeoutOrNull(SIGN_OUT_TIMEOUT_MS) {
        runCatching { api.signOut(old).redirectTo }.getOrNull()?.takeIf { it.toHttpUrlOrNull() != null }
    }

    private fun end(next: SessionState) = synchronized(this) {
        handle = null
        store.clear()
        _state.value = next
    }

    private fun isOurs(url: HttpUrl): Boolean =
        url.scheme == appLink.scheme && url.host == appLink.host && url.port == appLink.port &&
            url.encodedPath == appLink.encodedPath

    private fun token(bytes: Int): String =
        Base64.getUrlEncoder().withoutPadding().encodeToString(ByteArray(bytes).also(random::nextBytes))

    companion object {
        const val ENDED = "Your sign-in has ended. Please sign in again: SIA Mobile asks for this once a week. " +
            "Scans that were not sent are kept."
        const val NOT_OURS = "That sign-in was not started here. Press Sign in to start again."
        const val FAILED = "Sign-in was not completed. Please try again."
        const val UNAVAILABLE = "Sign-in is not available right now. Try again in a moment."
        const val STAFF_ONLY = "This app is for CIMH staff. Customers request items in the CIMH Stores web shop."
        private const val SIGN_OUT_TIMEOUT_MS = 5_000L

        /** RFC 7636 S256. */
        fun challengeOf(verifier: String): String = Base64.getUrlEncoder().withoutPadding()
            .encodeToString(MessageDigest.getInstance("SHA-256").digest(verifier.toByteArray(Charsets.US_ASCII)))

        private fun same(a: String?, b: String): Boolean =
            a != null && MessageDigest.isEqual(a.toByteArray(), b.toByteArray())

        /** `error` codes of `/auth/callback`. */
        private fun messageFor(error: String?): String = when (error) {
            "access_denied", "no_access" -> "Your account has no access to SIA. Ask an administrator."
            "account_conflict" -> "Another account uses your email address. Ask an administrator."
            "unavailable" -> UNAVAILABLE
            else -> FAILED
        }
    }
}

/** Suite mode: no refresh, so a 401 on a call made with the session's handle ends the session. */
class SessionEndedInterceptor(private val session: SuiteSession) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val response = chain.proceed(chain.request())
        if (response.code == 401) {
            response.request.header("Authorization")?.removePrefix("Bearer ")?.let(session::ended)
        }
        return response
    }
}

fun suiteHttpClient(base: OkHttpClient, session: SuiteSession): OkHttpClient = base.newBuilder()
    .addInterceptor(BearerInterceptor(session))
    .addInterceptor(SessionEndedInterceptor(session))
    .build()
