/** An announcement for staff reaches an open SIA page over the socket, which must know the person is staff. */
import { expect, test } from '@playwright/test'
import { CATALOG, newSession, person, run, SIA, signIn } from './support'

interface Announcement {
  id: string
  version: number
}

test('an announcement for SIA appears on an open page over the socket', async ({ page, context, browser }) => {
  const message = `Stock count at noon ${test.info().project.name} ${test.info().retry} ${run}`
  // What the socket itself says: the page also asks every two minutes, which must not pass for it.
  const frames: string[] = []
  page.on('websocket', (ws) => {
    if (ws.url().includes('/announcements/stream')) ws.on('framereceived', (f) => frames.push(String(f.payload)))
  })
  await signIn(context, 'sia', await person('staff', 'Story'))
  await page.goto(SIA)
  await expect.poll(() => frames.some((f) => f.includes('"snapshot"')), { message: 'the socket is open' }).toBe(true)

  const desk = await newSession(browser, 'sia', await person('admin', 'Ash'))
  const body = { message, tone: 'INFO', audience: 'SIA', ttl: { preset: '1h' } }
  const path = `${CATALOG}/admin/announcements`
  const made = await desk.ok<Announcement>('announcement', desk.send('POST', path, body))
  try {
    await expect.poll(() => frames.some((f) => f.includes('"upsert"') && f.includes(message)), { message: 'sent over the socket' }).toBe(true)
    await expect(page.getByRole('region', { name: 'Announcements' }).getByText(message)).toBeVisible()
  } finally {
    await desk.ok('end it', desk.send('DELETE', `${path}/${made.id}`, undefined, { version: made.version }))
    await desk.context.close()
  }
  await expect(page.getByText(message)).toHaveCount(0)
})
