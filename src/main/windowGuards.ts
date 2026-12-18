import { app, session, shell, type WebContents } from 'electron'
import { isTrustedContents } from './ipcGuard.js'
import { externalUrlAction, isAnyAppPageUrl, type AppPages } from './linkPolicy.js'

/**
 * Limits for every page the app shows (the main window, the island, and
 * every frame inside them).
 *
 * - A window never opens. A web link from a page goes to the browser; a
 *   `file:` link is revealed in Finder; anything else is dropped.
 * - A window never navigates away from the app's own page. Dropping a link
 *   or an HTML file onto it used to load that page with the full preload API.
 * - A frame inside a page (a widget, an artifact preview) cannot navigate to
 *   the web, so it cannot carry what is typed into it to another site.
 * - Only the main window's own page gets the microphone (voice), clipboard
 *   writes and fullscreen video. Everything else is refused.
 */
export function installWindowGuards(pages: AppPages): void {
  app.on('web-contents-created', (_event, contents) => guardContents(contents, pages))
}

function openOutside(url: string): void {
  const decision = externalUrlAction(url, { fileReveal: true })
  if (decision.action === 'open') {
    shell.openExternal(decision.url).catch(() => {})
  } else if (decision.action === 'reveal') {
    shell.showItemInFolder(decision.path)
  } else {
    console.warn(`[guard] link not opened: ${decision.reason}`)
  }
}

/** A frame may load the app's own origins and the local preview server, never the web. */
function subframeMayLoad(url: string): boolean {
  let u: URL
  try {
    u = new URL(url)
  } catch {
    return false
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return true
  return u.hostname === '127.0.0.1' || u.hostname === 'localhost'
}

function guardContents(contents: WebContents, pages: AppPages): void {
  contents.setWindowOpenHandler(({ url }) => {
    openOutside(url)
    return { action: 'deny' }
  })
  contents.on('will-navigate', (event) => {
    if (isAnyAppPageUrl(event.url, pages)) return
    event.preventDefault()
    console.warn(`[guard] blocked navigation away from the app: ${event.url.slice(0, 120)}`)
  })
  contents.on('will-frame-navigate', (event) => {
    if (event.isMainFrame || subframeMayLoad(event.url)) return
    event.preventDefault()
    console.warn(`[guard] blocked a frame leaving for the web: ${event.url.slice(0, 120)}`)
  })
  contents.on('will-attach-webview', (event) => event.preventDefault())
}

const GRANTED = new Set(['clipboard-sanitized-write', 'fullscreen'])

/** Call after app ready. */
export function installPermissionHandlers(): void {
  const ses = session.defaultSession
  ses.setPermissionRequestHandler((contents, permission, callback, details) => {
    const url = details.requestingUrl || contents.getURL()
    if (!details.isMainFrame || !isTrustedContents(contents, url)) return callback(false)
    if (permission === 'media') {
      // The mic for voice. Camera requests are refused.
      const types = 'mediaTypes' in details ? details.mediaTypes ?? [] : []
      return callback(types.length > 0 && types.every((t) => t === 'audio'))
    }
    callback(GRANTED.has(permission))
  })
  ses.setPermissionCheckHandler((contents, permission, _origin, details) => {
    if (!contents) return false
    const url = details.requestingUrl || contents.getURL()
    if (!isTrustedContents(contents, url)) return false
    if (permission === 'media') return details.mediaType !== 'video'
    return GRANTED.has(permission)
  })
}
