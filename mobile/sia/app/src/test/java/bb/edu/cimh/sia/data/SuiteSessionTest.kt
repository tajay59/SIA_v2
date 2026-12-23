package bb.edu.cimh.sia.data

import bb.edu.cimh.sia.data.queue.DrainResult
import bb.edu.cimh.sia.data.queue.FakeDao
import bb.edu.cimh.sia.data.queue.ScanOutcome
import bb.edu.cimh.sia.data.queue.ScanQueue
import bb.edu.cimh.sia.data.queue.ScanSender
import bb.edu.cimh.sia.data.queue.ScanStatus
import bb.edu.cimh.sia.data.queue.Sent
import kotlinx.coroutines.runBlocking
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.HttpUrl.Companion.toHttpUrl
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class SuiteSessionTest {
    private val server = MockWebServer()
    private val store = InMemoryTokenStore()
    private val pending = InMemoryTokenStore()
    private lateinit var session: SuiteSession
    private lateinit var userApi: IdentityApi

    @Before
    fun setUp() {
        server.start()
        session = newProcess()
    }

    @After
    fun tearDown() = server.close()

    /** The app started again: same storage, nothing in memory. */
    private fun newProcess(): SuiteSession {
        val base = server.url("/").toString()
        val http = baseHttpClient()
        val s = SuiteSession(SuiteAuthApi(base, http), store, pending, LINK.toHttpUrl())
        userApi = IdentityApi(base, suiteHttpClient(http, s))
        return s
    }

    private fun json(status: Int, body: String) =
        MockResponse.Builder().code(status).addHeader("Content-Type", "application/json").body(body).build()

    private fun account(id: String = "U1", role: String = "staff") = json(
        200,
        """{"id":"$id","firstname":"Sam","lastname":"Staff","email":"s@example.org","role":"$role","status":"ACTIVE"}""",
    )

    private fun handle(value: String) = json(200, """{"sessionHandle":"$value","expiresAt":"2027-01-01T00:00:00.000Z"}""")

    private fun ended() = json(401, """{"status":401,"code":"SESSION_ENDED","detail":"The session has ended"}""")

    private fun signIn(id: String = "U1", value: String = "H1") = runBlocking {
        val state = session.begin()!!.toHttpUrl().queryParameter("state")
        server.enqueue(handle(value))
        server.enqueue(account(id))
        session.complete("$LINK?code=C1&state=$state")
        server.takeRequest()
        server.takeRequest()
        assertTrue(session.state.value is SessionState.SignedIn)
    }

    @Test
    fun `sign-in opens the browser with a challenge and trades the code for a handle`() = runBlocking {
        session.restore()
        assertEquals(SessionState.SignedOut, session.state.value)
        val start = session.begin()!!.toHttpUrl()
        assertEquals("/api/identity/v1/auth/mobile/start", start.encodedPath)
        assertEquals("S256", start.queryParameter("code_challenge_method"))
        assertEquals(43, start.queryParameter("code_challenge")!!.length)
        assertEquals(0, server.requestCount) // the browser goes there, not the app

        server.enqueue(handle("H1"))
        server.enqueue(account())
        session.complete("$LINK?code=C1&state=${start.queryParameter("state")}")

        val exchange = server.takeRequest()
        assertEquals("/api/identity/v1/auth/mobile/exchange", exchange.url.encodedPath)
        val sent = ApiJson.decodeFromString(ExchangeRequest.serializer(), exchange.body!!.utf8())
        assertEquals("C1", sent.code)
        assertEquals(start.queryParameter("code_challenge"), SuiteSession.challengeOf(sent.codeVerifier))
        assertFalse(start.toString().contains(sent.codeVerifier))
        assertEquals("Bearer H1", server.takeRequest().headers["Authorization"])
        assertEquals("U1", (session.state.value as SessionState.SignedIn).account.id)
        assertEquals("H1", store.load())
        assertNull(pending.load())
    }

    @Test
    fun `the challenge is S256 of the verifier (RFC 7636 appendix B)`() {
        assertEquals(
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            SuiteSession.challengeOf("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
        )
    }

    @Test
    fun `the way back works after Android ended the app`() = runBlocking {
        val state = session.begin()!!.toHttpUrl().queryParameter("state")
        session = newProcess()
        server.enqueue(handle("H1"))
        server.enqueue(account())
        session.complete("$LINK?code=C1&state=$state")
        session.restore() // the screen starts at the same time: nothing more to do
        assertTrue(session.state.value is SessionState.SignedIn)
        assertEquals(2, server.requestCount)
    }

    @Test
    fun `a link this phone did not ask for changes nothing`() = runBlocking {
        session.restore()
        val state = session.begin()!!.toHttpUrl().queryParameter("state")
        for (link in listOf(
            null,
            "not a link",
            "$LINK?code=C1",
            "$LINK?code=C1&state=other",
            "https://evil.example/app/signed-in?code=C1&state=$state",
            "https://sia.example/other?code=C1&state=$state",
        )) {
            session.complete(link)
            assertEquals(SessionState.Ended(SuiteSession.NOT_OURS), session.state.value)
        }
        assertEquals(0, server.requestCount)
        // The real one still works, once.
        server.enqueue(handle("H1"))
        server.enqueue(account())
        session.complete("$LINK?code=C1&state=$state")
        assertTrue(session.state.value is SessionState.SignedIn)
        session.complete("$LINK?code=C1&state=$state")
        assertTrue(session.state.value is SessionState.SignedIn)
        assertEquals(2, server.requestCount)
    }

    @Test
    fun `each sign-in has its own verifier and state`() = runBlocking {
        val a = session.begin()!!.toHttpUrl()
        val b = session.begin()!!.toHttpUrl()
        assertNotEquals(a.queryParameter("state"), b.queryParameter("state"))
        assertNotEquals(a.queryParameter("code_challenge"), b.queryParameter("code_challenge"))
    }

    @Test
    fun `errors from the sign-in are said in plain words`() = runBlocking {
        for ((error, text) in listOf(
            "no_access" to "Your account has no access to SIA. Ask an administrator.",
            "unavailable" to SuiteSession.UNAVAILABLE,
            "signin_failed" to SuiteSession.FAILED,
        )) {
            val state = session.begin()!!.toHttpUrl().queryParameter("state")
            session.complete("$LINK?error=$error&state=$state")
            assertEquals(SessionState.Ended(text), session.state.value)
        }
        val state = session.begin()!!.toHttpUrl().queryParameter("state")
        server.enqueue(json(400, """{"status":400,"code":"SIGNIN_FAILED"}"""))
        session.complete("$LINK?code=C1&state=$state")
        assertEquals(SessionState.Ended(SuiteSession.FAILED), session.state.value)
        assertNull(store.load())
    }

    @Test
    fun `a 401 signs out without a refresh call`() = runBlocking {
        signIn()
        server.enqueue(ended())
        val failed = runCatching { userApi.me() }.exceptionOrNull()
        assertTrue(failed is ApiException && failed.status == 401)
        assertEquals("Bearer H1", server.takeRequest().headers["Authorization"])
        assertEquals(3, server.requestCount)
        assertEquals(SessionState.Ended(SuiteSession.ENDED), session.state.value)
        assertNull(store.load())
        assertNull(session.bearer)
    }

    @Test
    fun `a late 401 of an older session does not end the new one`() = runBlocking {
        signIn(value = "H2")
        session.ended("H1")
        assertTrue(session.state.value is SessionState.SignedIn)
        assertEquals("H2", store.load())
    }

    @Test
    fun `app start resumes the stored handle, or says that it ended`() = runBlocking {
        store.save("H1")
        server.enqueue(account())
        session.restore()
        assertTrue(session.state.value is SessionState.SignedIn)

        session = newProcess()
        server.enqueue(ended())
        session.restore()
        assertEquals(SessionState.Ended(SuiteSession.ENDED), session.state.value)
        assertNull(store.load())
    }

    @Test
    fun `starting without a network keeps the handle and the button tries it again`() = runBlocking {
        store.save("H1")
        server.enqueue(MockResponse.Builder().onRequestStart(mockwebserver3.SocketEffect.CloseSocket()).build())
        session.restore()
        assertEquals(SessionState.Ended(SessionManager.OFFLINE), session.state.value)
        assertEquals("H1", store.load())
        server.enqueue(account())
        assertNull(session.begin()) // no browser needed
        assertTrue(session.state.value is SessionState.SignedIn)
    }

    @Test
    fun `customers are refused and their session is closed`() = runBlocking {
        val state = session.begin()!!.toHttpUrl().queryParameter("state")
        server.enqueue(handle("H1"))
        server.enqueue(account(role = "user"))
        server.enqueue(json(200, """{"redirectTo":"https://signin.example/logout"}"""))
        session.complete("$LINK?code=C1&state=$state")
        assertEquals(SessionState.Ended(SuiteSession.STAFF_ONLY), session.state.value)
        assertNull(store.load())
        repeat(2) { server.takeRequest() }
        assertEquals("/api/identity/v1/auth/mobile/sign-out", server.takeRequest().url.encodedPath)
    }

    @Test
    fun `sign-out ends the session here and there and names the page to open`() = runBlocking {
        signIn()
        server.enqueue(json(200, """{"redirectTo":"https://signin.example/logout?client_id=sia"}"""))
        assertEquals("https://signin.example/logout?client_id=sia", session.logout())
        val sent = server.takeRequest()
        assertEquals("""{"sessionHandle":"H1"}""", sent.body!!.utf8())
        assertNull(sent.headers["Authorization"])
        assertEquals(SessionState.SignedOut, session.state.value)

        signIn()
        server.close()
        assertNull(session.logout())
        assertEquals(SessionState.SignedOut, session.state.value)
        assertNull(store.load())
    }

    @Test
    fun `queued scans outlive the session and go out only for the same account`() = runBlocking {
        val dao = FakeDao()
        val sent = mutableListOf<String>()
        val queue = ScanQueue(
            dao = dao,
            sender = ScanSender { s ->
                userApi.me() // stands for the scan call: it answers what the server is told to
                sent += s.unit
                Sent()
            },
            accountId = { (session.state.value as? SessionState.SignedIn)?.account?.id },
            ensureSession = { session.ensureAccessToken() },
            newKey = { "k" },
            now = { 1L },
            schedule = {},
        )
        signIn(id = "U1")
        server.enqueue(ended())
        assertEquals(ScanOutcome.Queued, queue.stow("UNIT1", "SHELF"))
        assertEquals(SessionState.Ended(SuiteSession.ENDED), session.state.value)
        assertEquals(ScanStatus.PENDING, dao.rows.values.single().status)
        assertEquals(DrainResult.NO_SESSION, queue.drain())
        server.takeRequest()

        signIn(id = "U2", value = "H2") // someone else: nothing of theirs to send
        assertEquals(DrainResult.EMPTY, queue.drain())
        assertTrue(sent.isEmpty())
        assertEquals(1, dao.rows.size)
        server.enqueue(json(200, "{}"))
        session.logout()
        server.takeRequest()

        signIn(id = "U1", value = "H3")
        server.enqueue(account("U1"))
        assertEquals(DrainResult.EMPTY, queue.drain())
        assertEquals(listOf("UNIT1"), sent)
        assertTrue(dao.rows.isEmpty())
    }

    private companion object {
        const val LINK = "https://sia.example/app/signed-in"
    }
}
