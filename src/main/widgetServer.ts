import crypto from 'node:crypto'
import { protocol } from 'electron'
import { WIDGET_SCHEME, widgetContentSecurityPolicy } from '../shared/csp.js'

/**
 * Widget documents, served on their own scheme.
 *
 * A widget used to be an iframe `srcdoc`. A srcdoc document takes on the
 * content security policy of the page that embeds it, so the app page could
 * not have a strict policy without breaking every widget's inline script.
 * Served from here, a widget gets its own policy (src/shared/csp.ts) and
 * still runs in a sandboxed frame with an opaque origin.
 *
 * Documents are kept by content hash, newest last, within a count and size
 * cap. A widget that scrolls back into view asks again and is re-served.
 */

const MAX_DOCS = 300
const MAX_TOTAL_BYTES = 64 * 1024 * 1024
const MAX_DOC_BYTES = 8 * 1024 * 1024

const docs = new Map<string, string>()
let totalBytes = 0

/** Call before app ready. */
export function registerWidgetScheme(): void {
  protocol.registerSchemesAsPrivileged([
    { scheme: WIDGET_SCHEME, privileges: { standard: true, secure: true } },
  ])
}

/** Call after app ready. */
export function handleWidgetScheme(): void {
  protocol.handle(WIDGET_SCHEME, (request) => {
    let token = ''
    try {
      const u = new URL(request.url)
      if (u.hostname === 'w') token = u.pathname.replace(/^\//, '')
    } catch {
      /* bad url */
    }
    const html = docs.get(token)
    if (html === undefined) return new Response('not found', { status: 404 })
    docs.delete(token)
    docs.set(token, html)
    return new Response(html, {
      headers: {
        'content-type': 'text/html; charset=utf-8',
        'content-security-policy': widgetContentSecurityPolicy(),
        'cache-control': 'no-store',
        'x-content-type-options': 'nosniff',
      },
    })
  })
}

/** Store a widget document and return the URL that serves it, or null if it is too big. */
export function serveWidget(html: unknown): string | null {
  if (typeof html !== 'string') return null
  const size = Buffer.byteLength(html, 'utf8')
  if (size > MAX_DOC_BYTES) return null
  const token = crypto.createHash('sha256').update(html, 'utf8').digest('hex').slice(0, 32)
  if (docs.has(token)) {
    docs.delete(token)
  } else {
    totalBytes += size
  }
  docs.set(token, html)
  while (docs.size > MAX_DOCS || totalBytes > MAX_TOTAL_BYTES) {
    const oldest = docs.keys().next().value
    if (oldest === undefined || oldest === token) break
    totalBytes -= Buffer.byteLength(docs.get(oldest) ?? '', 'utf8')
    docs.delete(oldest)
  }
  return `${WIDGET_SCHEME}://w/${token}`
}
