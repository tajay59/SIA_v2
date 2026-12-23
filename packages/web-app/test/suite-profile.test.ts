/** The profile in suite mode: phone, department and country are the sign-in service's, shown and never sent. */
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const patch = vi.fn()
vi.mock('@cimh/web-api', () => ({
  identityClient: () => ({ GET: vi.fn(), POST: vi.fn(), PATCH: patch }),
  readCookie: () => 'csrf',
}))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

const { useProfile } = await import('../src/profile')
const { useSession } = await import('../src/session')

const ADA = {
  id: 'ACC1', role: 'user', status: 'ACTIVE', isCimh: false, email: 'ada@example.org', version: 3,
  firstname: 'Ada', lastname: 'Example', phone: '+1 246 555 0100', department: null, country: 'GD', addresses: [],
}
const ADDRESS = { line1: '1 Husbands', city: 'St James', country: 'BB', firstname: 'Ada', lastname: 'Example', email: 'ada@example.org' }

function profile(account: Record<string, unknown> = {}) {
  useSession().set({ ...ADA, ...account } as never)
  return useProfile('/')
}

beforeEach(() => {
  setActivePinia(createPinia())
  patch.mockReset()
  patch.mockResolvedValue({ data: { ...ADA, version: 4 }, error: undefined, response: new Response(null, { status: 200 }) })
})
afterEach(() => vi.unstubAllEnvs())

describe('suite mode', () => {
  beforeEach(() => vi.stubEnv('VITE_AUTH_MODE', 'suite'))

  it('shows the fields and never sends them', async () => {
    const p = profile({ profileUnavailable: false })
    expect(p.details).toMatchObject({ phone: '+1 246 555 0100', department: '', country: 'GD' })
    expect(p.profileUnread.value).toBe(false)
    p.details.phone = '1'
    expect(p.detailsDirty.value).toBe(false)
    await expect(p.saveDetails()).resolves.toBe(false)
    expect(patch).not.toHaveBeenCalled()
  })

  it('says when they could not be read', () => {
    expect(profile({ phone: null, country: null, profileUnavailable: true }).profileUnread.value).toBe(true)
  })

  it('saves an address on its own', async () => {
    profile().saveAddress(ADDRESS)
    await vi.waitFor(() => expect(patch).toHaveBeenCalledOnce())
    expect((patch.mock.calls[0]![1] as { body: unknown }).body).toEqual({ addresses: [ADDRESS] })
  })
})

describe('own mode', () => {
  it('saves name, phone, department and country as before', async () => {
    const p = profile()
    p.details.department = ' Hydrology '
    expect(p.detailsDirty.value).toBe(true)
    expect(p.profileUnread.value).toBe(false)
    await expect(p.saveDetails()).resolves.toBe(true)
    expect((patch.mock.calls[0]![1] as { body: unknown }).body).toEqual({
      firstname: 'Ada', lastname: 'Example', phone: '+1 246 555 0100', department: 'Hydrology', country: 'GD',
    })
  })
})
