package bb.edu.cimh.sia.data

import kotlinx.coroutines.flow.StateFlow

/**
 * The signed-in session, however the person signed in: [SessionManager] (password login in the app,
 * `AUTH_MODE` own) or [SuiteSession] (the suite's sign-in service, in the browser). A build has one of the two.
 */
interface UserSession {
    val state: StateFlow<SessionState>

    /** What goes out as `Authorization: Bearer`: an access token (own) or the session handle (suite). */
    val bearer: String?

    /** App start: resume the stored session, or show the sign-in screen. */
    suspend fun restore()

    /** For background work (the scan queue): true when calls can be made as the signed-in user. */
    suspend fun ensureAccessToken(): Boolean

    /** Forgets the session here and ends it on the server. A page to open in the browser next, or null. */
    suspend fun logout(): String?
}
