/**
 * A customer finds a product signed out, signs in from its page and comes back to it, sends a request; staff sign
 * in to SIA and see it.
 */
import { expect, test } from '@playwright/test'
import { siaGo } from '../e2e-web/support'
import { IDENTITY, newSession, person, pick, product, run, Session, SHOP, siaHome, signInFrom } from './support'

test('a request, from a signed-out visit to the staff queue', async ({ page, context, browser }) => {
  const name = `Suite gauge ${test.info().project.name} ${test.info().retry} ${run}`
  const staff = await person('staff', 'Stevie')
  const customer = await person('customer', 'Casey')
  const desk = await newSession(browser, 'sia', staff)
  const id = await product(desk, name)
  await desk.context.close()

  await page.goto(`${SHOP}/catalogue/${id}`)
  await expect(page.getByRole('heading', { name, level: 1 })).toBeVisible()
  await page.getByRole('link', { name: 'Log in to request' }).click()
  await expect(page).toHaveURL(/\/login\?returnTo=/)
  await page.locator('#main').getByRole('link', { name: 'Sign in', exact: true }).click()
  await pick(page, customer)
  await expect(page).toHaveURL(`${SHOP}/catalogue/${id}`)

  // A saved address, which the cart offers.
  const session = new Session(context, 'shop')
  const me = await (await session.get(`${IDENTITY}/me`)).json()
  const address = {
    line1: '1 Husbands Road',
    city: 'St James',
    country: 'BB',
    firstname: customer.first,
    lastname: 'Customer',
    email: customer.email,
    organisation: 'Example Met Office',
  }
  await session.ok('address', session.send('PATCH', `${IDENTITY}/me`, { addresses: [address] }, { version: me.version }))
  await page.reload() // the page read the profile before the address was there

  await page.getByRole('button', { name: 'Add to cart' }).click()
  await expect(page.getByText(`Added 1 × ${name} to your cart`)).toBeVisible()
  await page.goto(`${SHOP}/cart`)
  await expect(page.getByText(name)).toBeVisible()
  await page.getByRole('button', { name: 'Continue to invoice' }).click()
  await expect(page.getByRole('heading', { name: 'Who is the quote made out to?' })).toBeVisible()
  await page.getByRole('button', { name: 'Continue to delivery' }).click()
  await page.getByLabel('Notes for CIMH (optional)').fill(`For the suite journey ${run}`)
  await page.getByRole('button', { name: 'Send request' }).click()
  await expect(page.getByRole('heading', { name: 'Request sent' })).toBeVisible()
  const request = (await page.locator('ul.sent li').getByRole('link').textContent())!.trim()
  expect(request).toMatch(/^ORD/)

  const office = await browser.newContext({ viewport: page.viewportSize() })
  const sia = await office.newPage()
  await signInFrom(sia, 'sia', staff)
  await expect(siaHome(sia)).toBeVisible()
  await siaGo(sia, 'Orders')
  await sia.getByRole('textbox', { name: 'Request id, customer or organisation' }).fill(request)
  await expect(sia.getByRole('listbox').getByRole('option')).toHaveCount(1) // the search has been applied
  const row = sia.getByRole('option', { name: new RegExp(request.slice(-6)) })
  await row.focus()
  await row.press('Enter')
  await expect(sia.getByText(`For the suite journey ${run}`)).toBeVisible()
  await office.close()
})
