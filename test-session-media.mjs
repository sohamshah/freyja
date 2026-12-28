// A chat with many images: its images live in the media store, its saves
// stay small, and its window loses nothing when it dies mid-turn.
// On 2026-12-28 a chat with ~1 GB of inline images failed to save three times
// without a word, then crashed the window. Drives the real store, the real
// session files and the real media store. Run from the repo root:
//   npx tsx test-session-media.mjs
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'freyja-media-test-'))
process.env.HOME = home
process.env.FREYJA_HOME = path.join(home, '.freyja')
const sessionsDir = path.join(home, '.freyja', 'sessions')
fs.mkdirSync(sessionsDir, { recursive: true })

const { useHarness } = await import('./src/renderer/state/store.ts')
const { getFrameObjectUrl } = await import('./src/renderer/lib/frameMedia.ts')
const persistence = await import('./src/main/persistence.ts')
const media = await import('./src/main/mediaStore.ts')
const { parseMediaUrl, mediaUrl } = await import('./src/shared/media.ts')
const { createCrashReloader } = await import('./src/main/crashReload.ts')

let failures = 0
async function check(name, fn) {
  try {
    await fn()
    console.log(`ok   ${name}`)
  } catch (err) {
    failures++
    console.log(`FAIL ${name}\n     ${err.stack}`)
  }
}

const picture = (n, bytes = 300_000) => {
  const raw = Buffer.alloc(bytes, n)
  return { base64: raw.toString('base64'), sha256: crypto.createHash('sha256').update(raw).digest('hex') }
}
const storedBytes = (url) => {
  const ref = parseMediaUrl(url)
  return media.readStoredImageBase64(ref.sha256, ref.mimeType)
}

// The app, with main's own save, load and event handling behind the bridge
// api and no window in between.
const clone = (value) => JSON.parse(JSON.stringify(value))
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
let saveError = null
let reads = 0
globalThis.window = {
  harness: {
    sendCommand: async () => ({ ok: true }),
    sessionList: async () => ({ ok: true, sessions: [] }),
    sessionIndexSave: async () => ({ ok: true }),
    sessionLoad: async (id) => {
      const session = persistence.loadSession(id)
      const read = clone({ ok: true, session, missed: persistence.missedSessionEvents(id, session?.slice) })
      await sleep(5 * ++reads)
      return read
    },
    sessionSave: async (payload) => {
      if (saveError) return { ok: false, error: saveError }
      return { ok: true, ...(await persistence.saveSession(clone(payload))) }
    },
  },
}

const SID = 'chat-1'
const eventsFile = path.join(sessionsDir, `${SID}.events.jsonl`)
const state = () => useHarness.getState()
let seq = 1_000
/** The bridge sends an event: to its file, and to the window unless it is dead. */
function send(event, { windowDead = false } = {}) {
  const ev = { sessionId: SID, _seq: ++seq, ...event }
  const row = { ...clone(ev), _t: Date.now() }
  media.externalizeEventMedia(row)
  fs.appendFileSync(eventsFile, JSON.stringify(row) + '\n')
  if (windowDead) return ev
  media.externalizeEventMedia(ev)
  state().handleEvent({ ...ev, receivedAt: Date.now() })
  return ev
}
const savedText = () => fs.readFileSync(path.join(sessionsDir, `${SID}.json`), 'utf8')
/** A new page: nothing in memory but the session's row. */
function reloadPage() {
  useHarness.setState({
    activeSessionId: 'other', messages: [], toolCalls: {}, toolCallOrder: [], sessionArchive: {},
    isStreaming: false, currentStreamingMessageId: null, currentTurnId: null, lastEventSeq: undefined,
  })
}
const replyText = (slice) =>
  slice.messages.filter((m) => m.role === 'assistant')
    .map((m) => m.parts.filter((p) => p.type === 'text').map((p) => p.text).join('')).join('|')

useHarness.setState({
  activeSessionId: SID,
  sessions: [SID, 'other'].map((id) => ({
    id, title: id, workspace: '~/', model: 'claude-sonnet-4-6', reasoningLevel: 'medium',
    coordinationStrategy: 'bus', createdAt: 1, updatedAt: 1, messageCount: 1,
    totalInputTokens: 0, totalOutputTokens: 0, cacheReadTokens: 0,
  })),
})

await check('a turn full of images saves small, and every image still shows', async () => {
  const attached = picture(200)
  useHarness.setState({
    pendingAttachments: [{
      id: 'att-1', type: 'image', mimeType: 'image/png', dataBase64: attached.base64,
      previewUrl: `data:image/png;base64,${attached.base64}`, sizeBytes: 1,
    }],
  })
  await state().sendMessage('draw')
  send({ type: 'turn_start', turnId: 't1', at: Date.now() })
  const pictures = Array.from({ length: 20 }, (_, i) => picture(i + 1))
  pictures.forEach(({ base64 }, i) => {
    send({ type: 'tool_use_start', id: `c${i}`, name: 'generate_image' })
    send({ type: 'screenshot_frame', pngBase64: base64, mimeType: 'image/png', width: 1, height: 1, takenAt: 1 })
    send({
      type: 'tool_result', id: `c${i}`, preview: 'ok', isError: false, durationMs: 1,
      images: [{ dataBase64: base64, mimeType: 'image/png', width: 1, height: 1 }],
    })
  })
  send({ type: 'turn_complete', turnId: 't1' })
  await state().persistSession(SID)

  assert.ok(savedText().length < 100_000, `saved ${savedText().length} bytes for 21 images`)
  // The window lets go of the attachment's bytes too, once they are stored.
  assert.ok(JSON.stringify(state().messages).length < 10_000)
  const { slice } = persistence.loadSession(SID)
  assert.equal(storedBytes(slice.messages[0].attachments[0].previewUrl), attached.base64)
  pictures.forEach(({ base64 }, i) => {
    assert.equal(storedBytes(getFrameObjectUrl(slice.toolCalls[`c${i}`].resultImages[0])), base64)
    assert.equal(storedBytes(getFrameObjectUrl(slice.toolCalls[`c${i}`].frame)), base64)
  })
})

