/** Suite mode (`VITE_AUTH_MODE=suite`): no refresh on 401, logout follows the sign-in service's sign-out page. */
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const get = vi.fn()
const post = vi.fn()
let cookie: string | undefined
vi.mock('@cimh/web-api', () => ({
  identityClient: () => ({ GET: get, POST: post }),
  readCookie: () => cookie,
}))
const { clearDrafts } = vi.hoisted(() => ({ clearDrafts: vi.fn() }))
vi.mock('../src/draft', () => ({ clearDrafts }))

const { ApiError, call, onSessionExpired, refreshSession } = await import('../src/api')
const { browser } = await import('../src/auth-mode')
const { useSession } = await import('../src/session')

const res = (status: number, body?: unknown) => ({
  data: status < 400 ? body : undefined,
  error: status >= 400 ? body : undefined,
  response: new Response(null, { status }),
})
const admin = { id: 'ACC1', role: 'admin', firstname: 'Ada', lastname: 'Min', mfaEnabled: false }
const paths = () => post.mock.calls.map((c) => c[0] as string)

const go = vi.spyOn(browser, 'go').mockImplementation(() => undefined)

beforeEach(() => {
  setActivePinia(createPinia())
  get.mockReset()
  post.mockReset()
  clearDrafts.mockReset()
  post.mockResolvedValue(res(200, { redirectTo: 'https://signin.example/logout' }))
  cookie = 'csrf'
  go.mockClear()
  vi.stubEnv('VITE_AUTH_MODE', 'suite')
})

afterEach(() => vi.unstubAllEnvs())

describe('suite mode: a 401 means sign in again', () => {
  it('refreshSession asks nothing and answers no', async () => {
    await expect(refreshSession()).resolves.toBe(false)
    expect(post).not.toHaveBeenCalled()
  })

  it.each([[{ code: 'SESSION_ENDED' }], [{}], [{ code: 'TOKEN_EXPIRED' }]])('call() does not refresh or retry on 401 %j', async (problem) => {
    const seen = vi.fn()
    const off = onSessionExpired(seen)
    const fn = vi.fn().mockResolvedValue(res(401, problem))
    const err = await call(fn).catch((e: unknown) => e)
    off()
    expect(err).toBeInstanceOf(ApiError)
    expect((err as InstanceType<typeof ApiError>).status).toBe(401)
    expect(fn).toHaveBeenCalledTimes(1)
    expect(seen).toHaveBeenCalledOnce()
    expect(paths()).not.toContain('/auth/refresh')
  })

  it('a quiet probe (refresh: false) still tells nobody', async () => {
    const seen = vi.fn()
    const off = onSessionExpired(seen)
    await expect(call(async () => res(401, { code: 'SESSION_ENDED' }), { refresh: false })).rejects.toBeInstanceOf(ApiError)
    off()
    expect(seen).not.toHaveBeenCalled()
  })

  it('load(): an ended session is signed out, without a refresh, and its cookies are dropped', async () => {
    get.mockResolvedValue(res(401, { code: 'SESSION_ENDED' }))
    const s = useSession()
    await s.load()
    expect(s.loaded).toBe(true)
    expect(s.isLoggedIn).toBe(false)
    expect(get).toHaveBeenCalledTimes(1)
    expect(paths()).toEqual(['/auth/logout'])
    expect(go).not.toHaveBeenCalled()
  })

  it('load(): a live session loads as before', async () => {
    get.mockResolvedValue(res(200, admin))
    const s = useSession()
    await s.load()
    expect(s.isLoggedIn).toBe(true)
    expect(post).not.toHaveBeenCalled()
  })

  it('a 401 in the middle of work signs out here and drops the cookies once', async () => {
    get.mockResolvedValue(res(200, admin))
    const s = useSession()
    await s.load()
    // A slow answer: both 401s arrive while the first clean-up is still on its way.
    post.mockImplementation(() => new Promise((r) => setTimeout(() => r(res(200, { redirectTo: 'https://signin.example/logout' })), 10)))
    await Promise.all([
      call(async () => res(401, { code: 'SESSION_ENDED' })).catch(() => undefined),
      call(async () => res(401, { code: 'SESSION_ENDED' })).catch(() => undefined),
    ])
    expect(s.isLoggedIn).toBe(false)
    await vi.waitFor(() => expect(paths()).toEqual(['/auth/logout']))
    expect(go).not.toHaveBeenCalled()
  })
})

describe('suite mode: two-step verification is the sign-in service’s', () => {
  it('an admin is never sent to MFA setup', async () => {
    get.mockResolvedValue(res(200, admin))
    const s = useSession()
    await s.load()
    expect(s.isAdmin).toBe(true)
    expect(s.needsMfaSetup).toBe(false)
  })

  it('own mode still asks an admin without MFA to set it up', async () => {
    vi.stubEnv('VITE_AUTH_MODE', 'own')
    get.mockResolvedValue(res(200, admin))
    const s = useSession()
    await s.load()
    expect(s.needsMfaSetup).toBe(true)
  })
})

describe('logout', () => {
  it('suite mode: signs out here, then follows redirectTo', async () => {
    get.mockResolvedValue(res(200, admin))
    const s = useSession()
    await s.load()
    await s.logout()
    expect(paths()).toEqual(['/auth/logout'])
    expect(s.isLoggedIn).toBe(false)
    expect(clearDrafts).toHaveBeenCalledOnce()
    expect(go).toHaveBeenCalledTimes(1)
    expect(go).toHaveBeenCalledWith('https://signin.example/logout')
  })

  it.each([['javascript:alert(1)'], ['/somewhere'], [undefined], [7]])('suite mode: does not follow %j', async (redirectTo) => {
    post.mockResolvedValue(res(200, { redirectTo }))
    const s = useSession()
    await s.logout()
    expect(s.isLoggedIn).toBe(false)
    expect(go).not.toHaveBeenCalled()
  })

  it('suite mode: a failed call still signs out here and goes nowhere', async () => {
    post.mockRejectedValue(new TypeError('fetch failed'))
    const s = useSession()
    await s.logout()
    expect(s.isLoggedIn).toBe(false)
    expect(clearDrafts).toHaveBeenCalledOnce()
    expect(go).not.toHaveBeenCalled()
  })

  it('own mode: 204, nothing to follow (even if a body named a page)', async () => {
    vi.stubEnv('VITE_AUTH_MODE', 'own')
    const s = useSession()
    post.mockResolvedValue(res(204))
    await s.logout()
    post.mockResolvedValue(res(200, { redirectTo: 'https://signin.example/logout' }))
    await s.logout()
    expect(clearDrafts).toHaveBeenCalledTimes(2)
    expect(go).not.toHaveBeenCalled()
  })
})
