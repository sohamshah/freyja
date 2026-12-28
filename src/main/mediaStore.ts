import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { isStoredMediaRef, mediaUrl, parseMediaUrl } from '../shared/media.js'

/**
 * The app's side of the bridge's content-addressed image store
 * (engine/media_store.py). Transcripts, raw message logs, the event mirror
 * and the app's own session files record an image by its SHA-256 instead of
 * inline base64; the bytes live at
 * `$FREYJA_HOME/media/images/<sha[:2]>/<sha>.<ext>`. Files are never deleted
 * or changed.
 *
 * Images leave the main process as a hash too (externalizeEventMedia). The
 * window used to hold every image of a chat as base64 and send them all with
 * each save. Past ~512 MB the save failed, and at ~1 GB it crashed the
 * window (2026-12-28).
 */

const EXT_FOR_MEDIA_TYPE: Record<string, string> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/gif': 'gif',
  'image/webp': 'webp',
}

function mediaRoot(): string {
  return path.join(process.env.FREYJA_HOME || path.join(os.homedir(), '.freyja'), 'media')
}

export function storedMediaPath(sha256: string, mediaType: string): string {
  const ext = EXT_FOR_MEDIA_TYPE[mediaType] ?? 'bin'
  return path.join(mediaRoot(), 'images', sha256.slice(0, 2), `${sha256}.${ext}`)
}

/** Base64 for a stored image, or '' if its blob is missing. */
export function readStoredImageBase64(sha256: string, mediaType: string): string {
  try {
    return fs.readFileSync(storedMediaPath(sha256, mediaType)).toString('base64')
  } catch {
    return ''
  }
}

/** Store base64 media and return its hash and size, or null when it cannot
 *  be stored exactly (base64 that does not re-encode to itself, a disk
 *  error): the caller then keeps the inline copy, so nothing is lost. */
export function putMedia(dataBase64: string, mediaType: string): { sha256: string; byteSize: number } | null {
  const raw = Buffer.from(dataBase64, 'base64')
  if (raw.length === 0 || raw.toString('base64') !== dataBase64) return null
  const sha256 = crypto.createHash('sha256').update(raw).digest('hex')
  if (!isStoredMediaRef(sha256, mediaType)) return null
  const stored = { sha256, byteSize: raw.length }
  const file = storedMediaPath(sha256, mediaType)
  if (fs.existsSync(file)) return stored
  const tmp = path.join(path.dirname(file), `.tmp-${process.pid}-${crypto.randomUUID()}`)
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true })
    fs.writeFileSync(tmp, raw, { mode: 0o600 })
    fs.renameSync(tmp, file)
    return stored
  } catch (err) {
    console.warn('[media] could not store an image:', err)
    try {
      fs.rmSync(tmp, { force: true })
    } catch {}
    return null
  }
}

type Fields = Record<string, unknown>

/** Move `holder[dataKey]` (base64) into the store and leave its hash in
 *  `holder[shaKey]`. A hash that is already there gets its size. */
function externalizeField(holder: Fields, dataKey: string, shaKey: string): void {
  const mimeType = String(holder.mimeType || 'image/png')
  const data = holder[dataKey]
  if (typeof data === 'string' && data) {
    const stored = putMedia(data, mimeType)
    if (!stored) return
    delete holder[dataKey]
    holder[shaKey] = stored.sha256
    holder.byteSize = stored.byteSize
    return
  }
  const sha256 = holder[shaKey]
  if (typeof holder.byteSize === 'number' || !isStoredMediaRef(sha256, mimeType)) return
  try {
    holder.byteSize = fs.statSync(storedMediaPath(String(sha256), mimeType)).size
  } catch {
    /* the size is only a label */
  }
}

/** Replace the images a bridge event carries with their hashes, in place. */
export function externalizeEventMedia(event: unknown): void {
  const ev = event as Fields | null
  if (!ev || typeof ev !== 'object') return
  if (ev.type === 'screenshot_frame') externalizeField(ev, 'pngBase64', 'pngSha256')
  if (ev.type === 'tool_result' && Array.isArray(ev.images)) {
    for (const image of ev.images) {
      if (image && typeof image === 'object') externalizeField(image as Fields, 'dataBase64', 'dataSha256')
    }
  }
}

/** Replace the media a saved session holds inline with references, in place:
 *  tool-call images (`pngBase64` becomes `sha256`) and the previews of
 *  attachments (a `data:` URL becomes a media address). Returns the new
 *  preview address of each attachment, by `<message id>/<attachment id>`. */