await check('a session saved with its images inline opens with references, and exports whole', async () => {
  const [a, b] = [picture(60), picture(61)]
  const svg = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"/>').toString('base64')
  const image = (pngBase64, mimeType = 'image/png') => ({ pngBase64, mimeType, width: 1, height: 1, takenAt: 1 })
  const odd = `${a.base64}\n` // not canonical: storing it would change it
  const legacy = {
    version: 1, id: 'legacy', title: 'legacy', model: 'm', createdAt: 1, updatedAt: 1, messageCount: 1,
    slice: {
      messages: [{
        id: 'm1', role: 'user', parts: [], createdAt: 1,
        attachments: [{ id: 'x', type: 'image', previewUrl: `data:image/png;base64,${b.base64}` }],
      }],
      toolCalls: { c: { id: 'c', name: 'n', frame: image(a.base64), resultImages: [image(svg, 'image/svg+xml'), image(odd)] } },
      toolCallOrder: ['c'],
    },
  }
  fs.writeFileSync(path.join(sessionsDir, 'legacy.json'), JSON.stringify(legacy))
  const { slice } = persistence.loadSession('legacy')
  assert.equal(slice.toolCalls.c.frame.sha256, a.sha256)
  assert.ok(!('pngBase64' in slice.toolCalls.c.frame))
  assert.equal(slice.toolCalls.c.resultImages[1].pngBase64, odd)
  assert.equal(slice.messages[0].attachments[0].previewUrl, mediaUrl(b.sha256, 'image/png'))

  const dest = path.join(home, 'export.json')
  assert.ok((await persistence.exportSessionToFile('legacy', dest)).ok)
  const exported = JSON.parse(fs.readFileSync(dest, 'utf8')).slice
  assert.equal(exported.toolCalls.c.frame.pngBase64, a.base64)
  assert.equal(exported.toolCalls.c.resultImages[0].pngBase64, svg)
  assert.equal(exported.messages[0].attachments[0].previewUrl, `data:image/png;base64,${b.base64}`)
})

await check('a turn the window died in is read back, each event once', async () => {
  const shot = picture(90)
  const before = state().messages.length
  await state().sendMessage('again')
  send({ type: 'turn_start', turnId: 't2', at: Date.now() })
  send({ type: 'text_delta', text: 'one ' })
  await state().persistSession(SID)
  // The page dies here. The bridge keeps working.
  const two = send({ type: 'text_delta', text: 'two ' }, { windowDead: true })
  send({ type: 'tool_use_start', id: 'd1', name: 'generate_image' }, { windowDead: true })
  send({
    type: 'tool_result', id: 'd1', preview: 'ok', isError: false, durationMs: 1,
    images: [{ dataBase64: shot.base64, mimeType: 'image/png', width: 1, height: 1 }],
  }, { windowDead: true })
  reloadPage()
  // The new page opens the chat, and the reply goes on while it is read.
  const opening = state().switchSession(SID)
  send({ type: 'text_delta', text: 'three ' })
  await opening
  await sleep(30)
  // Main had read this one from the file before it got to send it.
  state().handleEvent({ ...two, receivedAt: Date.now() })
  send({ type: 'text_delta', text: 'four' })
  send({ type: 'turn_complete', turnId: 't2' })

  const slice = state()
  assert.equal(slice.messages.length, before + 2)
  assert.equal(replyText(slice).split('|').at(-1), 'one two three four')
  assert.equal(slice.isStreaming, false)
  assert.equal(slice.toolCalls.d1.status, 'success')
  assert.equal(slice.toolCalls.d1.resultImages[0].sha256, shot.sha256)
  await state().persistSession(SID)
  assert.deepEqual(persistence.missedSessionEvents(SID, JSON.parse(savedText()).slice), [])
})

await check('a save that fails says so', async () => {
  saveError = 'ENOSPC: no space left on device'
  useHarness.setState({ toast: null })
  await assert.rejects(state().persistSession(SID))
  assert.equal(state().toast.tone, 'danger')
  assert.match(state().toast.message, /chat-1.*could not be saved.*no space left/)
  saveError = null
})

await check('a media address names a stored image and nothing else', () => {
  const { sha256 } = picture(1)
  assert.deepEqual(parseMediaUrl(mediaUrl(sha256, 'image/png')), { sha256, mimeType: 'image/png' })
  for (const url of [
    'freyja-media://media/../../settings.json?type=image/png',
    `freyja-media://media/${sha256}/../x?type=image/png`,
    `freyja-media://media/${sha256}?type=text/html`,
    `file:///${sha256}?type=image/png`,
  ]) assert.equal(parseMediaUrl(url), null, url)
})

await check('a page that keeps crashing stops reloading by itself', () => {
  let now = 0
  const reloader = createCrashReloader(() => now)
  assert.deepEqual([reloader.mayReload(), reloader.mayReload(), reloader.mayReload()], [true, true, false])
  now = 10 * 60_000
  assert.equal(reloader.mayReload(), true)
})

fs.rmSync(home, { recursive: true, force: true })
if (failures) {
  console.log(`\n${failures} failed`)
  process.exit(1)
}
process.exit(0)
