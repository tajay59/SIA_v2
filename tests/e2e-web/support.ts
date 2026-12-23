/**
 * Test helpers for the browser journeys (TEST_STRATEGY §3 E2E). They talk to the dev stack the way other
 * services would: codes are claimed through identity's internal endpoint with notification-svc's service
 * token (as the real notification-svc does), and the database is only used to find the code reference and
 * to bootstrap the first admin (as migration does in production).
 */
import { execFileSync } from 'node:child_process'
import { createHmac, randomBytes } from 'node:crypto'
import AxeBuilder from '@axe-core/playwright'
import { expect, type Page, test } from '@playwright/test'

export const IDENTITY = process.env.IDENTITY_URL ?? 'http://localhost:18001'
const API = `${IDENTITY}/api/identity/v1`
const MONGO_CONTAINER = process.env.E2E_MONGO_CONTAINER ?? 'sia-dev-mongo-1'
const SERVICE_SECRET = process.env.E2E_SERVICE_SECRET ?? 'dev-notification-secret'

export const run = randomBytes(4).toString('hex')

/**
 * fetch with one retry when a kept-alive connection was closed by the server while idle (uvicorn closes
 * idle connections after 5 s; Node may still reuse them: "other side closed").
 */
export async function req(url: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(url, init)
  } catch (e) {
    if (e instanceof TypeError && /fetch failed/.test(e.message)) return fetch(url, init)
    throw e
  }
}
export const PASSWORD = `a long e2e password ${run}`

/** Evaluate JS in the dev Mongo (no host port is published) and return the printed JSON. */
export function mongo<T>(js: string): T {
  const out = execFileSync('docker', ['exec', MONGO_CONTAINER, 'mongosh', '--quiet', 'inventory', '--eval', `print(JSON.stringify((() => { ${js} })()))`], {
    encoding: 'utf8',
  })
  return JSON.parse(out.trim().split('\n').pop() ?? 'null') as T
}

let serviceToken: string | null = null
async function token(): Promise<string> {
  if (serviceToken) return serviceToken
  // OAuth client credentials at identity-svc's stand-in token endpoint (AUTH_MODE=own), as notification-svc does.
  const r = await req(`${API}/internal/token`, {
    method: 'POST',
    headers: {
      'content-type': 'application/x-www-form-urlencoded',
      authorization: `Basic ${Buffer.from(`stores-notification:${SERVICE_SECRET}`).toString('base64')}`,
    },
    body: new URLSearchParams({ grant_type: 'client_credentials', scope: 'codes:claim' }).toString(),
  })
  if (!r.ok) throw new Error(`service token: ${r.status} ${await r.text()}`)
  serviceToken = ((await r.json()) as { access_token: string }).access_token
  return serviceToken
}

const MAILPIT = process.env.MAILPIT_URL ?? 'http://localhost:18025'
const SUBJECTS = { verify_email: 'verification code', reset_password: 'Reset your' } as const

/** The newest emailed code (notification-svc -> Mailpit), if a message arrived after `since`. */
async function codeFromMailpit(email: string, kind: keyof typeof SUBJECTS, since: number): Promise<string | null> {
  const q = encodeURIComponent(`to:"${email}" subject:"${SUBJECTS[kind]}"`)
  const r = await req(`${MAILPIT}/api/v1/search?query=${q}&limit=1`).catch(() => null)
  if (!r?.ok) return null
  const msg = ((await r.json()) as { messages?: { ID: string; Created: string }[] }).messages?.[0]
  if (!msg || Date.parse(msg.Created) < since - 2000) return null
  const full = await req(`${MAILPIT}/api/v1/message/${msg.ID}`)
  const m = /\b(\d{6})\b/.exec(((await full.json()) as { Text: string }).Text)
  return m ? m[1] : null
}

/**
 * The code a person would receive: read from the email in Mailpit when notification-svc runs (it claims the code
 * from identity first), otherwise claimed directly from identity as notification-svc would.
 */
export async function claimCode(email: string, kind: 'verify_email' | 'reset_password' = 'verify_email'): Promise<string> {
  const since = Date.now()
  for (let i = 0; i < 60; i++) {
    const mailed = await codeFromMailpit(email, kind, since)
    if (mailed) return mailed
    const ref = mongo<string | null>(`
      const a = db.accounts.findOne({ email: ${JSON.stringify(email.toLowerCase())} });
      if (!a) return null;
      const t = db.temp.find({ accountId: a.id, kind: ${JSON.stringify(kind)} }).sort({ _id: -1 }).limit(1).toArray()[0];
      return t ? t.id : null;`)
    if (ref) {
      const r = await req(`${API}/internal/codes/${ref}`, { headers: { Authorization: `Bearer ${await token()}` } })
      if (r.ok) return String(((await r.json()) as { code: string }).code)
    }
    await new Promise((res) => setTimeout(res, 250))
  }
  throw new Error(`no ${kind} code for ${email}`)
}

