/** Route guards and the pages that are off in suite mode (`meta.ownSignIn`). */
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter, type RouteRecordRaw } from 'vue-router'

const get = vi.fn()
const post = vi.fn()
let cookie: string | undefined
vi.mock('@cimh/web-api', () => ({
  identityClient: () => ({ GET: get, POST: post }),
  readCookie: () => cookie,
}))

const { installGuards } = await import('../src/guards')
const { useNotify } = await import('../src/notify')
const { useSession } = await import('../src/session')

const page = { render: () => null }
const res = (status: number, body?: unknown) => ({
  data: status < 400 ? body : undefined,
  error: status >= 400 ? body : undefined,
  response: new Response(null, { status }),
})

const shopRoutes: RouteRecordRaw[] = [
  { path: '/', component: page },
  { path: '/login', component: page, meta: { guard: 'public' } },
  { path: '/signup', component: page, meta: { guard: 'public', ownSignIn: true } },
  { path: '/forgot-password', component: page, meta: { guard: 'public', ownSignIn: true } },
  { path: '/account', component: page, meta: { guard: 'auth' } },
]
const siaRoutes: RouteRecordRaw[] = [
  { path: '/', component: page },
  { path: '/login', component: page, meta: { guard: 'public' } },
  { path: '/signup', component: page, meta: { guard: 'public', ownSignIn: true } },
  { path: '/mfa-setup', component: page, meta: { guard: 'staff', ownSignIn: true } },
  { path: '/staff-only', component: page, meta: { guard: 'public' } },
  { path: '/admin', component: page, meta: { guard: 'admin' } },
]

function shop() {
  const router = createRouter({ history: createMemoryHistory(), routes: shopRoutes })
  installGuards(router, { app: 'shop', appName: 'Shop', home: '/' })
  return router
}
function sia() {
  const router = createRouter({ history: createMemoryHistory(), routes: siaRoutes })
  installGuards(router, { app: 'sia', appName: 'SIA', home: '/', mfaPath: '/mfa-setup', staffOnlyPath: '/staff-only' })
  return router
}
const signedIn = (account: Record<string, unknown>) => {
  cookie = 'csrf'
  get.mockResolvedValue(res(200, { id: 'ACC1', firstname: 'A', lastname: 'B', ...account }))
}

beforeEach(() => {
  setActivePinia(createPinia())
  get.mockReset()
  post.mockReset()
  post.mockResolvedValue(res(200, {}))
  cookie = undefined
})
afterEach(() => vi.unstubAllEnvs())

describe('own mode (default): the sign-in pages are this application’s', () => {
  it('a visitor opens sign-up and forgot-password', async () => {
    const router = shop()
    await router.push('/signup')
    expect(router.currentRoute.value.path).toBe('/signup')
    await router.push('/forgot-password')
    expect(router.currentRoute.value.path).toBe('/forgot-password')
  })

  it('a protected page asks for a login, with returnTo', async () => {
    const router = shop()
    await router.push('/account')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.returnTo).toBe('/account')
  })

  it('SIA sends an admin without MFA to MFA setup', async () => {
    signedIn({ role: 'admin', mfaEnabled: false })
    const router = sia()
    await router.push('/admin')
    expect(router.currentRoute.value.path).toBe('/mfa-setup')
  })
})

describe('suite mode: the sign-in service’s pages replace them', () => {
  beforeEach(() => vi.stubEnv('VITE_AUTH_MODE', 'suite'))

  it('a visitor who opens an own sign-in page lands on the sign-in entry', async () => {
    const router = shop()
    await router.push('/signup')
    expect(router.currentRoute.value.path).toBe('/login')
    await router.push('/forgot-password?email=a%40b.example')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query).toEqual({})
  })

  it('the sign-in entry itself stays open, with its error code', async () => {
    const router = shop()
    await router.push('/login?error=no_access')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.error).toBe('no_access')
  })

  it('no answer about the session (503): Retry asks again, also on a page anybody may see', async () => {
    signedIn({ role: 'user' })
    get.mockResolvedValueOnce(res(503, { code: 'SESSION_UNAVAILABLE' })) // the sign-in service is away
    const router = shop()
    const session = useSession()
    await router.push('/')
    expect(session.isLoggedIn).toBe(false)
    useNotify().unavailable?.retry?.()
    await vi.waitFor(() => expect(session.isLoggedIn).toBe(true))
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('no answer about the session (503): Retry leads back to the protected page', async () => {
    signedIn({ role: 'user' })
    get.mockResolvedValueOnce(res(503, { code: 'SESSION_UNAVAILABLE' }))
    const router = shop()
    await router.push('/account')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(get).toHaveBeenCalledTimes(1) // not a second wait for the sign-in entry
    useNotify().unavailable?.retry?.()
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/account'))
  })

  it('someone signed in goes home instead', async () => {
    signedIn({ role: 'user' })
    const router = shop()
    await router.push('/signup')
    expect(router.currentRoute.value.path).toBe('/')
  })

  it('a protected page still asks for a sign-in, with returnTo', async () => {
    const router = shop()
    await router.push('/account')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.returnTo).toBe('/account')
  })

  it('SIA: an admin is not sent to MFA setup, and MFA setup is off', async () => {
    signedIn({ role: 'admin', mfaEnabled: false })
    const router = sia()
    await router.push('/admin')
    expect(router.currentRoute.value.path).toBe('/admin')
    await router.push('/mfa-setup')
    expect(router.currentRoute.value.path).toBe('/')
  })

  it('SIA: staff sign-up is off for a visitor', async () => {
    const router = sia()
    await router.push('/signup')
    expect(router.currentRoute.value.path).toBe('/login')
  })

  it('an ended session (401 on /me) is a visitor: sign-in entry, no refresh', async () => {
    cookie = 'csrf'
    get.mockResolvedValue(res(401, { code: 'SESSION_ENDED' }))
    const router = sia()
    await router.push('/admin')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(post.mock.calls.map((c) => c[0] as string)).not.toContain('/auth/refresh')
  })
})
