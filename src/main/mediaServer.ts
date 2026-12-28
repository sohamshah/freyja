import fs from 'node:fs'
import { protocol } from 'electron'
import { WIDGET_SCHEME } from '../shared/csp.js'
import { MEDIA_SCHEME, parseMediaUrl } from '../shared/media.js'
import { storedMediaPath } from './mediaStore.js'

/**
 * The app's own URL schemes, and the one that serves stored media.
 *
 * `freyja-media://media/<sha256>?type=<mime type>` serves one file of the
 * media store (src/main/mediaStore.ts). Only a hash and an image or video
 * type get through, so an address cannot name any other file.
 */

/** Call once, before app ready: Electron keeps only the last list it gets. */
export function registerAppSchemes(): void {
  protocol.registerSchemesAsPrivileged([
    { scheme: WIDGET_SCHEME, privileges: { standard: true, secure: true } },
    // `stream` lets <video> play from it.
    { scheme: MEDIA_SCHEME, privileges: { standard: true, secure: true, stream: true } },
  ])
}

/** Call after app ready. */
export function handleMediaScheme(): void {
  protocol.handle(MEDIA_SCHEME, async (request) => {
    const ref = parseMediaUrl(request.url)
    if (!ref) return new Response('not found', { status: 404 })
    let bytes: Buffer
    try {
      bytes = await fs.promises.readFile(storedMediaPath(ref.sha256, ref.mimeType))
    } catch {
      return new Response('not found', { status: 404 })
    }
    const headers: Record<string, string> = {
      'content-type': ref.mimeType,
      // The address names the content, so it never goes stale.
      'cache-control': 'private, max-age=31536000, immutable',
      // An SVG opened as a page must not run its script.
      'content-security-policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
      'x-content-type-options': 'nosniff',
      'accept-ranges': 'bytes',
    }
    // <video> asks for ranges to seek.
    const range = /^bytes=(\d+)-(\d*)$/.exec(request.headers.get('range') ?? '')
    if (!range) return new Response(new Uint8Array(bytes), { headers })
    const start = Number(range[1])
    const end = Math.min(range[2] ? Number(range[2]) : bytes.length - 1, bytes.length - 1)
    if (start > end) {
      return new Response(null, { status: 416, headers: { 'content-range': `bytes */${bytes.length}` } })
    }
    headers['content-range'] = `bytes ${start}-${end}/${bytes.length}`
    return new Response(new Uint8Array(bytes.subarray(start, end + 1)), { status: 206, headers })
  })
}