async function post(path: string, body: unknown): Promise<Response> {
  return req(`${API}${path}`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
}

/** An ACTIVE @cimh.edu.bb account, made through the public API (register + verify). */
export async function activeCimhAccount(prefix: string): Promise<string> {
  const email = `${prefix}.${run}@cimh.edu.bb`
  const r = await post('/auth/register', { firstname: 'E2e', lastname: prefix, email, password: PASSWORD, country: 'BB' })
  if (r.status !== 202) throw new Error(`register ${email}: ${r.status} ${await r.text()}`)
  const v = await post('/auth/verify', { email, code: await claimCode(email) })
  if (!v.ok) throw new Error(`verify ${email}: ${v.status}`)
  return email
}

/** First admins come from migration (CLAUDE.md); in dev the role is set directly. */
let adminSeq = 0
export async function adminAccount(): Promise<string> {
  // A new address per call: several specs in one run each need their own admin.
  const email = await activeCimhAccount(`admin${++adminSeq}`)
  mongo(`db.accounts.updateOne({ email: ${JSON.stringify(email)} }, { $set: { role: 'admin' }, $inc: { version: 1 } }); return true`)
  return email
}

/** RFC 6238 TOTP (SHA-1, 30 s, 6 digits) from a base32 key, as an authenticator app computes it. */
export function totp(secret: string, at = Date.now()): string {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'
  const clean = secret.replace(/[\s=]/g, '').toUpperCase()
  let bits = ''
  for (const ch of clean) bits += alphabet.indexOf(ch).toString(2).padStart(5, '0')
  const key = Buffer.from(bits.match(/.{8}/g)!.map((b) => parseInt(b, 2)))
  const counter = Buffer.alloc(8)
  counter.writeBigUInt64BE(BigInt(Math.floor(at / 1000 / 30)))
  const h = createHmac('sha1', key).update(counter).digest()
  const o = h[h.length - 1]! & 15
  return String((h.readUInt32BE(o) & 0x7fffffff) % 1_000_000).padStart(6, '0')
}

/** Identity refuses a TOTP step twice (replay protection): wait for the next 30 s window. */
export async function nextTotpWindow(): Promise<void> {
  const left = 30_000 - (Date.now() % 30_000)
  await new Promise((r) => setTimeout(r, left + 500))
}

/** An admin with MFA already on (set up through the API, as the admin would in A-20). Returns the TOTP key. */
export async function adminWithMfa(): Promise<{ email: string; key: string }> {
  const email = await adminAccount()
  const login = await post('/auth/login', { email, password: PASSWORD, client: 'mobile' })
  if (!login.ok) throw new Error(`admin login: ${login.status}`)
  const auth = { Authorization: `Bearer ${((await login.json()) as { accessToken: string }).accessToken}`, 'content-type': 'application/json' }
  const setup = await req(`${API}/auth/mfa/setup`, { method: 'POST', headers: auth })
  const uri = ((await setup.json()) as { otpauthUri: string }).otpauthUri
  const key = new URL(uri).searchParams.get('secret')!
  const confirm = await req(`${API}/auth/mfa/confirm`, { method: 'POST', headers: auth, body: JSON.stringify({ totp: totp(key) }) })
  if (confirm.status !== 204) throw new Error(`mfa confirm: ${confirm.status} ${await confirm.text()}`)
  return { email, key }
}

/** An ACTIVE staff account (dev: the role is set directly, as for the first admin). */
let staffSeq = 0
export async function staffAccount(prefix = 'staff'): Promise<string> {
  const email = await activeCimhAccount(`${prefix}${++staffSeq}`)
  mongo(`db.accounts.updateOne({ email: ${JSON.stringify(email)} }, { $set: { role: 'staff' }, $inc: { version: 1 } }); return true`)
  return email
}

export const CATALOG = process.env.CATALOG_URL ?? 'http://localhost:18002'

/** A Bearer token for an account (mobile-style login), for setting up data through the APIs. */
export async function bearer(email: string): Promise<string> {
  const r = await req(`${API}/auth/login`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ email, password: PASSWORD, client: 'mobile' }),
  })
  if (!r.ok) throw new Error(`login ${email}: ${r.status} ${await r.text()}`)
  return ((await r.json()) as { accessToken: string }).accessToken
}

