/**
 * Content security policies for the app's pages and for widgets.
 *
 * The app page holds the whole preload API, so its policy is strict: no
 * inline script, no remote script, and network access only to what the
 * renderer itself calls. The page runs from file://, where 'self' matches
 * the bundled files; connect-src leaves 'self' out so script cannot fetch
 * other file:// paths.
 *
 * Widgets are agent-written HTML. They run in a sandboxed frame with an
 * opaque origin and need inline script, so their policy instead limits
 * where data can go: the four public package CDNs the widget spec allows,
 * and no remote images, which were the easy way to carry data out.
 */

import { MEDIA_SCHEME } from './media.js'

/** The local artifact preview server listens on 127.0.0.1 on a random port. */
const PREVIEW = 'http://127.0.0.1:*'

/** Scheme the main process serves widget documents on (src/main/widgetServer.ts). */
export const WIDGET_SCHEME = 'freyja-widget'

export interface AppCspOptions {
  /** The vite dev server origin, in dev only. */
  devOrigin?: string | null
}

export function appContentSecurityPolicy(opts: AppCspOptions = {}): string {
  const dev = opts.devOrigin ?? null
  const devWs = dev ? dev.replace(/^http/, 'ws') : null
  const directives: Record<string, string[]> = {
    'default-src': ["'none'"],
    // Vite's dev server injects an inline React refresh preamble; the built
    // app has no inline script.
    'script-src': dev ? ["'self'", "'unsafe-inline'"] : ["'self'"],
    // React and KaTeX write style attributes; Fraunces comes from Google Fonts.
    'style-src': ["'self'", "'unsafe-inline'", 'https://fonts.googleapis.com'],
    'font-src': ["'self'", 'data:', 'https://fonts.gstatic.com'],
    'img-src': ["'self'", 'data:', 'blob:', `${MEDIA_SCHEME}:`, PREVIEW],
    'media-src': ["'self'", 'data:', 'blob:', `${MEDIA_SCHEME}:`, PREVIEW],
    // Voice posts its WebRTC offer to OpenAI. Nothing else in the renderer
    // fetches: the bridge and the main process do the network work.
    'connect-src': ['https://api.openai.com', ...(dev && devWs ? [dev, devWs] : [])],
    'frame-src': [`${WIDGET_SCHEME}:`, PREVIEW],
    'worker-src': ["'none'"],
    'object-src': ["'none'"],
    'base-uri': ["'none'"],
    'form-action': ["'none'"],
    'manifest-src': ["'none'"],
  }
  return Object.entries(directives)
    .map(([k, v]) => `${k} ${v.join(' ')}`)
    .join('; ')
}

/** Package CDNs the widget spec (bridge/tools/widget_tool.py) lists. */
export const WIDGET_CDNS = [
  'https://cdn.jsdelivr.net',
  'https://cdnjs.cloudflare.com',
  'https://unpkg.com',
  'https://esm.sh',
]

export function widgetContentSecurityPolicy(): string {
  const cdn = WIDGET_CDNS.join(' ')
  const directives: Record<string, string> = {
    'default-src': "'none'",
    'script-src': `'unsafe-inline' 'unsafe-eval' ${cdn}`,
    'style-src': `'unsafe-inline' ${cdn}`,
    'font-src': `data: ${cdn}`,
    // No remote images: an <img> URL can carry anything typed into the widget.
    'img-src': 'data: blob:',
    'media-src': 'data: blob:',
    // Data files from the same package CDNs (a D3 map's topojson); no other host.
    'connect-src': cdn,
    'worker-src': 'blob:',
    'frame-src': "'none'",
    'object-src': "'none'",
    'base-uri': "'none'",
    'form-action': "'none'",
  }
  return Object.entries(directives)
    .map(([k, v]) => `${k} ${v}`)
    .join('; ')
}
