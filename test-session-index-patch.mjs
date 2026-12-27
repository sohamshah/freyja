// Index saves send only the rows that changed. Every turn used to send all
// ~3,600 rows (20 MB, mostly sub-agent tasks) to main. Run from the repo root:
//   npx tsx test-session-index-patch.mjs
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'freyja-index-patch-test-'))
process.env.HOME = home
const { useHarness, sameIndexRow } = await import('./src/renderer/state/store.ts')

let failures = 0
async function check(name, fn) {
  try {
    await fn()
    console.log(`ok   ${name}`)
  } catch (err) {
    failures++
    console.log(`FAIL ${name}\n     ${err.message}`)
  }
}

const row = (id, extra = {}) => ({
  id, title: id, workspace: '~/', model: 'm', reasoningLevel: 'medium', coordinationStrategy: 'bus',
  createdAt: 1, updatedAt: 2, messageCount: 1, totalInputTokens: 0, totalOutputTokens: 0,
  cacheReadTokens: 0, task: `task of ${id}`, ...extra,
})

function seed(rows, harness) {
  globalThis.window = globalThis.window ?? {}
  window.harness = harness
  useHarness.setState({ activeSessionId: 'none', sessionArchive: {}, sessions: rows })
}

const calls = []
let patchAnswer = () => ({ ok: true, missing: [] })
let saveAnswer = () => ({ ok: true })
const harness = {
  sessionIndexSave: async (rows) => { calls.push(['save', rows.map((r) => r.id)]); return saveAnswer() },
  sessionIndexPatch: async ({ rows, keep }) => {
    calls.push(['patch', rows.map((r) => r.id), [...keep].sort()])
    return patchAnswer()
  },
}
const H = () => useHarness.getState()

await check('the first save sends every row; the next sends only the changed one', async () => {
  seed([row('a'), row('b'), row('c')], harness)
  calls.length = 0
  await H().persistSessionIndex()
  assert.deepEqual(calls, [['save', ['a', 'b', 'c']]])
  useHarness.setState({ sessions: [row('a'), row('b', { title: 'renamed' }), row('c')] })
  await H().persistSessionIndex()
  assert.deepEqual(calls[1], ['patch', ['b'], ['a', 'b', 'c']])
})

await check('a session gone from the list is left out of keep', async () => {
  calls.length = 0
  useHarness.setState({ sessions: [row('a'), row('b', { title: 'renamed' })] })
  await H().persistSessionIndex()
  assert.deepEqual(calls, [['patch', [], ['a', 'b']]])
})

await check('rows main no longer holds are sent in full', async () => {
  calls.length = 0
  patchAnswer = () => ({ ok: true, missing: ['a'] })
  useHarness.setState({ sessions: [row('a'), row('b', { title: 'again' })] })
  await H().persistSessionIndex()
  assert.deepEqual(calls, [['patch', ['b'], ['a', 'b']], ['save', ['a', 'b']]])
  patchAnswer = () => ({ ok: true, missing: [] })
})

await check('after a failed save the next save sends every row', async () => {
  calls.length = 0
  saveAnswer = () => ({ ok: true })
  patchAnswer = () => ({ ok: false, error: 'disk full' })
  useHarness.setState({ sessions: [row('a'), row('b', { title: 'once more' })] })
  await assert.rejects(H().persistSessionIndex(), /disk full/)
  patchAnswer = () => ({ ok: true, missing: [] })
  await H().persistSessionIndex()
  assert.deepEqual(calls[1], ['save', ['a', 'b']])
})

await check('rows compare by value: a new child array with the same ids is no change', async () => {
  assert.equal(sameIndexRow(row('a', { childSessionIds: ['x'] }), row('a', { childSessionIds: ['x'] })), true)
  assert.equal(sameIndexRow(row('a', { childSessionIds: ['x'] }), row('a', { childSessionIds: ['y'] })), false)
  assert.equal(sameIndexRow(row('a'), row('a', { completed: true })), false)
  assert.equal(sameIndexRow(undefined, row('a')), false)
})

fs.rmSync(home, { recursive: true, force: true })
if (failures) {
  console.log(`\n${failures} failure(s)`)
  process.exit(1)
}
console.log('\nall passed')
process.exit(0)
