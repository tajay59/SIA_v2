/**
 * The way in and what it looks like when it is refused; the pages that exist in own mode only; the profile, which
 * the sign-in service keeps; and a write without the CSRF token.
 */
import { expect, type Page, test } from '@playwright/test'
import { ACCOUNT_URL, IDENTITY, person, pick, SHOP, SIA, siaHome, signIn, signInFrom } from './support'

const loginError = (page: Page, text: string) => expect(page.getByRole('alert').filter({ hasText: text })).toBeVisible()

test('staff sign in to SIA and land on their dashboard', async ({ page }) => {
  const staff = await person('staff', 'Sage')
  await signInFrom(page, 'sia', staff)
  await expect(siaHome(page)).toContainText('Sage')
  await expect(page).toHaveURL(`${SIA}/`)
})

test('a page behind sign-in is where the person ends up', async ({ page }) => {
  const staff = await person('staff', 'Sage')
  await page.goto(`${SIA}/profile`)
  await expect(page).toHaveURL(/\/login\?/)
  await page.locator('#main').getByRole('link', { name: 'Sign in', exact: true }).click()
  await pick(page, staff)
  await expect(page).toHaveURL(`${SIA}/profile`)
  await expect(page.getByRole('heading', { name: staff.name })).toBeVisible()
})

test('a person without a role in the application is told so on the sign-in page', async ({ page }) => {
  // A role the sign-in service lets in and this application does not know.
  await signInFrom(page, 'sia', await person('unknown', 'Uma'))
  await expect(page).toHaveURL(`${SIA}/login?error=no_access`)
  await loginError(page, 'Your account has no access to this application.')
  await expect(page.locator('#main').getByRole('link', { name: 'Sign in', exact: true })).toBeVisible() // no loop

  // Refused by the sign-in service itself: a customer at SIA.
  await signInFrom(page, 'sia', await person('customer', 'Cal'))
  await expect(page).toHaveURL(`${SIA}/login?error=access_denied`)
  await loginError(page, 'Sign-in was cancelled or refused.')
})

test('cancelling leads back to the sign-in page', async ({ page }) => {
  await page.goto(`${SHOP}/login`)
  await page.locator('#main').getByRole('link', { name: 'Sign in', exact: true }).click()
  await page.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(page).toHaveURL(`${SHOP}/login?error=access_denied`)
  await loginError(page, 'Sign-in was cancelled or refused.')
})

for (const [name, base] of [['SHOP', SHOP], ['SIA', SIA]] as const)
  test(`${name}: sign-up and forgotten password are the sign-in service's, so those pages lead to sign-in`, async ({ page }) => {
    for (const path of ['/signup', '/forgot-password']) {
      await page.goto(base + path)
      await expect(page).toHaveURL(new RegExp(`^${base}/login(\\?|$)`))
      await expect(page.locator('#main').getByRole('link', { name: 'Sign in', exact: true })).toBeVisible()
      await expect(page.locator('input[type="password"]')).toHaveCount(0)
    }
  })

async function readOnlyDetails(page: Page, first: string): Promise<void> {
  for (const label of ['First name', 'Last name', 'Phone', 'Department', 'Country'])
    await expect(page.getByLabel(label, { exact: true })).toHaveAttribute('readonly', '')
  await expect(page.getByLabel('First name', { exact: true })).toHaveValue(first)
  await expect(page.getByLabel('Department', { exact: true })).toHaveValue('Forecasting')
  await expect(page.getByLabel('Country', { exact: true })).toHaveValue('Barbados')
  for (const name of ['Change details', 'Manage sign-in']) {
    const href = await page.getByRole('link', { name }).getAttribute('href')
    const answer = await page.request.get(new URL(href!, page.url()).href, { maxRedirects: 0 })
    expect(answer.headers()['location'], `where "${name}" leads`).toBe(ACCOUNT_URL)
  }
}

test('SHOP profile: details are read only and lead to the sign-in service', async ({ page, context }) => {
  await signIn(context, 'shop', await person('customer', 'Cleo'))
  await page.goto(`${SHOP}/account`)
  await page.getByRole('region', { name: 'Personal details' }).getByRole('button', { name: 'View' }).click()
  await readOnlyDetails(page, 'Cleo')
})

test('SIA profile: details are read only and lead to the sign-in service', async ({ page, context }) => {
  await signIn(context, 'sia', await person('staff', 'Sol'))
  await page.goto(`${SIA}/profile`)
  await readOnlyDetails(page, 'Sol')
})

test('a write without the CSRF token is refused, and the same write with it is not', async ({ context }) => {
  const session = await signIn(context, 'shop', await person('customer', 'Cruz'))
  const me = await (await session.get(`${IDENTITY}/me`)).json()
  const body = { addresses: [] }
  const refused = await session.send('PATCH', `${IDENTITY}/me`, body, { version: me.version, csrf: false })
  expect(refused.status()).toBe(403)
  expect((await refused.json()).code).toBe('CSRF_FAILED')
  const taken = await session.send('PATCH', `${IDENTITY}/me`, body, { version: me.version })
  expect(taken.status()).toBe(200)
})
