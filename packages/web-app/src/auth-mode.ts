/**
 * Who signs people in: one build setting, `VITE_AUTH_MODE`.
 *   own   (default; dev, CI, staging)  this application's own pages and POST /auth/login, as before.
 *   suite                              the suite's sign-in service, reached through identity-svc's session
 *                                      service: a full page navigation to GET /auth/login?app=…, which comes
 *                                      back with the session cookie (or to /login?error=<code>).
 * Read at call time (no import-time work: the package is `sideEffects`-free); Vite inlines the value, so the
 * unused mode's branches drop out of each build.
 */
export type AuthMode = 'own' | 'suite'
export type AppId = 'shop' | 'sia'

export const authMode = (): AuthMode => (import.meta.env.VITE_AUTH_MODE === 'suite' ? 'suite' : 'own')
export const suiteMode = (): boolean => authMode() === 'suite'

/** identity-svc's sign-in entry (web-api `BASE.identity`; written out so this module imports nothing). */
export const SIGN_IN_PATH = '/api/identity/v1/auth/login'
/** The session service refuses a longer `returnTo` (422 on a full page load), so a longer one is left out. */
export const RETURN_TO_MAX = 512

const samePath = (v: string): boolean => v.startsWith('/') && !v.startsWith('//') && !v.includes('\\')

/** Where "Sign in" and "Sign up" send the browser in suite mode. `returnTo`: a path of this app, or nothing. */
export function signInUrl(app: AppId, returnTo?: unknown): string {
  const v = Array.isArray(returnTo) ? returnTo[0] : returnTo
  const query = new URLSearchParams({ app })
  if (typeof v === 'string' && v !== '/' && v.length <= RETURN_TO_MAX && samePath(v)) query.set('returnTo', v)
  return `${SIGN_IN_PATH}?${query.toString()}`
}

/** The sign-out page POST /auth/logout names in suite mode: followed only when it is a web address. */
export function signOutTarget(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined
  try {
    const url = new URL(value)
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : undefined
  } catch {
    return undefined
  }
}

/** Why a sign-in did not finish (`/login?error=<code>`, set by the session service). */
export const SIGN_IN_ERRORS: Readonly<Record<string, string>> = {
  access_denied: 'Sign-in was cancelled or refused. Try again when you are ready.',
  no_access: 'Your account has no access to this application. If you have just signed up, an administrator still has to approve the account.',
  account_conflict: 'Another account here already uses your email address, so you could not be signed in. Ask CIMH to sort it out.',
  unavailable: 'The sign-in service is not answering at the moment. Try again in a few minutes.',
  signin_failed: 'Sign-in could not be completed. Start again.',
}

/** The message for `?error=`; nothing without a code, the general message for a code this build does not know. */
export function signInError(code: unknown): string | undefined {
  const v = Array.isArray(code) ? code[0] : code
  if (typeof v !== 'string' || !v) return undefined
  return Object.hasOwn(SIGN_IN_ERRORS, v) ? SIGN_IN_ERRORS[v] : SIGN_IN_ERRORS.signin_failed
}

// Neutral placeholders: every suite build sets the real addresses (VITE_ACCOUNT_URL, VITE_ACCOUNT_ADMIN_URL).
const setting = (value: unknown, fallback: string): string => (typeof value === 'string' && value ? value : fallback)

/** The sign-in service's own profile page (password, two-step verification, sessions). */
export const accountUrl = (): string => setting(import.meta.env.VITE_ACCOUNT_URL, 'https://signin.example/profile')
/** The sign-in service's administration pages (roles, suspending, organisations). */
export const accountAdminUrl = (): string => setting(import.meta.env.VITE_ACCOUNT_ADMIN_URL, 'https://signin.example/admin')

/** Leaving the application for another page (sign-out): one place, so tests can watch it. */
export const browser = {
  go(url: string): void {
    globalThis.location?.assign(url)
  },
}
