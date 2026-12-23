/**
 * Pending sign-ups in suite mode (SIA A-16). The suite's sign-in service keeps them, so they are not accounts of
 * this application yet: they are read and decided through identity-svc's `/admin/registrations`, one at a time,
 * without a version. `pendingSignUps()` answers them in the shape the approval screens already use.
 */
import { type AccountSummary, ApiError, call, identity, type Organisation } from './api'
import { isCimhEmail } from './validation'

/** What an approval can give: administrators are made in the sign-in service only. */
export type SignUpRole = 'user' | 'staff'

/** The sign-ups waiting for this administrator, oldest first. That service caps the list and has no cursor. */
export async function pendingSignUps(): Promise<{ items: AccountSummary[]; nextCursor: null }> {
  const { items } = await call(() => identity.GET('/admin/registrations'))
  return {
    items: items.map((r): AccountSummary => ({
      id: r.id,
      firstname: r.firstname || (r.lastname ? '' : r.email),
      lastname: r.lastname,
      email: r.email,
      role: 'user',
      status: 'PENDING_APPROVAL',
      isCimh: isCimhEmail(r.email),
      organisationText: r.organisationText,
      createdAt: r.createdAt ?? undefined,
    })),
    nextCursor: null,
  }
}

/** Approve with an organisation on record, or with the name of a new one (the sign-in service creates it). */
export async function approveSignUp(
  id: string,
  organisation: { id: string } | { newName: string },
  role: SignUpRole,
): Promise<void> {
  const org = 'id' in organisation ? { organisationId: organisation.id } : { newOrganisationName: organisation.newName.trim() }
  await call(() =>
    identity.POST('/admin/registrations/{registrationId}/approve', {
      params: { path: { registrationId: id } },
      body: { ...org, role },
    }),
  )
}

export async function rejectSignUp(id: string, reason: string): Promise<void> {
  await call(() =>
    identity.POST('/admin/registrations/{registrationId}/reject', {
      params: { path: { registrationId: id } },
      body: { reason: reason.trim() },
    }),
  )
}

/**
 * What a failed decision means for the person at the screen; undefined = nothing special, report it as usual.
 * `reload`: the list on screen may be out of date, so the dialog closes and the list is read again.
 * No answer (network, 5xx) is not "nothing was saved": the decision may stand, so it is never offered as a retry.
 */
export function decisionProblem(e: unknown): { text: string; reload: boolean } | undefined {
  if (!(e instanceof ApiError)) return undefined
  if (e.status === 0 || e.status >= 500)
    return {
      text: 'No confirmation came back, so this decision may or may not have gone through. The list has been reloaded: check it before deciding again.',
      reload: true,
    }
  if (e.code === 'REGISTRATION_NOT_PENDING')
    return { text: 'This sign-up is no longer waiting: someone may have decided it already. The list has been reloaded.', reload: true }
  if (e.code === 'DUPLICATE')
    return {
      text: 'The sign-in service already has an organisation with this name. Choose it under “On record”; if it is not there, approve this person in the sign-in service’s administration.',
      reload: false,
    }
  return undefined
}

/** The first organisation an approval can use (the service refuses an inactive or merged one). */
export const usableOrganisation = (found: Organisation[]): Organisation | undefined =>
  found.find((o) => o.active !== false && !o.mergedInto)
