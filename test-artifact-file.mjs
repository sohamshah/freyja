// Reading an artifact for the viewers: no size limit. Bytes are never sent
// (the viewer loads them from the preview origin), and text too long for one
// string comes in parts that join up exactly. Run from the repo root:
//   npx tsx test-artifact-file.mjs
import assert from 'node:assert/strict'
import crypto from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { readArtifactFile } from './src/main/artifactFile.ts'
import { textRows, MAX_ROW_CHARS } from './src/renderer/lib/textRows.ts'
import { ARTIFACT_PART_BYTES, ARTIFACT_WHOLE_BYTES } from './src/shared/events.ts'

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'freyja-artifact-file-'))
const write = (name, data) => {
  const p = path.join(dir, name)
  fs.writeFileSync(p, data)
  return p
}
const sha = (data) => crypto.createHash('sha256').update(data).digest('hex')

/** Walk a file part by part and return the parts, first to last. */
async function walk(p, backwards) {
  const size = fs.statSync(p).size
  const parts = []
  let request = backwards ? { before: size } : undefined
  for (;;) {
    const r = await readArtifactFile(p, request)
    assert.equal(r.ok, true)
    parts.push(r)
    if (backwards ? r.part.start === 0 : r.part.end === size) break
    request = backwards ? { before: r.part.start } : { from: r.part.end }
  }
  return backwards ? parts.reverse() : parts
}

try {
  // An image past the old 5 MB limit opens, and its bytes stay on disk.
  const image = await readArtifactFile(write('big.png', Buffer.alloc(6 * 1024 * 1024, 1)))
  assert.deepEqual(
    [image.ok, image.binary, image.content, image.mimeType, image.size],
    [true, true, null, 'image/png', 6 * 1024 * 1024],
  )

  // Text between the old limit and the part limit comes whole, with the hash
  // the editor needs.
  const text = 'line of text\n'.repeat(500_000)
  const whole = await readArtifactFile(write('notes.txt', text))
  assert.equal(whole.content, text)
  assert.equal(whole.part, undefined)
  assert.equal(whole.sha256, sha(text))

  // SVG is text: it has a source to read and annotate.
  assert.equal((await readArtifactFile(write('a.svg', '<svg/>'))).content, '<svg/>')

  // An unknown extension is text unless its bytes say otherwise.
  assert.equal((await readArtifactFile(write('prose.foo', 'words'))).content, 'words')
  assert.equal((await readArtifactFile(write('tool', Buffer.from([0x7f, 0x45, 0, 1])))).binary, true)

  // A log too long to load whole: the parts join up to exactly the file, start
  // and end at lines, and know their line numbers, in both directions.
  const lines = []
  for (let i = 0, bytes = 0; bytes < ARTIFACT_WHOLE_BYTES + ARTIFACT_PART_BYTES; i++) {
    lines.push(`${i + 1} ${'é'.repeat(i % 90)}`)
    bytes += Buffer.byteLength(lines[i]) + 1
  }
  const log = lines.join('\n') + '\n'
  const logPath = write('run.log', log)
  for (const backwards of [false, true]) {
    const parts = await walk(logPath, backwards)
    assert.ok(parts.length > 4)
    assert.equal(sha(parts.map((p) => p.content).join('')), sha(log))
    for (const p of parts) {
      assert.equal(p.sha256, undefined, 'a part has no hash, so it cannot be saved over the file')
      assert.ok(p.content.startsWith(`${p.part.firstLine} `), `line ${p.part.firstLine}`)
      assert.ok(p.part.end - p.part.start <= ARTIFACT_PART_BYTES)
    }
  }

  // One line longer than a part is cut between characters, never inside one.
  const oneLine = 'a€'.repeat((ARTIFACT_WHOLE_BYTES + ARTIFACT_PART_BYTES) / 4)
  const oneLinePath = write('min.js', oneLine)
  for (const backwards of [false, true]) {
    const parts = await walk(oneLinePath, backwards)
    assert.equal(sha(parts.map((p) => p.content).join('')), sha(oneLine))
  }

  // The viewer draws a very long line as several rows that add up to it.
  const long = 'x'.repeat(MAX_ROW_CHARS * 2 + 5)
  const rows = textRows(['', long, 'end'])
  assert.deepEqual(rows.map((r) => r.line), [0, 1, 1, 1, 2])
  assert.equal(rows.filter((r) => r.line === 1).map((r) => long.slice(r.from, r.to)).join(''), long)
} finally {
  fs.rmSync(dir, { recursive: true, force: true })
}
console.log('ok   artifacts of any size open')
