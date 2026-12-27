// Checks for the metrics dashboard's windowed telemetry read
// (src/main/telemetryReader.ts), which reads only a time window's rows
// from the tail of ~/.freyja/telemetry/compaction.jsonl.
// Run from the repo root:
//   npx tsx test-telemetry-window.mjs

import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const home = fs.mkdtempSync(path.join(os.tmpdir(), 'freyja-telemetry-'))
process.env.HOME = home // the reader takes its paths from the home directory
const dir = path.join(home, '.freyja', 'telemetry')
fs.mkdirSync(dir, { recursive: true })
const { readJsonlSince, readCompactionTelemetrySince } = await import('./src/main/telemetryReader.ts')

let failures = 0
async function check(name, fn) {
  try {
    await fn()
    console.log(`ok   ${name}`)
  } catch (err) {
    failures++
    console.log(`FAIL ${name}\n     ${err.message.split('\n').join('\n     ')}`)
  }
}

// Ten days of rows, about 6 MB: enough for the reader to step back from the
// end several times. Every 50th row carries a long summary, as a
// compaction_event does.
const T0 = 1_790_000_000
function rowsFor(from, to, every) {
  const rows = []
  for (let ts = from; ts < to; ts += every) {
    const row = { type: 'llm_call_metric', ts, session_id: `s${ts % 7}`, cost_usd: 0.01 }
    if (rows.length % 50 === 0) row.summary_text = 'x'.repeat(20_000)
    rows.push(row)
  }
  return rows
}
const write = (file, rows, tail = '') =>
  fs.writeFileSync(file, rows.map((r) => JSON.stringify(r)).join('\n') + '\n' + tail)
const tsOf = (rows) => rows.map((r) => r.ts)

const file = path.join(home, 'rows.jsonl')
const rows = rowsFor(T0, T0 + 10 * 86400, 60)
write(file, rows)

await check('each window returns exactly the rows at or after its start', async () => {
  for (const since of [T0 - 1, T0, T0 + 3 * 86400 + 30, T0 + 9.9 * 86400, T0 + 20 * 86400]) {
    const got = await readJsonlSince(file, since)
    assert.deepEqual(tsOf(got.rows), tsOf(rows.filter((r) => r.ts >= since)), `since ${since - T0}`)
    assert.equal(got.reachedStart, since <= T0, `reachedStart for since ${since - T0}`)
  }
})

await check('a half-written last line is left for the next read', async () => {
  const f = path.join(home, 'partial.jsonl')
  write(f, rows.slice(0, 100), '{"type":"llm_call_metric","ts":')
  const got = await readJsonlSince(f, T0)
  assert.equal(got.rows.length, 100)
})

await check('a row written late, within the slack, is still in its window', async () => {
  const f = path.join(home, 'late.jsonl')
  const late = rows.slice()
  const since = T0 + 5 * 86400
  const i = late.findIndex((r) => r.ts >= since)
  // Written after the rows of the next 20 minutes, though it happened at `since`.
  late.splice(i, 1)
  late.splice(i + 20, 0, { type: 'tool_call_metric', ts: since })
  write(f, late)
  const got = await readJsonlSince(f, since)
  assert.ok(got.rows.some((r) => r.type === 'tool_call_metric'))
  assert.equal(got.rows.length, rows.filter((r) => r.ts >= since).length)
})

await check('a missing file is an empty window that may go back further', async () => {
  assert.deepEqual(await readJsonlSince(path.join(home, 'none.jsonl'), T0), { rows: [], reachedStart: true })
})

await check('a window older than the live file also reads the rotated file', async () => {
  write(path.join(dir, 'compaction.jsonl.old'), rows.slice(0, 5000))
  write(path.join(dir, 'compaction.jsonl'), rows.slice(5000))
  const since = rows[4000].ts
  assert.deepEqual(tsOf(await readCompactionTelemetrySince(since)), tsOf(rows.slice(4000)))
  const recent = rows[9000].ts
  assert.deepEqual(tsOf(await readCompactionTelemetrySince(recent)), tsOf(rows.slice(9000)))
})

fs.rmSync(home, { recursive: true, force: true })
if (failures) {
  console.log(`\n${failures} failed`)
  process.exit(1)
}
console.log('\nall passed')