/** A product created through catalog-svc by a staff member; returns its id. */
export async function apiProduct(staffEmail: string, name: string, threshold = 0): Promise<string> {
  const r = await req(`${CATALOG}/api/catalog/v1/products`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${await bearer(staffEmail)}` },
    body: JSON.stringify({ name, type: 'EQUIP', department: 'Hydrology', sellable: false, probono: false, threshold }),
  })
  if (r.status !== 201) throw new Error(`product: ${r.status} ${await r.text()}`)
  return ((await r.json()) as { id: string }).id
}

// ---------------------------------------------------------------- orders (P5 journeys)

export const INVENTORY = process.env.INVENTORY_URL ?? 'http://localhost:18004'
export const ORDERS = process.env.ORDERS_URL ?? 'http://localhost:18005'

/** An ACTIVE customer in organisation `org` (registered + verified through the API; approval set in the dev DB). */
let customerSeq = 0
export async function customerAccount(prefix = 'customer', org = `ORGE2E${run}`): Promise<string> {
  const email = `${prefix}${++customerSeq}.${run}@example.org`
  const r = await post('/auth/register', { firstname: 'Cass', lastname: `Tomer${customerSeq}`, email, password: PASSWORD, country: 'BB', organisationText: 'E2E Met Office' })
  if (r.status !== 202) throw new Error(`register ${email}: ${r.status} ${await r.text()}`)
  const v = await post('/auth/verify', { email, code: await claimCode(email) })
  if (!v.ok) throw new Error(`verify ${email}: ${v.status}`)
  mongo(`db.accounts.updateOne({ email: ${JSON.stringify(email)} }, { $set: { status: 'ACTIVE', organisationId: ${JSON.stringify(org)} }, $inc: { version: 1 } }); return true`)
  return email
}

/** A requestable product: paid (sellable, with a BBD cost) or Pro Bono (with a per-request cap). */
export async function orderableProduct(staffEmail: string, name: string, opts: { probono?: boolean; cost?: string; cap?: number } = {}): Promise<string> {
  const body = { name, type: 'MET', department: 'Meteorology', sellable: true, probono: !!opts.probono, threshold: 0,
    cost: opts.cost ?? null, ...(opts.cap ? { probonoMaxPerRequest: opts.cap } : {}) }  // prettier-ignore
  const r = await req(`${CATALOG}/api/catalog/v1/products`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${await bearer(staffEmail)}` },
    body: JSON.stringify(body),
  })
  if (r.status !== 201) throw new Error(`product: ${r.status} ${await r.text()}`)
  return ((await r.json()) as { id: string }).id
}

/** `n` units of a product stowed on a new shelf (through inventory-svc, as staff would scan them). */
export async function stowUnits(staffEmail: string, productId: string, n: number): Promise<string[]> {
  const auth = { 'content-type': 'application/json', authorization: `Bearer ${await bearer(staffEmail)}` }
  const inv = `${INVENTORY}/api/inventory/v1`
  const j = async (path: string, body: unknown, extra: Record<string, string> = {}) => {
    const r = await req(`${inv}${path}`, { method: 'POST', headers: { ...auth, ...extra }, body: JSON.stringify(body) })
    if (!r.ok) throw new Error(`${path}: ${r.status} ${await r.text()}`)
    return r.json() as Promise<Record<string, any>>
  }
  const site = await j('/sites', { name: `Order site ${run}`, country: 'BB' })
  const loc = await j(`/sites/${site.barcode}/locations`, { name: `Order bay ${run}` })
  const shelf = (await j(`/locations/${loc.barcode}/shelves`, { count: 1 })).items[0].barcode as string
  // A new product's stock copy arrives over Kafka; labels fall back to catalog-svc if it hasn't yet.
  const units = (await j('/labels', { productId, quantity: n, format: 'csv' })).barcodes as string[]
  for (const u of units) await j('/stow', { unit: u, shelf }, { 'Idempotency-Key': `${u}-stow` })
  return units
}

