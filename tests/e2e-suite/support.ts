/**
 * Helpers for the suite-mode journeys. Test data is made the way people make it: signed in, through the gateway,
 * with the session cookie and the CSRF token. Nothing here reads the database or calls a service directly.
 *
 * SHOP and SIA are two ports of one host name, and cookies ignore ports, so the readable `csrf_token` cookie is
 * shared: every person and every application gets a browser context of its own.
 */
import { type APIResponse, type Browser, type BrowserContext, expect, type Page, test } from '@playwright/test'
import { req, run, shopCompact, siaCompact } from '../e2e-web/support'

export const SHOP = process.env.SHOP_URL ?? 'http://localhost:18101'
export const SIA = process.env.SIA_URL ?? 'http://localhost:18103'
export const SIGNIN = process.env.SIGNIN_URL ?? 'http://localhost:18200'
/** The sign-in service's page for one's own details, where the gateway sends `/go/account`. */
export const ACCOUNT_URL = process.env.ACCOUNT_URL ?? `${SIGNIN}/profile`

export const IDENTITY = '/api/identity/v1'
export const CATALOG = '/api/catalog/v1'

export type App = 'shop' | 'sia'
const ORIGIN: Record<App, string> = { shop: SHOP, sia: SIA }

// ---------------------------------------------------------------- the stand-in's people and controls

export interface Person {
  id: string
  name: string
  first: string
  email: string
}

let seq = 0
/** Letters only (names on screen, no digits): unique per run, project, retry and call. */
const word = (n: number) => String(n).replace(/\d/g, (d) => 'abcdefghij'[Number(d)]!)
const unique = () => {
  const { project, retry } = test.info()
  return `${project.name}${retry}${++seq}${run}`
}

