import crypto from 'node:crypto'
import fs from 'node:fs'

import { ARTIFACT_PART_BYTES, ARTIFACT_WHOLE_BYTES, type ArtifactReadResult } from '../shared/events.js'
import { isBinaryType, mimeTypeForPath } from '../shared/mime.js'

/**
 * Reads one artifact for the app's viewers. No file is too large to open:
 *
 *  - Bytes never go through here. The viewer loads an image, a video or a PDF
 *    from the local preview origin (artifactServer.ts), so its size does not
 *    matter, and nothing carries it through the window's memory as base64.
 *  - Text comes whole up to ARTIFACT_WHOLE_BYTES. A larger file comes in parts
 *    that start and end at a line, and the viewer asks for the part it shows.
 *    A log of several gigabytes does not fit in one JavaScript string.
 */

/** Which part of a large text file to read. */
export interface ArtifactPartRequest {
  /** The part that starts at this byte. */
  from?: number
  /** The part that ends at this byte. */
  before?: number
}

const NEWLINE = 0x0a
const COUNT_CHUNK = 4 * 1024 * 1024

/** A file with an unknown extension reads as text, unless its bytes say no. */
async function looksBinary(file: fs.promises.FileHandle): Promise<boolean> {
  const head = Buffer.alloc(8192)
  const { bytesRead } = await file.read(head, 0, head.length, 0)
  return head.subarray(0, bytesRead).includes(0)
}

async function readBytes(file: fs.promises.FileHandle, start: number, end: number): Promise<Buffer> {
  const buf = Buffer.alloc(Math.max(0, end - start))
  let got = 0
  while (got < buf.length) {
    const { bytesRead } = await file.read(buf, got, buf.length - got, start + got)
    if (bytesRead === 0) break
    got += bytesRead
  }
  return buf.subarray(0, got)
}

/** True for a byte that continues a UTF-8 character. */
const continues = (byte: number | undefined) => byte !== undefined && (byte & 0xc0) === 0x80

/** The number of newlines before `offset`. Read in chunks with a pause after
 *  each, so a count through gigabytes does not hold the app's main process. */
const lineCounts = new Map<string, Array<{ offset: number; lines: number }>>()
async function linesBefore(file: fs.promises.FileHandle, key: string, offset: number): Promise<number> {
  const known = lineCounts.get(key) ?? [{ offset: 0, lines: 0 }]
  if (!lineCounts.has(key)) {
    // One file is on screen at a time; a few entries cover going back and forth.
    if (lineCounts.size >= 8) lineCounts.delete(lineCounts.keys().next().value!)
    lineCounts.set(key, known)
  }
  let at = known[0]
  for (const k of known) if (k.offset <= offset && k.offset > at.offset) at = k
  let { offset: pos, lines } = at
  const chunk = Buffer.alloc(COUNT_CHUNK)
  while (pos < offset) {
    const { bytesRead } = await file.read(chunk, 0, Math.min(chunk.length, offset - pos), pos)
    if (bytesRead === 0) break
    const read = chunk.subarray(0, bytesRead)
    for (let i = read.indexOf(NEWLINE); i !== -1; i = read.indexOf(NEWLINE, i + 1)) lines++
    pos += bytesRead
  }
  known.push({ offset, lines })
  return lines
}

/** One part of a text file: about ARTIFACT_PART_BYTES, cut at line ends. */
async function readPart(
  file: fs.promises.FileHandle,
  size: number,
  request: ArtifactPartRequest,
): Promise<{ buf: Buffer; start: number; end: number }> {
  let start: number
  let end: number
  if (request.before !== undefined) {
    end = Math.min(size, Math.max(0, request.before))
    start = Math.max(0, end - ARTIFACT_PART_BYTES)
  } else {
    start = Math.min(size, Math.max(0, request.from ?? 0))
    end = Math.min(size, start + ARTIFACT_PART_BYTES)
  }
  let buf = await readBytes(file, start, end)
  // A part read backwards starts in the middle of a line: begin at the next.
  // A line longer than a part is cut between two characters instead.
  if (request.before !== undefined && start > 0) {
    const newline = buf.indexOf(NEWLINE)
    let skip = newline >= 0 && newline < buf.length - 1 ? newline + 1 : 0
    while (skip < 4 && continues(buf[skip])) skip++
    buf = buf.subarray(skip)
    start += skip
  }
  if (request.before === undefined && end < size) {
    const newline = buf.lastIndexOf(NEWLINE)
    let keep = newline >= 0 ? newline + 1 : buf.length
    if (newline < 0) {
      while (keep > buf.length - 4 && continues(buf[keep - 1])) keep--
      // `keep` now follows the lead byte of the last character; leave that
      // character for the next part unless it is a plain one.
      if (keep > 0 && buf[keep - 1] >= 0x80) keep--
    }
    buf = buf.subarray(0, keep)
  }
  return { buf, start, end: start + buf.length }
}

export async function readArtifactFile(
  filePath: string,
  request?: ArtifactPartRequest | null,
): Promise<ArtifactReadResult> {
  const file = await fs.promises.open(filePath, 'r')
  try {
    const stat = await file.stat()
    if (!stat.isFile()) return artifactReadError('Not a regular file')
    // Unknown extensions fall back to text: a `.foo` file full of prose
    // should read as prose, not as bytes.
    let mimeType = mimeTypeForPath(filePath, '')
    if (!mimeType) mimeType = (await looksBinary(file)) ? 'application/octet-stream' : 'text/plain'
    const base = { ok: true, mimeType, size: stat.size, modifiedAt: stat.mtimeMs }

    if (isBinaryType(mimeType) && mimeType !== 'image/svg+xml') {
      return { ...base, content: null, binary: true }
    }
    if (stat.size <= ARTIFACT_WHOLE_BYTES) {
      const content = (await readBytes(file, 0, stat.size)).toString('utf8')
      return {
        ...base,
        content,
        binary: false,
        // The editor sends this back on save so a write that would clobber an
        // agent's concurrent change is refused instead of silently winning.
        sha256: crypto.createHash('sha256').update(content, 'utf8').digest('hex'),
      }
    }
    const { buf, start, end } = await readPart(file, stat.size, request ?? {})
    const line = await linesBefore(file, `${filePath}\0${stat.size}\0${stat.mtimeMs}`, start)
    return { ...base, content: buf.toString('utf8'), binary: false, part: { start, end, firstLine: line + 1 } }
  } finally {
    await file.close()
  }
}

export function artifactReadError(error: string): ArtifactReadResult {
  return { ok: false, content: null, binary: false, mimeType: '', size: 0, error }
}