export function externalizeSliceMedia(slice: unknown): Record<string, string> {
  const previews: Record<string, string> = {}
  if (!slice || typeof slice !== 'object') return previews
  const { toolCalls, messages } = slice as { toolCalls?: unknown; messages?: unknown }
  if (toolCalls && typeof toolCalls === 'object') {
    for (const call of Object.values(toolCalls) as Fields[]) {
      const images = Array.isArray(call?.resultImages) ? call.resultImages : []
      for (const image of [call?.frame, ...images]) {
        if (image && typeof image === 'object') externalizeField(image as Fields, 'pngBase64', 'sha256')
      }
    }
  }
  if (Array.isArray(messages)) {
    for (const message of messages) {
      if (!Array.isArray(message?.attachments)) continue
      for (const attachment of message.attachments) {
        const url = storeDataUrl(attachment?.previewUrl)
        if (!url) continue
        attachment.previewUrl = url
        previews[`${message.id}/${attachment.id}`] = url
      }
    }
  }
  return previews
}

function storeDataUrl(url: unknown): string | null {
  if (typeof url !== 'string' || !url.startsWith('data:')) return null
  const comma = url.indexOf(',')
  const head = url.slice('data:'.length, comma)
  if (comma < 0 || !head.endsWith(';base64')) return null
  const mimeType = head.slice(0, -';base64'.length)
  const stored = putMedia(url.slice(comma + 1), mimeType)
  return stored && mediaUrl(stored.sha256, mimeType)
}

/** Base64 of a serialized image block, resolving a stored reference. */
export function imageBlockBase64(block: { data?: unknown; sha256?: unknown; media_type?: unknown }): string {
  if (typeof block.data === 'string' && block.data) return block.data
  if (typeof block.sha256 === 'string' && block.sha256) {
    return readStoredImageBase64(block.sha256, String(block.media_type || 'image/png'))
  }
  return ''
}

/** Put stored images back inline, in place, so an exported file stands on
 *  its own. Blocks whose blob is missing keep their reference. */
export function inlineStoredImages(value: unknown): void {
  if (Array.isArray(value)) {
    for (const item of value) inlineStoredImages(item)
    return
  }
  if (!value || typeof value !== 'object') return
  const obj = value as Record<string, unknown>
  if (obj.type === 'image' && typeof obj.sha256 === 'string' && !obj.data) {
    const data = imageBlockBase64(obj)
    if (data) {
      obj.data = data
      delete obj.sha256
    }
    return
  }
  for (const child of Object.values(obj)) inlineStoredImages(child)
}

/** Where the window can show a transcript's image block from, or null when
 *  its bytes are gone. A stored block is not read. */
export function imageBlockUrl(
  block: { data?: unknown; sha256?: unknown },
  mimeType: string,
): { url: string; byteSize: number } | null {
  if (typeof block.data === 'string' && block.data) {
    const stored = putMedia(block.data, mimeType)
    if (stored) return { url: mediaUrl(stored.sha256, mimeType), byteSize: stored.byteSize }
    return { url: `data:${mimeType};base64,${block.data}`, byteSize: Math.floor(block.data.length * 0.75) }
  }
  if (!isStoredMediaRef(block.sha256, mimeType)) return null
  const sha256 = String(block.sha256)
  try {
    return { url: mediaUrl(sha256, mimeType), byteSize: fs.statSync(storedMediaPath(sha256, mimeType)).size }
  } catch {
    return null
  }
}

/** A saved tool call with its images' bytes back in it, for an export that
 *  has to stand on its own. */
export function toolCallWithMedia<T>(call: T): T {
  const { frame, resultImages } = (call ?? {}) as { frame?: Fields; resultImages?: Fields[] }
  if (!frame && !resultImages?.length) return call
  const withBytes = (image: Fields): Fields => {
    if (!image || image.pngBase64 || typeof image.sha256 !== 'string') return image
    const pngBase64 = readStoredImageBase64(image.sha256, String(image.mimeType || 'image/png'))
    return pngBase64 ? { ...image, pngBase64 } : image
  }
  return {
    ...call,
    ...(frame ? { frame: withBytes(frame) } : {}),
    ...(resultImages ? { resultImages: resultImages.map(withBytes) } : {}),
  }
}

/** Saved messages with their attachments' bytes back in them, for the same
 *  exports. One message is in memory at a time. */
export function* messagesWithMedia(messages: unknown): Generator<unknown> {
  for (const message of Array.isArray(messages) ? messages : []) {
    if (!Array.isArray(message?.attachments)) {
      yield message
      continue
    }
    yield {
      ...message,
      attachments: message.attachments.map((attachment: Fields) => {
        const ref = parseMediaUrl(String(attachment?.previewUrl ?? ''))
        const data = ref && readStoredImageBase64(ref.sha256, ref.mimeType)
        return data ? { ...attachment, previewUrl: `data:${ref.mimeType};base64,${data}` } : attachment
      }),
    }
  }
}
