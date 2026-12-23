// @vitest-environment jsdom
// Suite mode: the announcement socket ends with 4401 when the 15-minute token runs out. The gateway puts a new token
// on the next connection, so the page reconnects; a socket that never got its snapshot is a visitor's: poll.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const get = vi.fn().mockResolvedValue({ data: { items: [] }, response: new Response(null, { status: 200 }) })
vi.mock('@cimh/web-api', () => ({
  catalogClient: () => ({ GET: get }),
  identityClient: () => ({ GET: vi.fn(), POST: vi.fn() }),
  readCookie: () => 'csrf',
}))

class Socket {
  static all: Socket[] = []
  onopen?: () => void
  onmessage?: (ev: { data: string }) => void
  onclose?: (ev: { code: number }) => void
  constructor(readonly url: string) {
    Socket.all.push(this)
  }
  close() {}
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.resetModules()
  Socket.all = []
  vi.stubGlobal('WebSocket', Socket)
  vi.stubEnv('VITE_AUTH_MODE', 'suite')
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

async function open() {
  const mod = await import('../src/announcements')
  const feed = mod.useAnnouncementFeed('sia')
  await vi.advanceTimersByTimeAsync(1)
  expect(Socket.all).toHaveLength(1)
  Socket.all[0]!.onopen?.()
  return feed
}

it('reconnects when a socket that was served ends with 4401', async () => {
  const feed = await open()
  Socket.all[0]!.onmessage?.({ data: JSON.stringify({ type: 'snapshot', items: [] }) })
  Socket.all[0]!.onclose?.({ code: 4401 })
  await vi.advanceTimersByTimeAsync(1_500)
  expect(Socket.all).toHaveLength(2)
  feed.stop()
})

it('polls when the socket was refused before its snapshot', async () => {
  const feed = await open()
  Socket.all[0]!.onclose?.({ code: 4401 })
  await vi.advanceTimersByTimeAsync(5_000)
  expect(Socket.all).toHaveLength(1)
  feed.stop()
})
