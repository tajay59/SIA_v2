/** Suite mode: pending sign-ups are read and decided through /admin/registrations. */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const get = vi.fn()
const post = vi.fn()
vi.mock('@cimh/web-api', () => ({ identityClient: () => ({ GET: get, POST: post }), readCookie: () => undefined }))

const { ApiError } = await import('../src/api')
const { approveSignUp, decisionProblem, pendingSignUps, rejectSignUp, usableOrganisation } = await import('../src/registrations')

const res = (status: number, body?: unknown) => ({
  data: status < 400 ? body : undefined,
  error: status >= 400 ? body : undefined,
  response: new Response(null, { status }),
})

beforeEach(() => {
  get.mockReset()
  post.mockReset()
  post.mockResolvedValue(res(200, { id: 'R1', status: 'ACTIVE' }))
})

describe('pendingSignUps', () => {
  it('answers the shape the approval screens use, in the order given', async () => {
    get.mockResolvedValue(
      res(200, {
        items: [
          { id: 'R1', firstname: 'Nia', lastname: 'New', email: 'nia@met.example', organisationText: 'Met', createdAt: '2026-12-20T10:00:00Z', app: 'stores' },
          { id: 'R2', firstname: '', lastname: '', email: 'x@cimh.edu.bb', organisationText: null, createdAt: null, app: null },
        ],
      }),
    )
    const page = await pendingSignUps()
    expect(get).toHaveBeenCalledWith('/admin/registrations')
    expect(page.nextCursor).toBeNull()
    expect(page.items[0]).toEqual({
      id: 'R1',
      firstname: 'Nia',
      lastname: 'New',
      email: 'nia@met.example',
      role: 'user',
      status: 'PENDING_APPROVAL',
      isCimh: false,
      organisationText: 'Met',
      createdAt: '2026-12-20T10:00:00Z',
    })
    // Somebody without a name is shown by address, and a missing date stays missing.
    expect(page.items[1]).toMatchObject({ id: 'R2', firstname: 'x@cimh.edu.bb', isCimh: true, createdAt: undefined })
  })

  it('passes a failure on', async () => {
    get.mockResolvedValue(res(503, { code: 'DEPENDENCY_UNAVAILABLE' }))
    await expect(pendingSignUps()).rejects.toMatchObject({ status: 503 })
  })
})

describe('decisions', () => {
  const path = { path: { registrationId: 'R1' } }

  it.each([
    [{ id: 'ORG1' }, { organisationId: 'ORG1' }],
    [{ newName: '  Hydro ' }, { newOrganisationName: 'Hydro' }],
  ])('approve sends one organisation and the role: %j', async (organisation, sent) => {
    await approveSignUp('R1', organisation, 'staff')
    expect(post).toHaveBeenCalledExactlyOnceWith('/admin/registrations/{registrationId}/approve', { params: path, body: { ...sent, role: 'staff' } })
  })

  it('reject sends the reason', async () => {
    await rejectSignUp('R1', ' Not known ')
    expect(post).toHaveBeenCalledExactlyOnceWith('/admin/registrations/{registrationId}/reject', { params: path, body: { reason: 'Not known' } })
  })
})

describe('decisionProblem', () => {
  it.each([
    [0, undefined],
    [503, 'DECISION_UNCONFIRMED'],
    [502, undefined],
  ])('no answer (%s) may mean it went through: check the list', (status, code) => {
    const p = decisionProblem(new ApiError(status, { code }))
    expect(p?.reload).toBe(true)
    expect(p?.text).toContain('may or may not have gone through')
  })

  it('decided already: reload; a name that exists: stay in the dialog', () => {
    expect(decisionProblem(new ApiError(404, { code: 'REGISTRATION_NOT_PENDING' }))?.reload).toBe(true)
    expect(decisionProblem(new ApiError(409, { code: 'DUPLICATE' }))?.reload).toBe(false)
  })

  it('anything else is reported as usual', () => {
    expect(decisionProblem(new ApiError(422, { code: 'VALIDATION_FAILED' }))).toBeUndefined()
    expect(decisionProblem(new Error('x'))).toBeUndefined()
  })
})

it('usableOrganisation skips inactive and merged records', () => {
  const org = (id: string, extra = {}) => ({ id, name: id, country: 'BB', version: 1, createdAt: '2026-01-01T00:00:00Z', ...extra })
  expect(usableOrganisation([org('A', { active: false }), org('B', { mergedInto: 'C' }), org('C')])?.id).toBe('C')
  expect(usableOrganisation([])).toBeUndefined()
})
