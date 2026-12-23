/** A-16 in suite mode: an administrator decides on sign-ups that wait at the sign-in service. */
import { expect, type Page, test } from '@playwright/test'
import { IDENTITY, person, run, SHOP, SIA, signIn, signInFrom, signUp } from './support'

const row = (page: Page, email: string) => page.getByRole('listitem', { name: new RegExp(email.replace(/\./g, '\\.')) })
// Choices are native radios inside a segmented control: click the visible label.
const choose = (page: Page, group: string, option: string) =>
  page.getByRole('dialog').getByRole('radiogroup', { name: group }).locator('label', { hasText: option }).click()

test('approve one sign-up with a new organisation, reject another', async ({ page, context, browser }) => {
  const organisation = `Bay Bureau ${test.info().project.name} ${test.info().retry} ${run}`
  const welcome = await signUp('Wren', 'stores', organisation)
  const turnedAway = await signUp('Toni', 'stores', '')
  const admin = await person('admin', 'Alex')

  // Before the decision the sign-in service lets neither in.
  const before = await browser.newContext()
  const early = await before.newPage()
  await signInFrom(early, 'shop', welcome)
  await expect(early).toHaveURL(`${SHOP}/login?error=access_denied`)
  await before.close()

  await signIn(context, 'sia', admin)
  await page.goto(`${SIA}/admin/approvals`)
  await expect(page.getByRole('heading', { name: 'Pending accounts' })).toBeVisible()

  await row(page, welcome.email).getByRole('button', { name: 'Approve' }).click()
  const dialog = page.getByRole('dialog', { name: `Approve ${welcome.name}` })
  await expect(dialog).toBeVisible()
  await choose(page, 'Organisation on record or new', 'New organisation')
  await dialog.getByRole('textbox', { name: 'Organisation name' }).fill(organisation)
  await choose(page, 'Role', 'Customer')
  await dialog.getByRole('button', { name: 'Approve', exact: true }).click()
  await expect(page.getByText(`${welcome.name} approved`)).toBeVisible()
  await expect(row(page, welcome.email)).toHaveCount(0)

  await row(page, turnedAway.email).getByRole('button', { name: 'Deny' }).click()
  const refusal = page.getByRole('dialog', { name: `Deny ${turnedAway.name}` })
  await refusal.getByRole('textbox', { name: 'Reason' }).fill('Not a member organisation')
  await refusal.getByRole('button', { name: 'Deny', exact: true }).click()
  await expect(page.getByText(`${turnedAway.name} denied`)).toBeVisible()
  await expect(row(page, turnedAway.email)).toHaveCount(0)

  // The first can use SHOP now, in the new organisation; the second still cannot.
  const after = await browser.newContext()
  const session = await signIn(after, 'shop', welcome)
  const me = await (await session.get(`${IDENTITY}/me`)).json()
  expect(me.role).toBe('user')
  expect(me.organisationName).toBe(organisation)
  await after.close()
  const refused = await browser.newContext()
  const late = await refused.newPage()
  await signInFrom(late, 'shop', turnedAway)
  await expect(late).toHaveURL(`${SHOP}/login?error=access_denied`)
  await refused.close()
})

test('staff who are not administrators do not get the list', async ({ context }) => {
  const session = await signIn(context, 'sia', await person('staff', 'Sasha'))
  expect((await session.get(`${IDENTITY}/admin/registrations`)).status()).toBe(403)
})
