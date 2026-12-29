/**
 * The logged-in account (cookies hold the tokens; JS never sees them). Loaded once at start-up via GET /me.
 * Admins without MFA may only use the MFA setup endpoints, /me and logout (API: 403 MFA_REQUIRED), so
 * `needsMfaSetup` sends them to MFA setup first.
 *
 * Suite mode (`auth-mode.ts`): the session service's cookie stands for the tokens. There is no password login,
 * no refresh and no MFA setup here; logout answers with the sign-in service's sign-out page, which is followed.
 */
import { readCookie } from '@cimh/web-api'
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { type Account, ApiError, call, identity, onSessionExpired, refreshSession } from './api'
import { browser, signOutTarget, suiteMode } from './auth-mode'
import { clearDrafts } from './draft'

export type LoginOutcome =
  | { kind: 'ok'; account: Account }
  | { kind: 'mfa' } // admin with MFA: ask for the 6-digit code and log in again
  /** `retryAfter`: seconds until a locked account (ACCOUNT_LOCKED) unlocks. */
  | { kind: 'blocked'; code: string; message: string; retryAfter?: number }

/** Account-state codes from POST /auth/login (APD §2). Anything else is thrown. */
export const BLOCKING_CODES = new Set([
  'ACCOUNT_PENDING_VERIFICATION',
  'ACCOUNT_PENDING_APPROVAL',
  'ACCOUNT_REJECTED',
  'ACCOUNT_SUSPENDED',
  'ACCOUNT_LOCKED',
])

let dropping: Promise<void> | null = null
/**
 * Suite mode, after a 401: the browser still sends the ended session's cookie (scripts cannot remove it), and
 * every call with it is refused, public pages' too. Logout clears the cookies; its answer is not followed (the
 * person did not ask to sign out of the sign-in service). One call at a time, however many 401s arrive.
 */
function dropEndedSession(): Promise<void> {
  if (!suiteMode()) return Promise.resolve()
  dropping ??= Promise.resolve()
    .then(() => identity.POST('/auth/logout', {}))
    .then(
      () => undefined,
      () => undefined,
    )
    .finally(() => {
      dropping = null
    })
  return dropping
}

export const useSession = defineStore('session', () => {
  const account = ref<Account | null>(null)
  const loaded = ref(false)
  let loading: Promise<void> | null = null

  const isLoggedIn = computed(() => account.value !== null)
  const isAdmin = computed(() => account.value?.role === 'admin')
  const isStaff = computed(() => account.value?.role === 'staff' || isAdmin.value)
  const isCimh = computed(() => account.value?.isCimh === true)
  /** Customers: role user and not @cimh.edu.bb (those can browse but never request). */
  const isCustomer = computed(() => account.value?.role === 'user' && !isCimh.value)
  // Suite mode: two-step verification belongs to the sign-in service (this application's copy is never set).
  const needsMfaSetup = computed(() => !suiteMode() && isAdmin.value && account.value?.mfaEnabled !== true)
  const displayName = computed(() =>
    account.value ? `${account.value.firstname} ${account.value.lastname}`.trim() : '',
  )

  function load(force = false): Promise<void> {
    if (loaded.value && !force) return Promise.resolve()
    // No csrf_token cookie = nobody signed in on this browser: identity sets it with every session (same
    // lifetime as the refresh cookie) and refuses a web refresh without it, so /me and /auth/refresh could
    // only answer 401. Skipping them keeps a visitor's console free of errors (Lighthouse best practices).
    if (!readCookie('csrf_token')) {
      account.value = null
      loaded.value = true
      return Promise.resolve()
    }
    // A quiet probe: an anonymous visitor is not an "expired session", so no expiry handlers fire here.
    // An expired access token with a valid refresh cookie is refreshed once.
    const me = () => call(() => identity.GET('/me'), { refresh: false })
    loading ??= me()
      .catch(async (e: unknown) => {
        if (e instanceof ApiError && e.status === 401 && (await refreshSession())) return me()
        throw e
      })
      .then((a) => {
        account.value = a
        loaded.value = true
      })
      .catch(async (e: unknown) => {
        // No answer (503, network): it is still not known who this is, so `loaded` stays false and the next
        // load() asks again. The session may well be alive.
        if (!(e instanceof ApiError && (e.status === 401 || e.status === 403))) throw e
        account.value = null
        loaded.value = true
        if (e.status === 401) await dropEndedSession()
      })
      .finally(() => {
        loading = null
      })
    return loading
  }

  async function login(email: string, password: string, totp?: string): Promise<LoginOutcome> {
    try {
      const res = await call(
        () => identity.POST('/auth/login', { body: { email, password, client: 'web', ...(totp ? { totp } : {}) } }),
        { refresh: false },
      )
      account.value = res.account
      loaded.value = true
      return { kind: 'ok', account: res.account }
    } catch (e) {
      if (e instanceof ApiError && e.status === 403) {
        if (e.code === 'MFA_REQUIRED') return { kind: 'mfa' }
        if (e.code && BLOCKING_CODES.has(e.code)) return { kind: 'blocked', code: e.code, message: e.message, retryAfter: e.retryAfter }
      }
      throw e
    }
  }

  async function logout(): Promise<void> {
    let next: string | undefined
    try {
      const res: unknown = await call(() => identity.POST('/auth/logout', {}), { refresh: false })
      // Suite mode answers 200 `{redirectTo}`: the sign-in service's own sign-out page.
      if (suiteMode() && res && typeof res === 'object') next = signOutTarget((res as { redirectTo?: unknown }).redirectTo)
    } catch {
      // Logging out must always succeed locally; the session expires on its own.
    }
    account.value = null
    clearDrafts() // unsaved form copies must not outlive the person's session on a shared PC
    if (next) browser.go(next)
  }

  function set(a: Account) {
    account.value = a
  }

  onSessionExpired(() => {
    account.value = null
    void dropEndedSession()
  })

  return {
    account,
    loaded,
    isLoggedIn,
    isAdmin,
    isStaff,
    isCimh,
    isCustomer,
    needsMfaSetup,
    displayName,
    load,
    login,
    logout,
    set,
  }
})
