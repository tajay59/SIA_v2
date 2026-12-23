/** Every way a session ends: the person signs out, signs out elsewhere, or loses the account. */
import { expect, test } from '@playwright/test'
import { siaGo } from '../e2e-web/support'
import { type App, control, openAccountMenu, person, SHOP, SIA, SIGNIN, siaHome, signIn } from './support'

interface Told {
  ended: number
  backchannel: { client: string; url: string; status: number | null }[]
}

for (const [app, base, kind, first] of [
  ['shop', SHOP, 'customer', 'Coral'],
  ['sia', SIA, 'staff', 'Skye'],
] as [App, string, 'customer' | 'staff', string][])
  test(`${app.toUpperCase()}: signing out ends the session and leads to the sign-in service's own sign-out page`, async ({ page, context }) => {
    const who = await person(kind, first)
    const session = await signIn(context, app, who)
    const cookies = (await context.cookies(`${base}/api/`)).filter((c) => c.name.endsWith('_session'))
    expect(cookies).toHaveLength(1)

    await page.goto(base)
    await openAccountMenu(page, app, who)
    await page.getByText('Log out', { exact: true }).last().click()
    await expect(page).toHaveURL(new RegExp(`^${SIGNIN}/logout`))
    await expect(page.getByRole('heading', { name: 'You are signed out' })).toBeVisible()
    expect(await session.alive()).toBe(401)

    // The old cookie, put back by hand, opens nothing: the session is gone, not only the cookie.
    await context.addCookies(cookies)
    expect(await session.alive()).toBe(401)
  })

test('signing out at the sign-in service ends the session here at once (back-channel)', async ({ page, context }) => {
  const staff = await person('staff', 'Shay')
  const session = await signIn(context, 'sia', staff)
  await page.goto(SIA)
  await expect(siaHome(page)).toBeVisible()

  const told = await control<Told>(`people/${staff.id}/logout`)
  expect(told.ended).toBe(1)
  expect(told.backchannel.at(-1)?.status, JSON.stringify(told.backchannel)).toBe(200)
  expect(await session.alive()).toBe(401)

  // The open page finds out at its next request: this click's, or one the dashboard makes first (then the menu is
  // gone before the click, which is as good).
  void siaGo(page, 'Orders').catch(() => undefined)
  await expect(page).toHaveURL(new RegExp(`^${SIA}/login`))
})

test('a disabled account loses its session and cannot come back', async ({ page, context }) => {
  const customer = await person('customer', 'Dale')
  const session = await signIn(context, 'shop', customer)
  const told = await control<Told>(`people/${customer.id}/disable`)
  expect(told.backchannel.at(-1)?.status, JSON.stringify(told.backchannel)).toBe(200)
  expect(await session.alive()).toBe(401)

  await page.goto(`${SHOP}/login`)
  await page.locator('#main').getByRole('link', { name: 'Sign in', exact: true }).click()
  await page.locator(`button[name="person"][value="${customer.id}"]`).click()
  await expect(page).toHaveURL(`${SHOP}/login?error=access_denied`)
})

test('without that message a disabled account loses access at the next token refresh', async ({ context }) => {
  const customer = await person('customer', 'Drew')
  await control('settings', { access_ttl: 30 }) // under a minute left: every request refreshes
  try {
    const session = await signIn(context, 'shop', customer)
    await control(`people/${customer.id}/disable`, { backchannel: false })
    expect(await session.alive()).toBe(401)
  } finally {
    await control('settings', { access_ttl: 900 })
  }
})