export async function control<T = Record<string, unknown>>(path: string, body: unknown = {}): Promise<T> {
  const r = await req(`${SIGNIN}/test/${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!r.ok) throw new Error(`stand-in ${path}: ${r.status} ${await r.text()}`)
  return (await r.json()) as T
}

const ROLES = {
  customer: { stores: ['client'] },
  staff: { sia: ['inventory_manager', 'sales_staff', 'storekeeper'] },
  admin: { sia: ['inventory_manager', 'sales_staff', 'storekeeper', 'sia_admin'] },
  none: {},
  unknown: { stores: ['visitor'], sia: ['visitor'] },
} as const

/** A new person at the sign-in service. The last name is unique, so a list never shows two alike. */
export async function person(kind: keyof typeof ROLES, first: string): Promise<Person> {
  const tag = unique()
  const last = `${kind[0]!.toUpperCase()}${kind.slice(1)}${word(seq)}`
  const made = await control<{ id: string }>('people', {
    name: `${first} ${last}`,
    email: `${first}.${tag}@example.org`.toLowerCase(),
    roles: ROLES[kind],
    organisation: 'Example Met Office',
    country: 'BB',
    department: 'Forecasting',
    phone: '+1 246 555 0100',
  })
  return { id: made.id, name: `${first} ${last}`, first, email: `${first}.${tag}@example.org`.toLowerCase() }
}

/** Somebody who signed up and waits for approval. */
export async function signUp(first: string, app: 'stores' | 'sia', organisation: string): Promise<Person> {
  const tag = unique()
  const name = `${first} Waiting${word(seq)}`
  const email = `${first}.${tag}@example.net`.toLowerCase()
  const made = await control<{ id: string }>('registrations', { name, email, app, organisation, country: 'BB' })
  return { id: made.id, name, first, email }
}

// ---------------------------------------------------------------- signing in

/** On the stand-in's page: be this person. */
export async function pick(page: Page, who: Person): Promise<void> {
  await expect(page.getByRole('heading', { name: 'Who is signing in?' })).toBeVisible()
  // By id: people of an earlier run of the same stack may carry the same name.
  await page.locator(`button[name="person"][value="${who.id}"]`).click()
}

/** The way in from an application's sign-in page. */
export async function signInFrom(page: Page, app: App, who: Person, path = '/login'): Promise<void> {
  await page.goto(ORIGIN[app] + path)
  await page.locator('#main').getByRole('link', { name: 'Sign in', exact: true }).click()
  await pick(page, who)
}

export const siaHome = (page: Page) => page.getByRole('heading', { name: /^Good (morning|afternoon|evening)/ })

/** The account menu: the header button on a wide SHOP, the bottom "Menu" on a phone, the drawer in SIA. */
export async function openAccountMenu(page: Page, app: App, who: Person): Promise<void> {
  if (app === 'shop' && shopCompact(page)) return page.getByRole('button', { name: 'Menu', exact: true }).click()
  if (app === 'sia' && siaCompact(page)) await page.getByRole('button', { name: 'Open navigation' }).click()
  await page.getByRole('button', { name: new RegExp(`^(Account: )?${who.first}$`) }).click()
}

// ---------------------------------------------------------------- the API, as a signed-in person

export class Session {
  constructor(
    readonly context: BrowserContext,
    readonly app: App,
  ) {}

  async csrf(): Promise<string> {
    const found = (await this.context.cookies(ORIGIN[this.app])).find((c) => c.name === 'csrf_token')
    if (!found) throw new Error('no csrf_token cookie: not signed in?')
    return found.value
  }

  get(path: string): Promise<APIResponse> {
    return this.context.request.get(ORIGIN[this.app] + path)
  }

  /** A write as the web app sends it. `csrf: false` leaves the token out and changes nothing else. */
  async send(method: 'POST' | 'PATCH' | 'DELETE', path: string, data?: unknown, opts: { version?: number; csrf?: boolean } = {}): Promise<APIResponse> {
    const headers: Record<string, string> = { Origin: ORIGIN[this.app] }
    if (opts.csrf !== false) headers['X-CSRF-Token'] = await this.csrf()
    if (opts.version !== undefined) headers['If-Match'] = `"${opts.version}"`
    return this.context.request.fetch(ORIGIN[this.app] + path, { method, headers, data })
  }

  async ok<T>(what: string, answer: Promise<APIResponse>): Promise<T> {
    const r = await answer
    if (!r.ok()) throw new Error(`${what}: ${r.status()} ${await r.text()}`)
    return (r.status() === 204 ? undefined : await r.json()) as T
  }

  /** Whether this session still counts (GET /me: 200 or 401). */
  async alive(): Promise<number> {
    return (await this.get(`${IDENTITY}/me`)).status()
  }
}

/** Signs `who` in with requests alone (no page) in `context`: for test data, and where the way in is not the point. */
export async function signIn(context: BrowserContext, app: App, who: Person): Promise<Session> {
  const once = { maxRedirects: 0 } as const
  const start = await context.request.get(`${ORIGIN[app]}${IDENTITY}/auth/login?app=${app}`, once)
  expect(start.status(), 'the session service sends the browser to the sign-in service').toBe(302)
  const asked = new URL(start.headers()['location']!)
  const form = { ...Object.fromEntries(asked.searchParams), person: who.id }
  const back = await context.request.post(`${SIGNIN}/authorize`, { form, ...once })
  expect(back.status(), 'the sign-in service sends the browser back').toBe(303)
  const done = await context.request.get(back.headers()['location']!, once)
  const landed = new URL(done.headers()['location'] ?? 'about:blank', ORIGIN[app])
  expect(landed.searchParams.get('error'), 'the sign-in worked').toBeNull()
  const session = new Session(context, app)
  expect(await session.alive(), 'the session counts').toBe(200)
  return session
}

/** `signIn` in a context of its own; close `session.context` when done. */
export async function newSession(browser: Browser, app: App, who: Person): Promise<Session> {
  return signIn(await browser.newContext(), app, who)
}

/** A product that can be requested: paid (with a BBD cost) or Pro Bono. */
export async function product(staff: Session, name: string, probono = false): Promise<string> {
  const body = {
    name,
    type: 'MET',
    department: 'Meteorology',
    sellable: true,
    probono,
    threshold: 0,
    cost: probono ? null : '150.00',
    ...(probono ? { probonoMaxPerRequest: 2 } : {}),
  }
  const made = await staff.ok<{ id: string }>('product', staff.send('POST', `${CATALOG}/products`, body))
  return made.id
}

export { run }
