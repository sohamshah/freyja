import {
  ipcMain,
  type IpcMainEvent,
  type IpcMainInvokeEvent,
  type WebContents,
} from 'electron'
import { isAppPageUrl, type AppPages, type PageRole } from './linkPolicy.js'

/**
 * Every IPC handler goes through here. A call is accepted only when it
 * comes from the top frame of one of the app's own windows, showing the
 * app's own page. Anything else is refused: an iframe (a widget, an
 * artifact preview, the PDF viewer), a window the app did not register, or
 * one of our windows after it was navigated somewhere else.
 *
 * The preload API can run commands, write files and change settings, so
 * the check sits in the main process, where a page cannot change it.
 */

const roles = new WeakMap<WebContents, PageRole>()
let pages: AppPages | null = null
const refusedOnce = new Set<string>()

/** Where the app's pages load from. Call once, before any window loads. */
export function configureAppPages(next: AppPages): void {
  pages = next
}

/** Mark a window's contents as one of ours, with the page it must show. */
export function trustWebContents(contents: WebContents, role: PageRole): void {
  roles.set(contents, role)
}

/** The role of the page that sent this IPC call, or null if it is not ours. */
export function senderRole(event: IpcMainEvent | IpcMainInvokeEvent): PageRole | null {
  const role = roles.get(event.sender)
  if (!role || !pages) return null
  let frame
  try {
    frame = event.senderFrame
  } catch {
    return null
  }
  // The frame is gone (navigated or closed) by the time the call landed.
  if (!frame) return null
  if (frame.parent !== null) return null
  const top = event.sender.mainFrame
  if (frame.processId !== top.processId || frame.routingId !== top.routingId) return null
  return isAppPageUrl(frame.url, role, pages) ? role : null
}

/** Whether contents is one of the app's windows, showing its own page. */
export function isTrustedContents(contents: WebContents, url: string): boolean {
  const role = roles.get(contents)
  return !!role && !!pages && isAppPageUrl(url, role, pages)
}

function refuse(channel: string, event: IpcMainEvent | IpcMainInvokeEvent): void {
  if (refusedOnce.has(channel)) return
  refusedOnce.add(channel)
  let url = ''
  try {
    url = event.senderFrame?.url ?? ''
  } catch {
    /* frame gone */
  }
  console.warn(`[ipc] refused ${channel} from an untrusted frame (${url.slice(0, 120)})`)
}

export interface GuardOptions {
  /** Which of the app's pages may call this. Default: the main window only. */
  from?: readonly PageRole[]
}

const MAIN_ONLY: readonly PageRole[] = ['main']

/** ipcMain.handle, for trusted callers only. Other callers get a rejected promise. */
export function handle<A extends unknown[], R>(
  channel: string,
  listener: (event: IpcMainInvokeEvent, ...args: A) => R | Promise<R>,
  opts: GuardOptions = {},
): void {
  const allowed = opts.from ?? MAIN_ONLY
  ipcMain.handle(channel, (event, ...args) => {
    const role = senderRole(event)
    if (!role || !allowed.includes(role)) {
      refuse(channel, event)
      throw new Error(`${channel}: refused, the caller is not the app's own page`)
    }
    return listener(event, ...(args as A))
  })
}

/** ipcMain.on, for trusted callers only. Other callers are ignored. */
export function on<A extends unknown[]>(
  channel: string,
  listener: (event: IpcMainEvent, ...args: A) => void,
  opts: GuardOptions = {},
): void {
  const allowed = opts.from ?? MAIN_ONLY
  ipcMain.on(channel, (event, ...args) => {
    const role = senderRole(event)
    if (!role || !allowed.includes(role)) {
      refuse(channel, event)
      return
    }
    listener(event, ...(args as A))
  })
}
