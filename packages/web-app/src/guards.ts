/**
 * Route guards (APD §1 "Guards", §2 global behaviour). Pages declare `definePage({ meta: { guard } })`.
 *   public · auth (any ACTIVE account) · customer (role user, not @cimh.edu.bb) · staff · admin
 * SIA defaults to `staff`, SHOP to `public`.
 *
 * Suite mode (`auth-mode.ts`): pages marked `ownSignIn` (sign-up, verify, forgot and reset password, MFA setup)
 * are the sign-in service's work, so they lead to the sign-in entry (the login path), or home when signed in.
 */
import type { Router } from 'vue-router'
import { onSessionExpired } from './api'
import { suiteMode } from './auth-mode'
import { useNotify } from './notify'
import { useSession } from './session'

export type Guard = 'public' | 'auth' | 'customer' | 'staff' | 'admin'

declare module 'vue-router' {
  interface RouteMeta {
    guard?: Guard
    /** The page belongs to this application's own sign-in (`VITE_AUTH_MODE=own`); off in suite mode. */
    ownSignIn?: boolean
    /** Page title for the tab and the app bar. */
    title?: string
    /** `bare` = centred card without app navigation (login, sign-up…). */
    layout?: 'default' | 'bare'
    /** The page renders its own <h1> (detail pages); the SIA shell then doesn't show the title heading. */
    ownHeading?: boolean
  }
}

/** Only same-app absolute paths are accepted as `returnTo` (no open redirects). */
export function safeReturnTo(value: unknown, fallback: string): string {
  const v = Array.isArray(value) ? value[0] : value
  return typeof v === 'string' && v.startsWith('/') && !v.startsWith('//') && !v.includes('\\') ? v : fallback
}

export interface GuardOptions {
  app: 'shop' | 'sia'
  appName: string
  /** Where customers (SHOP) or staff (SIA) land after login. */
  home: string
  loginPath?: string
  /** SIA: admins without MFA are sent here first. */
  mfaPath?: string
  /** SIA: shown to logged-in non-staff ("This app is for CIMH staff"). */
  staffOnlyPath?: string
}

export function installGuards(router: Router, opts: GuardOptions): void {
  const login = opts.loginPath ?? '/login'
  const defaultGuard: Guard = opts.app === 'sia' ? 'staff' : 'public'

  let unanswered = false // the last load() got no answer: who this is is not known

  router.beforeEach(async (to) => {
    const session = useSession()
    // Sent on to the sign-in entry because of it: do not wait a second time, and keep Retry on the page wanted.
    if (!(unanswered && to.redirectedFrom)) {
      unanswered = false
      try {
        await session.load()
      } catch (e) {
        unanswered = true
        // `force`: the page may be the one that is open, and the router skips that otherwise.
        const again = { path: to.path, query: to.query, hash: to.hash, replace: true, force: true }
        useNotify().report(e, { retry: () => void router.push(again), detail: 'You may still be signed in: try again before you sign in.' })
      }
    }
    const guard = to.meta.guard ?? defaultGuard
    if (to.meta.ownSignIn && suiteMode()) return { path: session.isLoggedIn ? opts.home : login }
    if (guard === 'public') return true
    if (!session.isLoggedIn) return { path: login, query: { returnTo: to.fullPath } }

    if (opts.app === 'sia') {
      if (!session.isStaff) return to.path === opts.staffOnlyPath ? true : { path: opts.staffOnlyPath ?? login }
      if (opts.mfaPath && session.needsMfaSetup && to.path !== opts.mfaPath) return { path: opts.mfaPath }
    }
    if (guard === 'customer' && !session.isCustomer) return { path: opts.home }
    if (guard === 'staff' && !session.isStaff) return { path: opts.home }
    if (guard === 'admin' && !session.isAdmin) {
      // Say why instead of a silent jump to the dashboard (staff following a shared admin link).
      const page = to.meta.title ? `“${to.meta.title}”` : 'That page'
      useNotify().toast(`${page} is for administrators only. Ask an administrator if you need something there.`, 'info')
      return { path: opts.home }
    }
    return true
  })

  router.afterEach((to) => {
    const title = to.meta.title
    if (typeof document !== 'undefined') document.title = title ? `${title} · ${opts.appName}` : opts.appName
  })

  onSessionExpired(() => {
    const current = router.currentRoute.value
    if ((current.meta.guard ?? defaultGuard) !== 'public') {
      useNotify().toast('Your session has ended. Please log in again.', 'info')
      void router.push({ path: login, query: { returnTo: current.fullPath } })
    }
  })
}