/** True when SIA shows its phone/tablet layout (the header nav becomes a drawer below Vuetify `lg`, 1280 px). */
export const siaCompact = (page: Page) => (page.viewportSize()?.width ?? 1280) < 1280
/** True when SHOP shows its phone layout (bottom navigation below Vuetify `md`, 960 px). */
export const shopCompact = (page: Page) => (page.viewportSize()?.width ?? 1280) < 960

/**
 * Go to a SIA screen through the left navigation drawer: always open on desktop, behind "Open navigation"
 * on smaller screens. `group` (Reports/Admin) is kept for readability; the drawer lists every link.
 */
export async function siaGo(page: Page, name: string, _group?: 'Reports' | 'Admin'): Promise<void> {
  if (siaCompact(page)) {
    await page.getByRole('button', { name: 'Open navigation' }).click()
    await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name, exact: true }).click()
    return
  }
  await page.getByRole('navigation', { name: 'Main' }).getByRole('link', { name, exact: true }).click()
}

/**
 * The open dialog has 0 serious/critical axe issues (WCAG 2.1 A/AA + 2.2 AA). With SHOTS=<folder> set it also
 * saves a screenshot, for looking at a change by eye.
 */
export async function auditDialog(page: Page, name: string): Promise<void> {
  await expect(page.getByRole('dialog').last()).toBeVisible() // the topmost, when one dialog opens another
  await settle(page)
  const result = await new AxeBuilder({ page })
    .include('.v-dialog.v-overlay--active .v-overlay__content') // the dialog only: an open toast is an overlay too
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze()
  const found = result.violations.filter((v) => v.impact === 'serious' || v.impact === 'critical').map((v) => `${name}: ${v.id} ${v.help} — ${v.nodes.slice(0, 3).map((n) => `${n.target.join(" ")} ${n.failureSummary ?? ""}`).join(" | ")}`)
  expect(found, found.join('\n')).toEqual([])
  await shot(page, name)
}
/** Waits until entrance motion has finished (infinite loops such as a breathing ring are left running). */
export async function settle(page: Page): Promise<void> {
  await page.waitForFunction(() =>
    document.getAnimations().every((a) => a.playState !== 'running' || a.effect?.getTiming().iterations === Infinity),
  )
}
/** axe on one part of a page (e.g. a pane that opens in place), same tags and bar as `auditDialog`. */
export async function auditPart(page: Page, selector: string, name: string): Promise<void> {
  await settle(page) // a pane that is still fading in reads as low contrast (J-03 send step, CI 2026-11-19)
  const result = await new AxeBuilder({ page })
    .include(selector)
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze()
  const found = result.violations.filter((v) => v.impact === 'serious' || v.impact === 'critical').map((v) => `${name}: ${v.id} ${v.help} — ${v.nodes.slice(0, 3).map((n) => `${n.target.join(" ")} ${n.failureSummary ?? ""}`).join(" | ")}`)
  expect(found, found.join('\n')).toEqual([])
}
/** `fullPage: false` for pages with a sticky split pane: Chromium's full-page capture resizes the viewport and catches
 * them mid re-layout (the S-11/S-12 document pane came out half-drawn). */
export async function shot(page: Page, name: string, { fullPage = true }: { fullPage?: boolean } = {}): Promise<void> {
  if (!process.env.SHOTS) return
  await settle(page)
  await page.screenshot({ path: `${process.env.SHOTS}/${test.info().project.name}-${name}.png`, fullPage })
}

/**
 * Page errors that count as problems. WebKit reports a fetch it cancels because the page navigated
 * ("… due to access control checks") as a page error even when the app handled the rejection; that one
 * message is a browser quirk, not an app bug. Everything else counts.
 */
export const isRealPageError = (e: Error) => !/due to access control checks\.?$/.test(e.message)

/** A real one-page PDF (valid xref) that pdf.js can draw, for uploads such as the signed agreement. */
export function onePagePdf(text: string): Buffer {
  const objs = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
  ]
  const stream = `BT /F1 18 Tf 72 760 Td (${text.replace(/[()\\]/g, '\\$&')}) Tj ET`
  objs.push(`<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`)
  objs.push('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')
  let out = '%PDF-1.4\n'
  const offsets: number[] = []
  objs.forEach((o, i) => {
    offsets.push(out.length)
    out += `${i + 1} 0 obj\n${o}\nendobj\n`
  })
  const xref = out.length
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n${offsets.map((n) => `${String(n).padStart(10, '0')} 00000 n \n`).join('')}`
  out += `trailer\n<< /Size ${objs.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`
  return Buffer.from(out, 'latin1')
}
