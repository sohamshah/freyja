import path from 'node:path'
import { fileURLToPath } from 'node:url'

/**
 * Pure rules for what the app's pages are and what may leave the app.
 * No Electron imports, so the rules can be tested without Electron.
 */

export type PageRole = 'main' | 'island'

export interface AppPages {
  /** The built page files, by role. */
  files: Record<PageRole, string>
  /** The dev server origin (`http://localhost:5179`), or null when packaged. */
  devOrigin: string | null
}

const DEV_PATHS: Record<PageRole, readonly string[]> = {
  main: ['/', '/index.html'],
  island: ['/island.html'],
}

/** Whether `raw` is the app's own page for this role. Query and hash do not matter. */
export function isAppPageUrl(raw: string, role: PageRole, pages: AppPages): boolean {
  let u: URL
  try {
    u = new URL(raw)
  } catch {
    return false
  }
  if (u.protocol === 'file:') {
    let p: string
    try {
      p = fileURLToPath(u)
    } catch {
      return false
    }
    return path.resolve(p) === path.resolve(pages.files[role])
  }
  if (pages.devOrigin && u.origin === pages.devOrigin) {
    return DEV_PATHS[role].includes(u.pathname)
  }
  return false
}

/** Whether `raw` is any of the app's pages. */
export function isAnyAppPageUrl(raw: string, pages: AppPages): boolean {
  return isAppPageUrl(raw, 'main', pages) || isAppPageUrl(raw, 'island', pages)
}

export type ExternalAction =
  | { action: 'open'; url: string }
  | { action: 'reveal'; path: string }
  | { action: 'deny'; reason: string }

export interface ExternalOptions {
  /** Let mailto: links through. */
  mailto?: boolean
  /** Let the System Settings privacy panes through (the computer-use wizard opens them). */
  systemSettings?: boolean
  /** Turn a file: URL into a Finder reveal. Nothing on disk is opened or run. */
  fileReveal?: boolean
}

// Only the privacy panes, by their fixed names. The scheme can open any
// pane, and some panes change settings on arrival.
const SYSTEM_SETTINGS_PANE =
  /^x-apple\.systempreferences:com\.apple\.preference\.security\?Privacy_[A-Za-z]+$/

/**
 * The one gate for handing a URL to the operating system. Web links open in
 * the browser. Everything else is refused, because the OS runs some schemes
 * on one click: a `file:` link to an app or a `.command` file, an `smb:`
 * mount, a custom app scheme.
 */
export function externalUrlAction(raw: unknown, opts: ExternalOptions = {}): ExternalAction {
  if (typeof raw !== 'string' || !raw.trim()) return { action: 'deny', reason: 'empty url' }
  const text = raw.trim()
  let u: URL
  try {
    u = new URL(text)
  } catch {
    return { action: 'deny', reason: 'not a url' }
  }
  if ((u.protocol === 'https:' || u.protocol === 'http:') && u.hostname) {
    return { action: 'open', url: u.href }
  }
  if (u.protocol === 'mailto:' && opts.mailto) return { action: 'open', url: u.href }
  if (u.protocol === 'x-apple.systempreferences:' && opts.systemSettings && SYSTEM_SETTINGS_PANE.test(text)) {
    return { action: 'open', url: text }
  }
  if (u.protocol === 'file:' && opts.fileReveal) {
    try {
      return { action: 'reveal', path: fileURLToPath(u) }
    } catch {
      return { action: 'deny', reason: 'bad file url' }
    }
  }
  return { action: 'deny', reason: `the ${u.protocol} scheme is not allowed` }
}

// Files the OS runs, installs or mounts when they are "opened".
const RISKY_FILE_EXT = new Set([
  'app', 'command', 'tool', 'sh', 'bash', 'zsh', 'csh', 'ksh', 'fish', 'terminal',
  'pkg', 'mpkg', 'dmg', 'iso', 'img', 'sparseimage', 'sparsebundle',
  'scpt', 'scptd', 'applescript', 'osascript', 'workflow', 'action', 'shortcut',
  // Python Launcher, when installed, runs a .py file on open.
  'jar', 'py', 'pyc', 'pyw',
  'webloc', 'inetloc', 'fileloc', 'url', 'desktop',
  'mobileconfig', 'configprofile', 'kext', 'prefpane', 'saver', 'plugin',
  'bundle', 'framework', 'appex', 'xpc', 'osax', 'qlgenerator', 'mdimporter',
  'service', 'wdgt',
])

/**
 * Whether opening this path in its default app could run code. Such paths
 * are revealed in Finder instead. A file with an execute bit counts, as
 * does any bundle directory (an `.app` is a directory).
 */
export function isRiskyToOpen(p: string, st: { isDirectory(): boolean; mode: number }): boolean {
  const ext = path.extname(p).slice(1).toLowerCase()
  if (st.isDirectory()) return ext !== '' && RISKY_FILE_EXT.has(ext)
  if ((st.mode & 0o111) !== 0) return true
  return RISKY_FILE_EXT.has(ext)
}

export type PermissionTier = 'none' | 'low' | 'medium' | 'high' | 'yolo'
const TIER_ORDER: readonly PermissionTier[] = ['none', 'low', 'medium', 'high', 'yolo']

/** Position of a tier, from 0 (asks for everything) to 4 (asks for nothing). -1 if unknown. */
export function tierRank(tier: unknown): number {
  return TIER_ORDER.indexOf(tier as PermissionTier)
}

/** Settings the app's own screens change. Anything else is edited in
 *  ~/.freyja/settings.json, never through IPC. */
export function settingsPatchProblem(patch: unknown): string | null {
  if (!patch || typeof patch !== 'object' || Array.isArray(patch)) return 'bad settings patch'
  const allowed: Record<string, readonly string[]> = {
    permissions: ['autoApprove'],
    computer: ['enabled', 'wizardState'],
    appearance: ['theme'],
    island: ['enabled', 'notchWidth'],
  }
  for (const [section, value] of Object.entries(patch as Record<string, unknown>)) {
    const keys = allowed[section]
    if (!keys) return `settings.${section} cannot be changed here`
    if (!value || typeof value !== 'object' || Array.isArray(value)) return `bad settings.${section}`
    for (const key of Object.keys(value)) {
      if (!keys.includes(key)) return `settings.${section}.${key} cannot be changed here; edit ~/.freyja/settings.json`
    }
  }
  return null
}
