import {
  app,
  BrowserWindow,
  dialog,
  globalShortcut,
  nativeImage,
  shell,
  nativeTheme,
  systemPreferences,
} from 'electron'
import { desktopLog } from './desktopLog.js'
import { classifyPaletteQuery } from './jevRouter.js'
import { listPalettePrs, readPaletteClipboard } from './paletteSources.js'
import {
  configureGatewayBridge,
  syncProviderKeysToDaemonEnv,
  handleGatewayInstall,
  handleGatewayStart,
  handleGatewayStatus,
  handleGatewayStop,
  handleGatewayUninstall,
  handleLlmKeysProbe,
  handleSlackCopyManifest,
  handleSlackGetConfig,
  handleSlackManifest,
  handleSlackSaveTokens,
  handleSlackSetAllowlist,
  handleSlackVerifyTokens,
} from './gatewayBridge.js'
import { spawn as spawnProcess } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { HarnessBridge } from './bridge.js'
import { startCaptureProxy, type CaptureProxy } from './captureProxy.js'
import { startArtifactServer, type ArtifactServer } from './artifactServer.js'
import { startInputProxy, type InputProxy } from './inputProxy.js'
import { IPC, type AppInfo, type BridgeCommand } from '../shared/events.js'
import { configureAppPages, handle, trustWebContents } from './ipcGuard.js'
import { installPermissionHandlers, installWindowGuards } from './windowGuards.js'
import { handleWidgetScheme, serveWidget } from './widgetServer.js'
import { handleMediaScheme, registerAppSchemes } from './mediaServer.js'
import { externalizeEventMedia, storedMediaPath } from './mediaStore.js'
import { parseMediaUrl } from '../shared/media.js'
import { createCrashReloader } from './crashReload.js'
import { externalUrlAction, isRiskyToOpen, settingsPatchProblem, tierRank } from './linkPolicy.js'
import { isBinaryType, isStreamableType, mimeTypeForPath } from '../shared/mime.js'
import {
  deleteSession as persistDeleteSession,
  hideSession as persistHideSession,
  exportSessionToFile as persistExportSession,
  writeSessionDownload as persistWriteSessionDownload,
  listSessions as persistListSessions,
  loadSession as persistLoadSession,
  missedSessionEvents,
  readActionLedger as persistReadActionLedger,
  readTurnLedger as persistReadTurnLedger,
  readWorkingMemory as persistReadWorkingMemory,
  readRecall as persistReadRecall,
  readBriefing as persistReadBriefing,
  saveSessionIndex as persistSaveSessionIndex,
  patchSessionIndex as persistPatchSessionIndex,
  saveSession as persistSaveSession,
  sessionsDirectory as persistSessionsDirectory,
  flushPersistenceWrites,
  hasPendingPersistenceWrites,
  type PersistedSession,
  type PersistedSessionMeta,
} from './persistence.js'
import {
  loadSettings,
  normalizeAppearanceTheme,
  saveSettings,
  type DesktopSettings,
} from './settings.js'
import { IslandWindow, hotkeyGlyphs } from './island.js'
import type { IslandAction, IslandControl, IslandDigest, IslandPaletteIndex } from '../shared/island.js'
import { GatewayLogTailer } from './gatewayLogTail.js'
import { SchedulerDaemonLogTailer } from './schedulerDaemonLogTail.js'
import { dropControlAuth, initControlAuth, sendControlCommand } from './controlChannel.js'
import { readCompactionTelemetry, readCompactionTelemetrySince } from './telemetryReader.js'
import { createSessionSearcher, type SessionSearcher } from './sessionSearch.js'
import {
  ingest as artifactIndexIngest,
  query as artifactIndexQuery,
  revisions as artifactIndexRevisions,
  recordUserEdit as artifactIndexRecordUserEdit,
  resolveArtifactPath,
  stats as artifactIndexStats,
} from './artifactIndex.js'
import {
  createNote as createArtifactNote,
  listNotes as listArtifactNotes,
  markDelivered as markArtifactNoteDelivered,
  openNoteCounts as artifactOpenNoteCounts,
  resolveNote as resolveArtifactNote,
} from './artifactNotes.js'

// Persistent crash sink for the Electron main process. Mirrors the
// bridge-side log so a hard crash of either the Python subprocess OR
// the Electron main process leaves a paper trail at
// ~/.freyja/main-events.jsonl. Without these handlers, an uncaught
// exception in main would tear down the app silently with no signal
// for post-mortem.
const MAIN_CRASH_LOG = path.join(os.homedir(), '.freyja', 'main-events.jsonl')
function logMainCrash(entry: Record<string, unknown>): void {
  try {
    fs.mkdirSync(path.dirname(MAIN_CRASH_LOG), { recursive: true })
    fs.appendFileSync(
      MAIN_CRASH_LOG,
      JSON.stringify({ _t: Date.now() / 1000, source: 'main', ...entry }) + '\n',
    )
  } catch {
    // never block app teardown on logging
  }
}
process.on('uncaughtException', (err) => {
  logMainCrash({
    event: { type: 'error', level: 'fatal', kind: 'uncaughtException' },
    message: err?.message ?? String(err),
    stack: err?.stack,
  })
  console.error('[main] uncaughtException:', err)
})
process.on('unhandledRejection', (reason) => {
  const err = reason as Error | undefined
  logMainCrash({
    event: { type: 'error', level: 'fatal', kind: 'unhandledRejection' },
    message: err?.message ?? String(reason),
    stack: err?.stack,
  })
  console.error('[main] unhandledRejection:', reason)
})
app.on('render-process-gone', (_event, _webContents, details) => {
  logMainCrash({
    event: { type: 'log', level: 'error', kind: 'render-process-gone' },
    reason: details.reason,
    exitCode: details.exitCode,
  })
  console.error('[main] render-process-gone:', details)
})
app.on('child-process-gone', (_event, details) => {
  logMainCrash({
    event: { type: 'log', level: 'warn', kind: 'child-process-gone' },
    type_: details.type,
    reason: details.reason,
    exitCode: details.exitCode,
    name: details.name,
  })
  console.error('[main] child-process-gone:', details)
})

desktopLog(`launch ${app.getVersion()}${app.isPackaged ? '' : ' (unpackaged)'} from ${process.execPath}`)

// macOS window restoration ("Resume") is off for Freyja. Electron's quit
// path never tells AppKit that the app ended cleanly, so each launch after
// a ⌘Q looked like a launch after a crash, and AppKit restored the old
// windows over the new ones. On 2026-11-30 the one launch that restored
// state never showed its window. Freyja keeps no state in AppKit
// restoration, so nothing is lost. AppKit reads this setting at launch, so
// this call covers the next launch. scripts/rebuild.sh also writes it and
// clears the saved state before it opens the app.
if (process.platform === 'darwin' && app.isPackaged) {
  try {
    systemPreferences.setUserDefault('ApplePersistenceIgnoreState', 'boolean', true)
  } catch (err) {
    console.warn('[main] could not turn off window restoration:', err)
  }
}

// In dev we load vite at http://localhost:5179
// In prod we load the built renderer from dist-renderer/index.html
const isDev = !app.isPackaged && process.env.NODE_ENV !== 'production'
const DEV_URL = process.env.VITE_DEV_SERVER_URL || 'http://localhost:5179'

// When built to dist-main/main.cjs, __dirname is <freyja>/dist-main.
// ROOT here is the app root (package.json sits there).
const ROOT = path.resolve(__dirname, '..')

// The only pages that may call the preload API (src/main/ipcGuard.ts), and
// the only pages a window may show (src/main/windowGuards.ts).
const APP_PAGES = {
  files: {
    main: path.join(ROOT, 'dist-renderer', 'index.html'),
    island: path.join(ROOT, 'dist-renderer', 'island.html'),
  },
  devOrigin: isDev ? new URL(DEV_URL).origin : null,
}
configureAppPages(APP_PAGES)
installWindowGuards(APP_PAGES)
registerAppSchemes()

// Freyja is self-contained: engine/ and bridge/ live inside the app root.
// When packaged, the asar archive is at Resources/app.asar/, and Python
// can't exec scripts from inside it. The bridge is also copied to
// Resources/bridge/ via extraResources, so when packaged we use
// process.resourcesPath as the base. In dev ROOT works directly.
const HARNESS_ROOT = app.isPackaged
  ? (process.resourcesPath ?? ROOT)
  : ROOT

// Operator-visible knowledge state lives under FREYJA_HOME. The
// skill-learning IPC handlers (skill:rollup, skill:save, skill:open,
// etc.) read/write under FREYJA_HOME/skills. Mirrors what the Python
// bridge uses via `paths.skills_root()`.
const FREYJA_HOME =
  process.env.FREYJA_HOME ?? path.join(os.homedir(), '.freyja')
const SKILLS_ROOT = path.join(FREYJA_HOME, 'skills')

/** Sanitize an operator-supplied skill name so it cannot escape SKILLS_ROOT.
 *  Mirrors the Python guard in confirmation.promote (C6 fix). Returns null
 *  when the name doesn't match the kebab-case rule. */
function sanitizeSkillName(name: unknown): string | null {
  if (typeof name !== 'string') return null
  const norm = name.trim().toLowerCase()
  if (!/^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])?$/.test(norm)) return null
  return norm
}

/** Locate the same Python interpreter the HarnessBridge picks so the
 *  skill IPC helper doesn't drift from the live bridge's import paths. */
function resolvePythonForHelper(): { bin: string; args: string[]; env: NodeJS.ProcessEnv } {
  const candidates = [
    process.env.FREYJA_PYTHON || '',
    path.join(HARNESS_ROOT, 'python-bundle', 'bin', 'python3'),
    path.join(ROOT, 'python-bundle', 'bin', 'python3'),
    path.join(HARNESS_ROOT, '.venv', 'bin', 'python'),
    path.join(ROOT, '.venv', 'bin', 'python'),
  ].filter(Boolean)
  const pythonPath = [HARNESS_ROOT, ROOT, process.env.PYTHONPATH || '']
    .filter(Boolean)
    .join(path.delimiter)
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    PYTHONUNBUFFERED: '1',
    PYTHONPATH: pythonPath,
  }
  for (const c of candidates) {
    if (c && fs.existsSync(c)) return { bin: c, args: [], env }
  }
  // Fall back to `uv run --project <root> python` if uv exists on PATH.
  return { bin: 'uv', args: ['run', '--project', HARNESS_ROOT, 'python'], env }
}

async function runSkillHelper(
  args: string[],
): Promise<{ ok: boolean; error?: string; payload?: any }> {
  const { bin, args: prefix, env } = resolvePythonForHelper()
  const { spawn } = await import('node:child_process')
  return new Promise((resolve) => {
    let stdout = ''
    let stderr = ''
    let child: ReturnType<typeof spawn>
    try {
      child = spawn(
        bin,
        [...prefix, '-m', 'bridge.knowledge.learning._ipc_helper', ...args],
        { env, cwd: HARNESS_ROOT },
      )
    } catch (err: any) {
      resolve({ ok: false, error: `spawn failed: ${err?.message ?? err}` })
      return
    }
    child.stdout?.on('data', (chunk) => {
      stdout += chunk.toString()
    })
    child.stderr?.on('data', (chunk) => {
      stderr += chunk.toString()
    })
    child.on('error', (err) => {
      resolve({ ok: false, error: `${err.message} (stderr=${stderr.slice(0, 200)})` })
    })
    child.on('close', () => {
      // The helper writes a single JSON object on the LAST non-empty line.
      const lines = stdout.split(/\r?\n/).filter((l) => l.trim().length > 0)
      const last = lines[lines.length - 1] ?? ''
      try {
        const payload = JSON.parse(last)
        resolve({ ok: true, payload })
      } catch (err: any) {
        resolve({
          ok: false,
          error: `parse failed: ${err?.message ?? err} (stdout=${stdout.slice(0, 200)} stderr=${stderr.slice(0, 200)})`,
        })
      }
    })
  })
}

function resolveUserWorkspace(): string {
  const candidates = [
    process.env.FREYJA_WORKSPACE,
    process.env.INIT_CWD,
    process.cwd(),
    os.homedir(),
  ].filter((value): value is string => !!value && value.trim().length > 0)

  for (const candidate of candidates) {
    const expanded = candidate.startsWith('~')
      ? path.join(os.homedir(), candidate.slice(1))
      : candidate
    const resolved = path.resolve(expanded)
    if (resolved === path.parse(resolved).root) continue
    if (resolved.includes('.app/Contents/Resources')) continue
    if (resolved.endsWith('.asar')) continue
    try {
      if (!fs.existsSync(resolved) || !fs.statSync(resolved).isDirectory()) continue
    } catch {
      continue
    }
    return resolved
  }

  return os.homedir()
}

const USER_WORKSPACE = resolveUserWorkspace()

let mainWindow: BrowserWindow | null = null
let bridge: HarnessBridge | null = null
let captureProxy: CaptureProxy | null = null
let artifactServer: ArtifactServer | null = null
let inputProxy: InputProxy | null = null
let gatewayLogTailer: GatewayLogTailer | null = null
let schedulerDaemonLogTailer: SchedulerDaemonLogTailer | null = null
let island: IslandWindow | null = null
let sessionSearcher: SessionSearcher | null = null
// Buffer bridge events that fire before the renderer is ready.
// The `ready` event (with the full model list) typically arrives in
// ~1-2 seconds, but the Electron window + React app takes 2-3s to
// mount its event listener. Without buffering, the renderer never
// sees the model capabilities and falls back to 3 hardcoded Claudes.
let rendererReady = false
const earlyEvents: any[] = []
// The bridge's last `ready`: a page that reloads needs its model list again,
// and the bridge says it only once.
let lastReadyEvent: any = null
const WINDOW_VIBRANCY =
  (process.env.FREYJA_VIBRANCY as Electron.BrowserWindowConstructorOptions['vibrancy'] | undefined) ??
  'fullscreen-ui'

/** Point Electron's native theme at the user's appearance setting. The
 *  vibrancy material behind the DOM and `prefers-color-scheme` in the
 *  renderer both follow `themeSource`, so this one assignment is what
 *  flips the window between the dark and light shells. */
function applyAppearance(settings: Pick<DesktopSettings, 'appearance'>): void {
  nativeTheme.themeSource = normalizeAppearanceTheme(settings.appearance?.theme)
}

function createWindow() {
  try {
    applyAppearance(loadSettings())
  } catch {
    nativeTheme.themeSource = 'system'
  }

  mainWindow = new BrowserWindow({
    width: 1320,
    height: 860,
    minWidth: 960,
    minHeight: 600,
    show: false,
    titleBarStyle: 'hiddenInset',
    trafficLightPosition: { x: 16, y: 16 },
    // Transparent window + macOS vibrancy. Vibrancy is REQUIRED — without
    // it, CSS `backdrop-filter: blur()` has nothing to blur (on macOS the
    // desktop behind the window is NOT a CSS backdrop), so glass panels
    // read as either fully opaque or fully transparent with nothing in
    // between. Vibrancy paints a translucent macOS system material behind
    // the DOM that backdrop-filter can sample from. `fullscreen-ui` is
    // noticeably clearer than the old `under-window` material in dark mode.
    backgroundColor: '#00000000',
    transparent: true,
    vibrancy: WINDOW_VIBRANCY,
    visualEffectState: 'active',
    roundedCorners: true,
    hasShadow: true,
    webPreferences: {
      preload: path.resolve(ROOT, 'dist-preload', 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      // The preload needs only contextBridge, ipcRenderer and webFrame,
      // which a sandboxed preload has.
      sandbox: true,
      webSecurity: true,
    },
  })

  trustWebContents(mainWindow.webContents, 'main')
  desktopLog('window created')
  reloadAfterCrash(mainWindow)
  // Show the window on its first paint (ready-to-show), so it never
  // flashes empty. If that event has not come after a few seconds, show the
  // window anyway: a window that stays hidden leaves a running app with no
  // way in, which is worse than a brief empty frame.
  const win = mainWindow
  let shown = false
  const showWindow = (reason: string) => {
    if (shown || win.isDestroyed()) return
    shown = true
    clearTimeout(showFallback)
    win.show()
    win.focus()
    desktopLog(`window shown (${reason})`)
  }
  const showFallback = setTimeout(() => showWindow('no first paint after 5 s'), 5_000)
  win.once('ready-to-show', () => showWindow('first paint'))

  // Re-announce the voice hotkey on every load — a reload resets the
  // renderer's copy but not the main-process registration, so without
  // this the UI hints would fall back to the default label after ⌘R.
  mainWindow.webContents.on('did-finish-load', () => {
    announceVoiceHotkey()
    announceAppshotHotkey()
  })

  const withBackdrop = !!process.env.FREYJA_SCREENSHOT
  if (isDev) {
    mainWindow.loadURL(DEV_URL + (withBackdrop ? '?backdrop=1' : ''))
    mainWindow.webContents.openDevTools({ mode: 'detach' })
  } else {
    mainWindow.loadFile(path.join(ROOT, 'dist-renderer', 'index.html'), {
      query: withBackdrop ? { backdrop: '1' } : undefined,
    })
  }

  // Links that try to open a window are handled by installWindowGuards:
  // web links go to the browser, nothing else leaves the app.

  mainWindow.on('closed', () => {
    mainWindow = null
  })
}

/**
 * Bring the page back when its process dies. The window used to stay blank
 * until the app was restarted, while the bridge kept working behind it
 * (2026-12-28). Events wait in `earlyEvents` until the new page asks for
 * them, and each session reads what it missed from its events file
 * (missedSessionEvents). A page that keeps dying asks before it reloads.
 */
function reloadAfterCrash(win: BrowserWindow): void {
  const reloader = createCrashReloader()
  // Any reload (⌘R too): the page that is leaving must not be sent events
  // the next one needs.
  win.webContents.on('did-start-navigation', (details) => {
    if (details.isMainFrame && !details.isSameDocument) rendererReady = false
  })
  win.webContents.on('render-process-gone', (_event, details) => {
    if (details.reason === 'clean-exit' || win.isDestroyed()) return
    rendererReady = false
    if (reloader.mayReload()) {
      desktopLog(`page process gone (${details.reason}), reloading`)
      win.webContents.reload()
      return
    }
    desktopLog(`page process gone (${details.reason}) again, asking`)
    void dialog
      .showMessageBox(win, {
        type: 'error',
        buttons: ['Reload', 'Quit Freyja'],
        defaultId: 0,
        cancelId: 0,
        message: 'Freyja’s window keeps crashing',
        detail: 'Your chats stay on disk. Details are in ~/.freyja/main-events.jsonl.',
      })
      .then(({ response }) => {
        if (response === 1) app.quit()
        else if (!win.isDestroyed()) win.webContents.reload()
      })
  })
}

function forwardBridgeEvent(event: any): void {
  // A hotkey appshot lands in the composer, and the operator types the
  // question next. Bring the window forward only now that the capture is
  // done: raising it earlier would make Freyja the frontmost window, and the
  // bridge would capture Freyja itself. A failed capture does not raise the
  // window, since there is nothing to type about.
  if (event?.type === 'appshot_captured' && event.ok === true && event.source === 'hotkey') {
    raiseMainWindow()
  }
  // The renderer stamps events with this, not with the time it applies
  // them: that is its next animation frame, minutes later in a hidden window.
  if (event && typeof event === 'object' && typeof event.receivedAt !== 'number') {
    event.receivedAt = Date.now()
  }
  externalizeEventMedia(event)
  if (event?.type === 'ready') lastReadyEvent = event
  if (rendererReady) {
    mainWindow?.webContents.send(IPC.bridgeEvent, event)
  } else {
    earlyEvents.push(event)
  }
}

// ── Voice hotkey ────────────────────────────────────────────────────────
// Candidates in preference order. ⌥Space is deliberately NOT here: it is
// the default for Raycast/Alfred/Spotlight replacements, and a global
// hotkey goes to whoever grabbed it first — so ours would silently do
// nothing. ⌥⇧Space keeps the same finger position with one extra
// modifier. ⌃⌥Space is the classic macOS "next input source" binding, so
// it sits below the shift variants.
const VOICE_HOTKEY_CANDIDATES = [
  'Alt+Shift+Space',
  'Control+Shift+Space',
  'Control+Alt+Space',
  'CommandOrControl+Alt+V',
]

let activeVoiceHotkey: string | null = null

/** Pretty-print an Electron accelerator for UI hints: "⌥⇧space". */
function hotkeyLabel(accelerator: string): string {
  const parts = accelerator.split('+')
  const key = parts[parts.length - 1]
  const mods = parts
    .slice(0, -1)
    .map((m) =>
      m === 'CommandOrControl' || m === 'Command' || m === 'Cmd'
        ? '⌘'
        : m === 'Alt' || m === 'Option'
          ? '⌥'
          : m === 'Shift'
            ? '⇧'
            : m === 'Control' || m === 'Ctrl'
              ? '⌃'
              : m,
    )
    .join('')
  return mods + key.toLowerCase()
}

/** Register the first candidate the OS actually grants us. Returns the
 *  winning accelerator, or null if every candidate was taken. */
function registerVoiceHotkey(handler: () => void): string | null {
  const override = (process.env.FREYJA_VOICE_HOTKEY || '').trim()
  const candidates = override ? [override, ...VOICE_HOTKEY_CANDIDATES] : VOICE_HOTKEY_CANDIDATES
  for (const accelerator of candidates) {
    try {
      // register() returns false when another app already owns the combo.
      if (globalShortcut.register(accelerator, handler)) {
        console.info(`[main] voice hotkey registered: ${accelerator}`)
        return accelerator
      }
      console.warn(`[main] voice hotkey unavailable (taken): ${accelerator}`)
    } catch (err) {
      console.warn(`[main] voice hotkey rejected: ${accelerator}`, err)
    }
  }
  console.warn('[main] no voice hotkey could be registered — use the title-bar sigil')
  return null
}

/** Tell the renderer which hotkey actually took, so every hint in the UI
 *  shows the truth. Buffered like any bridge event if the renderer hasn't
 *  mounted yet, and re-sent on reload. */
function announceVoiceHotkey(): void {
  forwardBridgeEvent({
    type: 'voice_hotkey',
    accelerator: activeVoiceHotkey,
    label: activeVoiceHotkey ? hotkeyLabel(activeVoiceHotkey) : null,
  })
}

// ── Appshot hotkey ──────────────────────────────────────────────────────
// One keypress captures the frontmost window (image plus its accessibility
// text) into the composer. Same fallback chain as the voice hotkey, and the
// chords are deliberately awkward: a global hotkey takes the combo away from
// every other app, so a chord an app already uses would break that app.
// Both-Command-keys, the chord OpenAI uses, needs a key monitor with the
// Input Monitoring permission, and it starts macOS dictation.
const APPSHOT_HOTKEY_CANDIDATES = ['Control+Alt+Command+A', 'Control+Alt+Shift+A']

let activeAppshotHotkey: string | null = null

function registerAppshotHotkey(handler: () => void): string | null {
  const override = (process.env.FREYJA_APPSHOT_HOTKEY || '').trim()
  const candidates = override ? [override, ...APPSHOT_HOTKEY_CANDIDATES] : APPSHOT_HOTKEY_CANDIDATES
  for (const accelerator of candidates) {
    try {
      if (globalShortcut.register(accelerator, handler)) {
        console.info(`[main] appshot hotkey registered: ${accelerator}`)
        return accelerator
      }
      console.warn(`[main] appshot hotkey unavailable (taken): ${accelerator}`)
    } catch (err) {
      console.warn(`[main] appshot hotkey rejected: ${accelerator}`, err)
    }
  }
  console.warn('[main] no appshot hotkey could be registered — use the composer button')
  return null
}

function announceAppshotHotkey(): void {
  forwardBridgeEvent({
    type: 'appshot_hotkey',
    accelerator: activeAppshotHotkey,
    label: activeAppshotHotkey ? hotkeyLabel(activeAppshotHotkey) : null,
  })
}

/** A short click so the operator knows the keypress registered before the
 *  capture finishes. Fire and forget: a missing sound must not block it. */
function playAppshotSound(): void {
  try {
    const child = spawnProcess('afplay', ['/System/Library/Sounds/Tink.aiff'], {
      detached: true,
      stdio: 'ignore',
    })
    child.on('error', () => {})
    child.unref()
  } catch {
    /* no sound is fine */
  }
}

function captureAppshotFromHotkey(): void {
  playAppshotSound()
  const requestId = `appshot-${crypto.randomUUID()}`
  bridge?.sendCommand({ type: 'appshot_capture', requestId, source: 'hotkey' }).catch((err: unknown) => {
    console.warn('[main] appshot capture command failed:', err)
  })
}

function raiseMainWindow(): void {
  if (!mainWindow) return
  if (mainWindow.isMinimized()) mainWindow.restore()
  if (!mainWindow.isVisible()) mainWindow.show()
  mainWindow.focus()
}

// ── Island ──────────────────────────────────────────────────────────────
// The notch-hugging mini view (src/main/island.ts). It is a second window
// with its own tiny preload; the main renderer feeds it a digest of the
// store and performs the actions it sends back, so main stays policy-free.
const ISLAND_HOTKEY_CANDIDATES = ['Control+Alt+Command+I', 'Control+Alt+Shift+I']
let activeIslandHotkey: string | null = null

function islandLoadTarget(): { url: string } | { file: string } {
  return isDev ? { url: `${DEV_URL}/island.html` } : { file: path.join(ROOT, 'dist-renderer', 'island.html') }
}

function ensureIsland(enabled: boolean, notchWidth: number | null = null): void {
  if (!enabled) {
    island?.close()
    island = null
    return
  }
  if (island?.isOpen) {
    island.setNotchWidth(notchWidth)
    return
  }
  island = new IslandWindow({
    preload: path.resolve(ROOT, 'dist-preload', 'island-preload.cjs'),
    load: islandLoadTarget(),
    notchWidth,
    onCreated: (contents) => trustWebContents(contents, 'island'),
    // Taking the keyboard activated the app: keep the main window behind the app the person was in.
    keepBack: () => {
      if (mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible()) mainWindow.blur()
    },
  })
  island.setHotkey(hotkeyGlyphs(activeIslandHotkey))
  island.open()
}

function registerIslandHotkey(): string | null {
  const override = (process.env.FREYJA_ISLAND_HOTKEY || '').trim()
  const candidates = override ? [override, ...ISLAND_HOTKEY_CANDIDATES] : ISLAND_HOTKEY_CANDIDATES
  for (const accelerator of candidates) {
    try {
      if (
        globalShortcut.register(accelerator, () => {
          if (island) island.toggle()
          else ensureIsland(true, loadSettings().island?.notchWidth ?? null)
        })
      ) {
        console.info(`[main] island hotkey registered: ${accelerator}`)
        return accelerator
      }
      console.warn(`[main] island hotkey unavailable (taken): ${accelerator}`)
    } catch (err) {
      console.warn(`[main] island hotkey rejected: ${accelerator}`, err)
    }
  }
  return null
}

/** Actions the island sends. Raising the app is main's job; the rest is
 *  performed by the main renderer against its store. */
function performIslandAction(action: IslandAction): void {
  const raises = action.type === 'focus-app' || action.type === 'open' || action.type === 'dashboard' || action.type === 'palette-open' || action.type === 'view'
  if (raises) raiseMainWindow()
  if (action.type === 'focus-app') return
  mainWindow?.webContents.send(IPC.islandPerform, action)
}

function initBridge() {
  bridge = new HarnessBridge({
    harnessRoot: HARNESS_ROOT,
    workspace: USER_WORKSPACE,
    captureProxyUrl: captureProxy?.url,
    captureProxyToken: captureProxy?.token,
    inputProxyUrl: inputProxy?.url,
    inputProxyToken: inputProxy?.token,
    onEvent: forwardBridgeEvent,
  })

  // Start the gateway log tailer in parallel with the bridge subprocess
  // so the desktop sees live activity from Slack-routed sessions as well
  // as locally-driven ones. Events from the daemon flow into the SAME
  // bridgeEvent channel the renderer's store already routes by sessionId
  // — the store doesn't know (or need to know) which Python process
  // emitted any given event.
  if (!gatewayLogTailer) {
    gatewayLogTailer = new GatewayLogTailer(forwardBridgeEvent)
    gatewayLogTailer.start()
  }
  // The scheduler daemon's runs reach the renderer the same way, from its
  // log: the schedules dashboard and the sidebar follow them too.
  if (!schedulerDaemonLogTailer) {
    schedulerDaemonLogTailer = new SchedulerDaemonLogTailer(forwardBridgeEvent)
    schedulerDaemonLogTailer.start()
  }
  bridge
    .start()
    .then(async () => {
      // Push the user's persisted permission policy down to the bridge
      // immediately after startup so their choice applies to the first
      // tool call.
      try {
        const settings = loadSettings()
        if (settings.permissions?.autoApprove) {
          await bridge?.sendCommand({
            type: 'set_permission_policy',
            autoApprove: settings.permissions.autoApprove,
          })
        }
        // Always sent: the bridge enforces the blocklist and allowlist on
        // every computer-control input, including harness sessions. The
        // lists are edited in ~/.freyja/settings.json and apply at launch.
        await bridge?.sendCommand({
          type: 'set_computer_enabled',
          enabled: !!settings.computer?.enabled,
          blocklist: settings.computer?.blocklist ?? [],
          allowlist: settings.computer?.allowlist ?? [],
        })
      } catch {}
    })
    .catch((err) => {
      console.error('[main] bridge start failed:', err)
    })
}

/**
 * Ask the owner in a native dialog. Page script cannot click, read or
 * dismiss it, so a change that makes the agent more powerful needs a real
 * click even when script in the page asked for it. Cancel is the default
 * button, so a stray Enter does not approve.
 */
async function confirmWithOwner(message: string, detail: string, confirmLabel: string): Promise<boolean> {
  const opts: Electron.MessageBoxOptions = {
    type: 'warning',
    buttons: [confirmLabel, 'Cancel'],
    defaultId: 1,
    cancelId: 1,
    noLink: true,
    message,
    detail,
  }
  const parent = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  const res = parent ? await dialog.showMessageBox(parent, opts) : await dialog.showMessageBox(opts)
  return res.response === 0
}

const TIER_DETAIL: Record<string, string> = {
  low: 'Freyja will run low-risk tools without asking.',
  medium: 'Freyja will run low and medium-risk tools without asking.',
  high: 'Freyja will run high-risk tools, such as shell commands and file writes, without asking.',
  yolo: 'Freyja will run every tool without asking, destructive commands included.',
}

function confirmTierRaise(tier: string, scope: string): Promise<boolean> {
  return confirmWithOwner(
    `Stop asking before ${tier}-risk tools in ${scope}?`,
    TIER_DETAIL[tier] ?? '',
    'Stop asking',
  )
}

function setupIpc() {
  handle(IPC.appInfo, (): AppInfo => {
    return {
      version: app.getVersion(),
      electronVersion: process.versions.electron || '',
      platform: process.platform,
      workspace: USER_WORKSPACE,
      harnessRoot: HARNESS_ROOT,
    }
  })

  handle(IPC.getMode, () => {
    // The renderer calls this on mount. Flush any buffered events
    // (especially the `ready` event with the model list) that fired
    // before the renderer's event listener was registered.
    if (!rendererReady) {
      rendererReady = true
      if (lastReadyEvent && !earlyEvents.includes(lastReadyEvent)) {
        // A page that reloaded starts on an empty chat of its own. The id
        // the bridge named at its start is by now a chat with a history, and
        // an empty one under that id would be saved over it.
        mainWindow?.webContents.send(IPC.bridgeEvent, {
          ...lastReadyEvent,
          sessionId: `desktop-${Date.now().toString(16)}`,
        })
      }
      for (const ev of earlyEvents) {
        mainWindow?.webContents.send(IPC.bridgeEvent, ev)
      }
      earlyEvents.length = 0
    }
    return bridge?.getMode() ?? 'error'
  })

  // ── Island ────────────────────────────────────────────────────
  handle(IPC.islandDigest, (_event, digest: IslandDigest) => {
    island?.setDigest(digest)
    return { ok: true }
  })
  handle(IPC.islandAction, (_event, action: IslandAction) => {
    performIslandAction(action)
    return { ok: true }
  }, { from: ['island'] })
  handle(IPC.islandPalette, (_event, index: IslandPaletteIndex) => {
    island?.setPalette(index)
    return { ok: true }
  })
  handle(IPC.islandControl, (_event, control: IslandControl) => {
    island?.control(control)
    return { ok: true }
  }, { from: ['island'] })

  handle(IPC.sendCommand, async (_event, cmd: BridgeCommand) => {
    // Raising one session to high or yolo needs the owner's click in a
    // native dialog, whichever process owns the session.
    if (cmd?.type === 'set_permission_policy') {
      const tier = String((cmd as any).autoApprove || '')
      if (tierRank(tier) < 0) return { ok: false, error: 'unknown permission tier' }
      if (tierRank(tier) >= tierRank('high') && !(await confirmTierRaise(tier, 'this session'))) {
        return { ok: false, cancelled: true, error: 'cancelled' }
      }
    }
    // Gateway-routed sessions live inside the daemon (Slack today,
    // plus any sub-agents the daemon spawned beneath them). We route
    // the command to the daemon's control-channel file so its loop
    // dispatches it instead of sending to the local bridge subprocess
    // (which has no idea those sessions exist).
    //
    // Ownership comes from the log tailer's daemonOwned map: any
    // sessionId we've seen emit on the gateway log, plus a bootstrap
    // for ids shaped like ``freyja:<platform>:...`` for the first
    // command that fires before we've observed any events. This is
    // how sub-agent permission approvals reach the right process —
    // their ids look like ``sub_<hex>_<n>`` and don't carry a prefix
    // we could grep on, so we have to learn them from event traffic.
    const cmdSessionId = String((cmd as any)?.sessionId || '')
    if (cmdSessionId && (gatewayLogTailer?.isDaemonOwned(cmdSessionId) ?? false)) {
      const c = cmd as any
      if (cmd.type === 'permission_response') {
        return sendControlCommand({
          type: 'permission_response',
          sessionId: cmdSessionId,
          requestId: String(c.requestId || ''),
          approved: !!c.approved,
          response: c.response,
        })
      }
      if (cmd.type === 'set_permission_policy') {
        return sendControlCommand({
          type: 'set_permission_policy',
          sessionId: cmdSessionId,
          autoApprove: String(c.autoApprove || ''),
        })
      }
      if (cmd.type === 'skill_candidate_resolve') {
        return sendControlCommand({
          type: 'skill_candidate_resolve',
          sessionId: cmdSessionId,
          candidateId: String(c.candidateId || ''),
          action: c.action === 'promote' ? 'promote' : 'discard',
          edits: c.edits,
        })
      }
      if (cmd.type === 'skill_learn_this') {
        return sendControlCommand({
          type: 'skill_learn_this',
          sessionId: cmdSessionId,
          guidance: typeof c.guidance === 'string' ? c.guidance : undefined,
        })
      }
      if (cmd.type === 'cancel' || cmd.type === 'force_cancel') {
        // A stop for work the daemon runs goes through the bridge, which
        // hands it to the daemon or says that none runs. A sub-agent's id
        // does not tell the bridge where it runs, so mark it here.
        cmd = { ...cmd, gatewayOwned: true }
      }
      // Fall through for other command types — they may not be supported
      // on the daemon today, but the local bridge will give a clear error
      // if they're misrouted, which is better than silently dropping.
    }
    if (!bridge) return { ok: false, error: 'bridge not ready' }
    try {
      await bridge.sendCommand(cmd)
      return { ok: true }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.requestDemoBurst, async () => {
    bridge?.triggerDemoBurst()
    return { ok: true }
  })

  handle(IPC.restartBridge, async () => {
    // Kill + respawn the Python bridge subprocess so code changes
    // under bridge/ and engine/ pick up without needing a
    // full app quit/relaunch. The renderer's `ready` handler
    // re-hydrates the session state once the replacement bridge
    // emits its ready event.
    if (!bridge) return { ok: false, error: 'bridge not initialized' }
    try {
      await bridge.restart()
      return { ok: true }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  // Web and mail links go to the OS; so do the System Settings privacy
  // panes the computer-use wizard opens. Any other scheme is refused: the OS
  // runs some of them on one click (an app, a .command file, an smb mount).
  // Files open through openPath below.
  handle(IPC.openExternal, async (_event, url: unknown) => {
    const decision = externalUrlAction(url, { mailto: true, systemSettings: true })
    if (decision.action !== 'open') {
      console.warn(`[main] openExternal refused: ${decision.action === 'deny' ? decision.reason : 'not a link'}`)
      return { ok: false, error: decision.action === 'deny' ? decision.reason : 'not a link' }
    }
    await shell.openExternal(decision.url)
    return { ok: true }
  })

  // Open a file on disk in its default app. A file the OS would run (an
  // app, a script, an installer, anything with an execute bit) is shown in
  // Finder instead, so one click on an agent-written path never runs code.
  handle(IPC.mediaDownload, async (_event, url: unknown, name: unknown) => {
    const ref = parseMediaUrl(String(url))
    if (!ref) return { ok: false, error: 'not a stored image' }
    try {
      const options = { defaultPath: path.basename(String(name || 'image')) }
      const picked = mainWindow
        ? await dialog.showSaveDialog(mainWindow, options)
        : await dialog.showSaveDialog(options)
      if (picked.canceled || !picked.filePath) return { ok: false, error: 'cancelled' }
      await fs.promises.copyFile(storedMediaPath(ref.sha256, ref.mimeType), picked.filePath)
      return { ok: true }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.openPath, async (_event, filePath: unknown) => {
    if (typeof filePath !== 'string' || !path.isAbsolute(filePath)) {
      return { ok: false, error: 'not an absolute path' }
    }
    let real: string
    let st: fs.Stats
    try {
      real = fs.realpathSync(filePath)
      st = fs.statSync(real)
    } catch {
      return { ok: false, error: 'not found' }
    }
    if (isRiskyToOpen(real, st)) {
      shell.showItemInFolder(real)
      return { ok: true, revealed: true }
    }
    const err = await shell.openPath(real)
    return err ? { ok: false, error: err } : { ok: true }
  })

  handle(IPC.widgetServe, async (_event, html: unknown) => {
    const url = serveWidget(html)
    return url ? { ok: true, url } : { ok: false, error: 'widget too large' }
  })

  // Read an artifact file from disk. Only indexed artifacts, by real path
  // (resolveArtifactPath): never any file under home. Returns text for text
  // files, base64 for binary (images, etc).
  handle(IPC.artifactRead, async (_event, filePath: string) => {
    try {
      const resolved = await resolveArtifactPath(filePath)
      if (!resolved) {
        return {
          ok: false,
          content: null,
          binary: null,
          mimeType: '',
          size: 0,
          error: 'Not an artifact Freyja knows about',
        }
      }
      const stat = fs.statSync(resolved)
      if (!stat.isFile()) {
        return {
          ok: false,
          content: null,
          binary: null,
          mimeType: '',
          size: 0,
          error: 'Not a regular file',
        }
      }
      // One shared table (src/shared/mime.ts) rather than a second copy here.
      // The copy this replaces had no pdf / mp4 / mov / wav / mp3 entries, so
      // every media artifact came back as `text/plain` — which is why the
      // preview's `mimeType.startsWith('video/')` checks could never fire and
      // a generated video showed as an opaque "binary file" card.
      //
      // Unknown extensions still fall back to text, as before: a `.foo` file
      // full of prose should read as prose, not as bytes.
      const mimeType = mimeTypeForPath(resolved, 'text/plain')

      // Streamed types are never read here. The preview plays them from the
      // local artifact origin, which supports Range — base64-ing a video
      // through IPC cannot seek, and would move the whole file through the
      // renderer's memory to play it from the start. So they also skip the
      // size cap below, which exists for things we actually load.
      if (isStreamableType(mimeType) || mimeType === 'application/pdf') {
        return { ok: true, content: null, binary: null, mimeType, size: stat.size }
      }

      // 5MB cap — don't try to load giant files into the preview pane.
      const MAX = 5 * 1024 * 1024
      if (stat.size > MAX) {
        return {
          ok: false,
          content: null,
          binary: null,
          mimeType,
          size: stat.size,
          error: `File too large (${Math.round(stat.size / 1024 / 1024)}MB > 5MB)`,
        }
      }

      if (isBinaryType(mimeType)) {
        const buf = fs.readFileSync(resolved)
        return {
          ok: true,
          content: null,
          binary: buf.toString('base64'),
          mimeType,
          size: stat.size,
          sha256: crypto.createHash('sha256').update(buf).digest('hex'),
        }
      }
      const content = fs.readFileSync(resolved, 'utf8')
      return {
        ok: true,
        content,
        binary: null,
        mimeType,
        size: stat.size,
        // The editor sends this back on save so a write that would clobber an
        // agent's concurrent change is refused instead of silently winning.
        sha256: crypto.createHash('sha256').update(content, 'utf8').digest('hex'),
      }
    } catch (err) {
      return {
        ok: false,
        content: null,
        binary: null,
        mimeType: '',
        size: 0,
        error: String(err),
      }
    }
  })

  // Write an artifact file — sandboxed the same way as read.
  //
  // An operator edit is a real revision, so it gets a manifest row like any
  // agent write. Without one, the manifest keeps serving the pre-edit
  // bytes/lines/sha256 and the index keeps serving the pre-edit excerpt
  // forever. `expectedSha256` is the optimistic-concurrency guard: the browser
  // sends the hash it read, and a mismatch means the file moved underneath the
  // editor (an agent wrote to it mid-edit) so we refuse rather than clobber.
  handle(
    IPC.artifactWrite,
    async (
      _event,
      filePath: string,
      content: string,
      expectedSha256?: string | null,
    ) => {
      try {
        const resolved = await resolveArtifactPath(filePath)
        if (!resolved) {
          return { ok: false, error: 'Not an artifact Freyja knows about' }
        }
        if (expectedSha256) {
          // Hash the DECODED string, matching artifactRead. Hashing raw bytes
          // here would never agree for a file that isn't valid UTF-8: the read
          // hands the editor a string with replacement characters and hashes
          // that, so a byte-hash comparison rejects every save of such a file
          // as "changed on disk".
          let current: string | null = null
          try {
            current = crypto
              .createHash('sha256')
              .update(fs.readFileSync(resolved, 'utf8'), 'utf8')
              .digest('hex')
          } catch {
            current = null
          }
          if (current && current !== expectedSha256) {
            return {
              ok: false,
              stale: true,
              error: 'File changed on disk since it was opened — reload before saving',
            }
          }
        }
        fs.writeFileSync(resolved, content, 'utf8')
        const bytes = Buffer.byteLength(content, 'utf8')
        const sha256 = crypto.createHash('sha256').update(content, 'utf8').digest('hex')
        const lines = content.length === 0
          ? 0
          : content.split('\n').length - (content.endsWith('\n') ? 1 : 0)
        await artifactIndexRecordUserEdit(resolved, { bytes, sha256, lines })
        return { ok: true, bytes, sha256, lines }
      } catch (err) {
        return { ok: false, error: String(err) }
      }
    },
  )

  // ── Global artifact index ─────────────────────────────────────
  handle(IPC.artifactIndexQuery, async (_event, q) => {
    try {
      const result = await artifactIndexQuery(q ?? {})
      // Note badges are cheap to join here and save the renderer a second
      // round trip for every page it draws.
      const counts = artifactOpenNoteCounts()
      if (counts.size > 0) {
        for (const row of result.rows) {
          const n = counts.get(row.path)
          if (n) row.noteCount = n
        }
      }
      return result
    } catch (err) {
      return {
        ok: false,
        rows: [],
        total: 0,
        facets: { types: [], sessions: [], creators: [] },
        stats: {
          artifacts: 0,
          revisions: 0,
          sessions: 0,
          projects: 0,
          missing: 0,
          builtAt: 0,
        },
        error: String(err),
      }
    }
  })

  // Resolve an artifact to a URL on the local preview origin. Null when the
  // server didn't start or the path isn't under the home directory — callers
  // fall back to a static, script-free preview.
  handle(IPC.artifactServeUrl, async (_event, filePath: string) => {
    try {
      if (!artifactServer) return { ok: false, error: 'preview server unavailable' }
      const resolved = await resolveArtifactPath(filePath)
      const served = resolved ? artifactServer.serve(resolved) : null
      if (!served) return { ok: false, error: 'Not an artifact Freyja knows about' }
      return { ok: true, url: served.url }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.artifactIndexStats, async () => {
    try {
      await artifactIndexIngest()
      return { ok: true, stats: artifactIndexStats() }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.artifactIndexRevisions, async (_event, filePath: string) => {
    try {
      return { ok: true, rows: await artifactIndexRevisions(String(filePath || '')) }
    } catch (err) {
      return { ok: false, rows: [], error: String(err) }
    }
  })

  // ── Artifact notes ────────────────────────────────────────────
  handle(IPC.artifactNoteList, async (_event, filePath?: string) => {
    try {
      return { ok: true, notes: listArtifactNotes(filePath || undefined) }
    } catch (err) {
      return { ok: false, notes: [], error: String(err) }
    }
  })

  handle(
    IPC.artifactNoteCreate,
    async (
      _event,
      input: {
        artifactPath: string
        body: string
        anchor: { startLine: number; endLine: number; quote: string } | null
        targetSessionId?: string
      },
    ) => {
      try {
        const body = String(input?.body || '').trim()
        const artifactPath = String(input?.artifactPath || '')
        if (!body) return { ok: false, error: 'Comment is empty' }
        if (!artifactPath) return { ok: false, error: 'No artifact selected' }

        const note = await createArtifactNote({
          artifactPath,
          body,
          anchor: input?.anchor ?? null,
          targetSessionId: input?.targetSessionId,
        })

        if (!note.targetSessionId) {
          const updated = await markArtifactNoteDelivered(note.id, {
            ok: false,
            error: 'No session is recorded as having produced this artifact',
          })
          return { ok: true, note: updated ?? note, delivery: 'none' }
        }

        // Same ownership split as sendCommand: a Slack-owned session lives in
        // the daemon process, so its note goes down the control channel.
        const daemonOwned =
          gatewayLogTailer?.isDaemonOwned(note.targetSessionId) ?? false
        const payload = {
          type: 'artifact_note' as const,
          sessionId: note.targetSessionId,
          noteId: note.id,
          artifactPath: note.artifactPath,
          artifactFilename: note.artifactFilename,
          body: note.body,
          anchor: note.anchor,
        }
        let sent: { ok: boolean; error?: string }
        if (daemonOwned) {
          sent = sendControlCommand(payload)
        } else if (!bridge) {
          sent = { ok: false, error: 'bridge not ready' }
        } else {
          try {
            await bridge.sendCommand(payload)
            sent = { ok: true }
          } catch (err) {
            sent = { ok: false, error: String(err) }
          }
        }
        const updated = await markArtifactNoteDelivered(note.id, sent)
        return {
          ok: true,
          note: updated ?? note,
          delivery: sent.ok ? 'live' : 'queued',
          error: sent.ok ? undefined : sent.error,
        }
      } catch (err) {
        return { ok: false, error: String(err) }
      }
    },
  )

  handle(IPC.artifactNoteResolve, async (_event, id: string) => {
    try {
      const note = await resolveArtifactNote(String(id || ''))
      return note ? { ok: true, note } : { ok: false, error: 'Note not found' }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionList, async () => {
    try {
      return { ok: true, sessions: persistListSessions() }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionLoad, async (_event, id: string) => {
    try {
      const session = persistLoadSession(id)
      return { ok: true, session, missed: missedSessionEvents(id, session?.slice) }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionSave, async (_event, payload: PersistedSession) => {
    try {
      const start = Date.now()
      const { bytes, previews } = await persistSaveSession(payload)
      const durationMs = Date.now() - start
      console.log(
        `[persistence] saved session ${payload.id} (${Math.round(bytes / 1024)}KB in ${durationMs}ms)`,
      )
      return { ok: true, bytes, durationMs, previews }
    } catch (err) {
      logMainCrash({
        event: { type: 'error', level: 'error', kind: 'session-save-failed' },
        sessionId: payload?.id,
        message: String(err),
      })
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionIndexSave, async (_event, payload: PersistedSessionMeta[]) => {
    try {
      const start = Date.now()
      const bytes = await persistSaveSessionIndex(payload)
      const durationMs = Date.now() - start
      console.log(
        `[persistence] saved session index (${payload.length} rows, ${Math.round(bytes / 1024)}KB in ${durationMs}ms)`,
      )
      return { ok: true, bytes, durationMs }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  // The rows that changed since the renderer's last index save, and the ids
  // of every row to keep: each turn sent all ~3,600 rows (20 MB) before.
  handle(IPC.sessionIndexPatch, async (_event, payload: { rows?: PersistedSessionMeta[]; keep?: string[] }) => {
    try {
      const rows = Array.isArray(payload?.rows) ? payload.rows : []
      const keep = Array.isArray(payload?.keep) ? payload.keep.filter((id) => typeof id === 'string') : []
      const { bytes, missing } = await persistPatchSessionIndex(rows, keep)
      return { ok: true, bytes, missing }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionDelete, async (_event, id: string) => {
    try {
      return { ok: persistDeleteSession(id) }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionHide, async (_event, id: string) => {
    try {
      persistHideSession(id)
      return { ok: true }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  // Sidebar search over every session file, not just the loaded ones. The
  // files are read on a worker; its per-file cache sits next to the
  // artifact index, outside the sessions dir that other readers list.
  handle(IPC.sessionSearch, async (_event, query: unknown) => {
    try {
      if (!sessionSearcher) {
        const dir = persistSessionsDirectory()
        sessionSearcher = createSessionSearcher({
          sessionsDir: dir,
          cacheFile: path.join(path.dirname(dir), 'session-search-index.json'),
        })
      }
      const started = Date.now()
      const result = await sessionSearcher.search(typeof query === 'string' ? query : '')
      const ms = Date.now() - started
      if (ms > 1000) {
        console.log(
          `[sessionSearch] ${ms}ms: ${result.sessions ?? 0} sessions, ` +
            `${result.reread ?? 0} re-read, ${result.ids.length} hits`,
        )
      }
      return result
    } catch (err) {
      return { ok: false, ids: [], error: String(err) }
    }
  })

  // Read the compaction telemetry JSONL written by the Python bridge.
  // The metrics dashboard calls this on open, on refresh and when its time
  // window changes. With `sinceTs` (epoch seconds) it gets that window's rows,
  // read from the file's tail. Without it, every row on disk: the "all"
  // window is only honest if nothing is trimmed here, and that reader is
  // incremental, so a refresh only parses what was appended.
  handle(IPC.compactionMetrics, async (_event, sinceTs?: unknown) => {
    try {
      const rows =
        typeof sinceTs === 'number' && Number.isFinite(sinceTs)
          ? await readCompactionTelemetrySince(sinceTs)
          : await readCompactionTelemetry()
      return { ok: true, rows }
    } catch (err) {
      return { ok: false, rows: [], error: String(err) }
    }
  })

  // Per-session action ledger — what the agent did (effects/observations).
  handle(IPC.getActionLedger, async (_event, id: string) => {
    return persistReadActionLedger(id)
  })

  // Per-turn tokens, cache use and cost — the receipt's turn table.
  handle(IPC.getTurnLedger, async (_event, id: string) => {
    return persistReadTurnLedger(id)
  })

  // Morning briefing — daily synthesis written by the briefer job.
  handle(IPC.getBriefing, async (_event, date?: string) => {
    return persistReadBriefing(date)
  })

  // Per-session working memory — the agent's grounded workstreams (one doc).
  handle(IPC.getWorkingMemory, async (_event, id: string) => {
    return persistReadWorkingMemory(id)
  })

  // Per-session recall — search the verbatim pre-compaction transcript archive.
  handle(IPC.getRecall, async (_event, id: string, query?: string) => {
    return persistReadRecall(id, query)
  })

  handle(IPC.sessionExport, async (_event, id: string) => {
    // Show a save dialog on the main process, then write the full
    // session JSON + a condensed .trace.txt sibling so the exported
    // bundle is easy to both reload and eyeball. Returns the final
    // paths so the renderer can show a "reveal in Finder" affordance.
    try {
      const focused = BrowserWindow.getFocusedWindow() ?? BrowserWindow.getAllWindows()[0]
      const defaultName = `${id}-${new Date().toISOString().replace(/[:.]/g, '-')}.json`
      const saveRes = await dialog.showSaveDialog(focused ?? undefined as any, {
        title: 'Export session trace',
        defaultPath: defaultName,
        filters: [{ name: 'JSON', extensions: ['json'] }],
      })
      if (saveRes.canceled || !saveRes.filePath) {
        return { ok: false, cancelled: true }
      }
      const res = await persistExportSession(id, saveRes.filePath)
      if (!res.ok) return res
      // Reveal the exported file in Finder so the user doesn't have
      // to go hunting for it.
      shell.showItemInFolder(res.jsonPath)
      return res
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.sessionDownload, async (_event, id: string) => {
    // One file with the whole session. Main writes it: it reads the raw
    // transcript and the full tool outputs from disk, and streams the result.
    try {
      const sess = persistLoadSession(id)
      if (!sess) return { ok: false, error: 'session not found' }
      const safeName = (sess.title || 'session')
        .replace(/[^a-zA-Z0-9-_ ]/g, '')
        .replace(/\s+/g, '-')
        .slice(0, 50)
      const focused = BrowserWindow.getFocusedWindow() ?? BrowserWindow.getAllWindows()[0]
      const saveRes = await dialog.showSaveDialog(focused ?? undefined as any, {
        title: 'Download session',
        defaultPath: `freyja-${safeName}-${id.slice(-8)}.json`,
        filters: [{ name: 'JSON', extensions: ['json'] }],
      })
      if (saveRes.canceled || !saveRes.filePath) return { ok: false, cancelled: true }
      const res = await persistWriteSessionDownload(id, saveRes.filePath)
      if (res.ok) shell.showItemInFolder(res.path)
      return res
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.settingsGet, async () => {
    try {
      return { ok: true, settings: loadSettings() }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  handle(IPC.settingsUpdate, async (_event, patch: Partial<DesktopSettings>) => {
    try {
      const problem = settingsPatchProblem(patch)
      if (problem) return { ok: false, error: problem }
      const nextTier = patch.permissions?.autoApprove
      if (nextTier !== undefined) {
        if (tierRank(nextTier) < 0) return { ok: false, error: 'unknown permission tier' }
        const currentTier = loadSettings().permissions?.autoApprove
        if (
          tierRank(nextTier) > tierRank(currentTier) &&
          !(await confirmTierRaise(nextTier, 'every new session'))
        ) {
          return { ok: false, cancelled: true, error: 'cancelled' }
        }
      }
      const next = saveSettings(patch)
      // Appearance lands on the window right away; the renderer sees the
      // change through `prefers-color-scheme` and re-skins itself.
      if (patch.appearance?.theme !== undefined) {
        applyAppearance(next)
      }
      // The island opens or closes with its switch; a notch override lands at once.
      if (patch.island !== undefined) {
        ensureIsland(next.island?.enabled !== false, next.island?.notchWidth ?? null)
      }
      // Push the new permission policy down to the bridge so in-flight
      // sessions see it immediately without needing a restart.
      if (bridge && next.permissions?.autoApprove) {
        await bridge
          .sendCommand({
            type: 'set_permission_policy',
            autoApprove: next.permissions.autoApprove,
          })
          .catch(() => {})
      }
      // Same for computer control: if the toggle changed, tell the
      // bridge so it rebuilds each session's tool registry. The lists ride
      // along from settings.json; this screen cannot change them.
      if (bridge && patch.computer) {
        await bridge
          .sendCommand({
            type: 'set_computer_enabled',
            enabled: !!next.computer?.enabled,
            blocklist: next.computer?.blocklist ?? [],
            allowlist: next.computer?.allowlist ?? [],
          })
          .catch(() => {})
      }
      return { ok: true, settings: next }
    } catch (err) {
      return { ok: false, error: String(err) }
    }
  })

  // ── Gateway / Slack onboarding ─────────────────────────────────
  // Configure the helper module with our harness root so it can find
  // the bundled Python + the freyja CLI script.
  configureGatewayBridge({ harnessRoot: HARNESS_ROOT })

  // Keep the gateway daemon's key file in step with the desktop's env.
  // The daemon doesn't inherit our environment — it reads
  // ~/.freyja/.env — and before this ran only the Slack wizard ever
  // wrote that file, so a key added to the project .env afterwards
  // never reached Slack sessions. Fire and forget: the sync merges,
  // never blanks a key, and must not delay window creation.
  void syncProviderKeysToDaemonEnv().then((keys) => {
    if (keys.length > 0) {
      console.log(`[gateway] synced ${keys.length} provider key(s) to ~/.freyja/.env`)
    }
  })

  handle(IPC.gatewayStatus, async () => handleGatewayStatus())
  handle(IPC.gatewayInstall, async () => {
    const ok = await confirmWithOwner(
      'Install the Slack gateway?',
      'It runs in the background at login and answers Slack messages as your agent.',
      'Install',
    )
    return ok ? handleGatewayInstall() : { ok: false, error: 'cancelled' }
  })
  handle(IPC.gatewayUninstall, async () => handleGatewayUninstall())
  handle(IPC.gatewayStart, async () => handleGatewayStart())
  handle(IPC.gatewayStop, async () => handleGatewayStop())

  handle(IPC.slackManifest, async () => handleSlackManifest())
  handle(IPC.slackCopyManifest, async () => handleSlackCopyManifest())
  handle(
    IPC.slackVerifyTokens,
    async (_e, botToken: string, appToken: string) =>
      handleSlackVerifyTokens(botToken, appToken),
  )
  handle(
    IPC.slackSaveTokens,
    async (_e, botToken: string, appToken: string) => {
      const ok = await confirmWithOwner(
        'Save these Slack tokens?',
        'Freyja will connect to the Slack workspace these tokens belong to and replace any tokens saved before.',
        'Save',
      )
      return ok ? handleSlackSaveTokens(botToken, appToken) : { ok: false, error: 'cancelled' }
    },
  )
  handle(
    IPC.slackSetAllowlist,
    async (_e, teamId: string, userIds: string[], enforce: boolean) => {
      const who = Array.isArray(userIds) && userIds.includes('*')
        ? 'every member of the workspace'
        : `${Array.isArray(userIds) ? userIds.length : 0} named member(s)`
      const ok = await confirmWithOwner(
        'Change who can talk to your agent in Slack?',
        `After this, ${who} can send it work${enforce ? '' : ', and the list is not enforced'}.`,
        'Change',
      )
      return ok ? handleSlackSetAllowlist(teamId, userIds, enforce) : { ok: false, error: 'cancelled' }
    },
  )
  handle(IPC.slackGetConfig, async () => handleSlackGetConfig())
  handle(IPC.jevClassify, async (_e, query: string) => classifyPaletteQuery(String(query ?? '')), {
    from: ['main', 'island'],
  })
  handle(IPC.palettePrs, async (_e, scope: string, repo?: string) => listPalettePrs(String(scope ?? 'review-requested'), repo ? String(repo) : undefined))
  handle(IPC.paletteClipboard, async () => readPaletteClipboard())
  handle(IPC.paletteReveal, async (_e, filePath: string) => {
    shell.showItemInFolder(String(filePath ?? ''))
  })
  handle(IPC.paletteOpenExternal, async (_e, url: unknown) => {
    const decision = externalUrlAction(url)
    if (decision.action === 'open') await shell.openExternal(decision.url)
  })
  handle(IPC.llmKeysProbe, async () => handleLlmKeysProbe())

  // ── Skill-learning surface ───────────────────────────────────────
  // Read-only queries (rollup, list candidates, list rejected) shell
  // out to the Python helper so the renderer never has to talk to the
  // bridge subprocess directly. File reads/writes (skill:save,
  // skill:readFile, skill:open) operate on FREYJA_HOME/skills using
  // Node fs — no Python round-trip needed for those.
  handle(IPC.skillRollup, async (_e, skillName: string) => {
    const norm = sanitizeSkillName(skillName)
    if (!norm) return { ok: false, error: 'invalid_skill_name' }
    const res = await runSkillHelper(['rollup', norm])
    if (!res.ok) return { ok: false, error: res.error ?? 'helper_failed' }
    return res.payload ?? { ok: false, error: 'helper_empty' }
  })
  handle(IPC.skillListCandidates, async () => {
    const res = await runSkillHelper(['list-candidates'])
    if (!res.ok) return { ok: false, error: res.error ?? 'helper_failed' }
    return res.payload ?? { ok: false, error: 'helper_empty' }
  })
  handle(IPC.skillListRejected, async (_e, limit?: number) => {
    const args = typeof limit === 'number' && limit > 0
      ? ['list-rejected', String(limit)]
      : ['list-rejected']
    const res = await runSkillHelper(args)
    if (!res.ok) return { ok: false, error: res.error ?? 'helper_failed' }
    return res.payload ?? { ok: false, error: 'helper_empty' }
  })
  handle(IPC.skillListPromoted, async (_e, limit?: number) => {
    const args = typeof limit === 'number' && limit > 0
      ? ['list-promoted', String(limit)]
      : ['list-promoted']
    const res = await runSkillHelper(args)
    if (!res.ok) return { ok: false, error: res.error ?? 'helper_failed' }
    return res.payload ?? { ok: false, error: 'helper_empty' }
  })
  handle(IPC.skillCandidateDiff, async (_e, candidateId: string) => {
    if (typeof candidateId !== 'string' || !candidateId) {
      return { ok: false, error: 'invalid_candidate_id' }
    }
    const res = await runSkillHelper(['candidate-diff', candidateId])
    if (!res.ok) return { ok: false, error: res.error ?? 'helper_failed' }
    return res.payload ?? { ok: false, error: 'helper_empty' }
  })
  handle(IPC.skillReadFile, async (_e, skillName: string) => {
    const norm = sanitizeSkillName(skillName)
    if (!norm) return { ok: false, error: 'invalid_skill_name' }
    const skillPath = path.join(SKILLS_ROOT, norm, 'SKILL.md')
    try {
      const body = await fs.promises.readFile(skillPath, 'utf-8')
      return { ok: true, body, path: skillPath }
    } catch (err: any) {
      return { ok: false, error: err?.message ?? String(err) }
    }
  })
  handle(
    IPC.skillSave,
    async (_e, skillName: string, body: string) => {
      const norm = sanitizeSkillName(skillName)
      if (!norm) return { ok: false, error: 'invalid_skill_name' }
      if (typeof body !== 'string') {
        return { ok: false, error: 'invalid_body' }
      }
      // Enforce containment: resolve and require the path lives under
      // SKILLS_ROOT after symlink expansion (defense in depth on top of
      // the sanitizeSkillName regex).
      const targetDir = path.join(SKILLS_ROOT, norm)
      const resolved = path.resolve(targetDir)
      const rootResolved = path.resolve(SKILLS_ROOT) + path.sep
      if (!(resolved + path.sep).startsWith(rootResolved)) {
        return { ok: false, error: 'invalid_skill_name' }
      }
      const targetPath = path.join(resolved, 'SKILL.md')
      try {
        await fs.promises.mkdir(resolved, { recursive: true })
        const tmp = path.join(resolved, `.SKILL.md.tmp-${Date.now()}`)
        await fs.promises.writeFile(tmp, body, 'utf-8')
        await fs.promises.rename(tmp, targetPath)
        return { ok: true, path: targetPath }
      } catch (err: any) {
        return { ok: false, error: err?.message ?? String(err) }
      }
    },
  )
  handle(IPC.skillOpen, async (_e, skillName: string) => {
    const norm = sanitizeSkillName(skillName)
    if (!norm) return { ok: false, error: 'invalid_skill_name' }
    const skillPath = path.join(SKILLS_ROOT, norm, 'SKILL.md')
    try {
      const stat = await fs.promises.stat(skillPath)
      if (!stat.isFile()) return { ok: false, error: 'not_a_file' }
      const result = await shell.openPath(skillPath)
      if (result) return { ok: false, error: result }
      return { ok: true, path: skillPath }
    } catch (err: any) {
      return { ok: false, error: err?.message ?? String(err) }
    }
  })
  // Filesystem path autocomplete — Hermes-style. Fires on every
  // keystroke from the InputDock so it stays fast: directory readdir
  // only, no recursive walk. Hard-capped at 40 results and 1000 entries
  // scanned so a huge dir (e.g. `~/node_modules`) doesn't stall the
  // ipc loop.
  handle(IPC.fsCompletePath, async (_e, rawPrefix: string) => {
    if (typeof rawPrefix !== 'string' || rawPrefix.length === 0) {
      return { ok: true, matches: [] }
    }
    const HOME = os.homedir()
    // The prefix the operator sees in the textarea — we preserve `~/`
    // in the returned path so the inserted string matches their typing
    // verbatim (replacing `~/` with `/Users/foo/` would be jarring).
    const usesHome = rawPrefix.startsWith('~/')
    const expanded = usesHome
      ? path.join(HOME, rawPrefix.slice(2))
      : rawPrefix
    // Split into directory + basename prefix. If the input ends with
    // `/` we list the directory itself (no name filter); otherwise we
    // list the parent and filter by the partial basename.
    const endsWithSep = rawPrefix.endsWith('/')
    let dirToList: string
    let basenameFilter: string
    let dirDisplay: string
    if (endsWithSep) {
      dirToList = expanded
      basenameFilter = ''
      dirDisplay = rawPrefix
    } else {
      dirToList = path.dirname(expanded)
      basenameFilter = path.basename(expanded)
      const lastSep = rawPrefix.lastIndexOf('/')
      dirDisplay = lastSep >= 0 ? rawPrefix.slice(0, lastSep + 1) : ''
    }
    try {
      const entries = await fs.promises.readdir(dirToList, { withFileTypes: true })
      const filterLower = basenameFilter.toLowerCase()
      const wantsDotfiles = basenameFilter.startsWith('.')
      const matches: Array<{ name: string; path: string; isDir: boolean }> = []
      const MAX = 40
      const MAX_SCAN = 1000
      let scanned = 0
      for (const entry of entries) {
        scanned += 1
        if (scanned > MAX_SCAN) break
        const name = entry.name
        if (!wantsDotfiles && name.startsWith('.')) continue
        if (filterLower && !name.toLowerCase().startsWith(filterLower)) continue
        const isDir = entry.isDirectory()
        matches.push({
          name,
          path: `${dirDisplay}${name}`,
          isDir,
        })
        if (matches.length >= MAX) break
      }
      // Sort: directories first (easier to keep tab-completing), then
      // alphabetical. Filter-matching entries are already prefix-sorted
      // by readdir() in many filesystems but not guaranteed.
      matches.sort((a, b) => {
        if (a.isDir !== b.isDir) return a.isDir ? -1 : 1
        return a.name.localeCompare(b.name)
      })
      return { ok: true, matches }
    } catch (err: any) {
      // ENOENT on the parent dir is the common case while the user
      // is mid-type — return empty matches rather than an error so the
      // popup just closes silently.
      if (err?.code === 'ENOENT' || err?.code === 'ENOTDIR') {
        return { ok: true, matches: [] }
      }
      return { ok: false, error: err?.message ?? String(err), matches: [] }
    }
  })
}

// Hidden flag for automated UI screenshot capture:
//   FREYJA_SCREENSHOT=/tmp/out.png electron .
// Launches the window, waits a bit, saves a PNG, quits.
const SCREENSHOT_PATH = process.env.FREYJA_SCREENSHOT || ''
const SCREENSHOT_DELAY_MS = Number(process.env.FREYJA_SCREENSHOT_DELAY || 5000)
const SCREENSHOT_BURST = process.env.FREYJA_SCREENSHOT_BURST === '1'

app.whenReady().then(async () => {
  desktopLog('app ready')
  installPermissionHandlers()
  handleWidgetScheme()
  handleMediaScheme()
  setupIpc()
  // This launch's key for the commands the gateway takes only from the app.
  try {
    initControlAuth()
  } catch (err) {
    desktopLog(`control key not written: ${String((err as Error)?.message ?? err)}`)
  }
  // Nothing that reads the sessions folder may run before createWindow:
  // the folder holds gigabytes, and this thread is also the one that shows
  // the window. A rename migration that parsed every session file here
  // held each launch for 16 s (8.7 GB of JSON on 2026-11-30) with no
  // window, and had nothing left to rename.
  //
  // Override the dock icon in dev runs (npm run dev) so developers see
  // the new topographic mark instead of Electron's default circle.
  // Packaged builds pick up icon.icns automatically via electron-builder,
  // so this is only necessary for unpacked / dev runs.
  if (process.platform === 'darwin' && !app.isPackaged && app.dock) {
    try {
      const dockIcon = nativeImage.createFromPath(
        path.resolve(ROOT, 'assets', 'icon.png'),
      )
      if (!dockIcon.isEmpty()) app.dock.setIcon(dockIcon)
    } catch (err) {
      console.warn('[main] failed to set dev dock icon:', err)
    }
  }
  // Start the capture proxy FIRST so we have the URL to thread into
  // the bridge spawn env. Failing to start the proxy is non-fatal —
  // the Python side will fall back to its native capture path.
  try {
    captureProxy = await startCaptureProxy()
    try {
      artifactServer = await startArtifactServer(os.homedir())
      console.log(`[artifactServer] listening at ${artifactServer.url}`)
    } catch (err) {
      // Previews fall back to file:// (static only) rather than breaking.
      console.warn('[artifactServer] failed to start', err)
      artifactServer = null
    }
  } catch (err) {
    console.warn('[main] capture proxy failed to start:', err)
  }
  try {
    inputProxy = await startInputProxy(HARNESS_ROOT)
  } catch (err) {
    console.warn('[main] input proxy failed to start:', err)
  }
  desktopLog('local servers up')
  initBridge()
  createWindow()
  try {
    const islandSettings = loadSettings().island
    ensureIsland(islandSettings?.enabled !== false, islandSettings?.notchWidth ?? null)
  } catch (err) {
    console.warn('[main] island failed to open:', err)
  }

  // Global emergency stop — works even when the app isn't focused.
  // Uses Electron's globalShortcut so the OS routes Cmd+Shift+Esc to us no
  // matter what the user is interacting with.
  try {
    globalShortcut.register('CommandOrControl+Shift+Escape', () => {
      console.warn('[main] Cmd+Shift+Esc pressed — firing emergency stop')
      bridge
        ?.sendCommand({ type: 'computer.emergency_stop', reason: 'global-cmd-shift-esc' })
        .catch(() => {})
    })
  } catch (err) {
    console.warn('[main] failed to register Cmd+Shift+Esc:', err)
  }
  // Cmd+Shift+K — open the computer-use hotkey overlay. We ship this as a
  // renderer-side event; the main window listens for it and shows the
  // overlay component.
  try {
    globalShortcut.register('CommandOrControl+Shift+K', () => {
      mainWindow?.webContents.send(IPC.bridgeEvent, {
        type: 'system_event',
        subtype: 'open_computer_hotkey',
        message: 'Open computer-use hotkey overlay',
      })
      mainWindow?.show()
      mainWindow?.focus()
    })
  } catch (err) {
    console.warn('[main] failed to register Cmd+Shift+K:', err)
  }
  // Voice toggle (Galdr) — registered unconditionally: the renderer's
  // voice-store decides whether voice is actually enabled/configured, so
  // main stays policy-free. If the window is hidden or minimized, surface
  // it first — the HUD is about to open and the mic-truth indicator must
  // be visible while the mic is live.
  //
  // The accelerator is a CHAIN, not a constant: ⌥Space was the original
  // pick but Raycast (and Alfred, and Spotlight replacements generally)
  // claim it, and whoever registers first wins — silently. We walk the
  // candidates until one registers, then tell the renderer which one
  // actually took, so every hint in the UI shows the truth instead of a
  // hardcoded lie. Override with FREYJA_VOICE_HOTKEY to pin your own.
  activeVoiceHotkey = registerVoiceHotkey(() => {
    if (!mainWindow) return
    if (mainWindow.isMinimized()) mainWindow.restore()
    if (!mainWindow.isVisible()) mainWindow.show()
    mainWindow.focus()
    mainWindow.webContents.send(IPC.voiceToggle)
  })
  announceVoiceHotkey()
  activeAppshotHotkey = registerAppshotHotkey(captureAppshotFromHotkey)
  announceAppshotHotkey()
  activeIslandHotkey = registerIslandHotkey()
  island?.setHotkey(hotkeyGlyphs(activeIslandHotkey))

  if (SCREENSHOT_PATH && mainWindow) {
    const w = mainWindow
    w.webContents.once('did-finish-load', async () => {
      try {
        // The URL was loaded with ?backdrop=1, so the faux desktop is
        // already painted behind the app for screenshot capture.

        if (SCREENSHOT_BURST) {
          setTimeout(() => {
            const prompt = process.env.FREYJA_SCREENSHOT_PROMPT ||
              'Map the architecture of this codebase. Show 3 tools I have access to as a markdown table with columns Name, Description, Tier. Then list 3 ways the harness could be extended. Be concise.'
            const js = `(() => {
              const store = window.__harnessStore?.getState?.();
              if (store && store.mode === 'live') {
                store.sendMessage(${JSON.stringify(prompt)});
              } else if (window.__harnessDemo) {
                window.__harnessDemo.burst();
              }
            })()`
            w.webContents.executeJavaScript(js, true).catch(() => {})
          }, 1500)
        }
        await new Promise((r) => setTimeout(r, SCREENSHOT_DELAY_MS))

        // For transparent glass windows, webContents.capturePage() composites
        // against black and the vibrancy material is lost. We use macOS
        // screencapture(1) against the live window id to get the real
        // composited pixels. We fall back to capturePage if screencapture
        // fails (e.g. missing screen recording permission).
        let captured = false
        if (process.platform === 'darwin') {
          try {
            const nativeId = String(w.getNativeWindowHandle().readUInt32LE(0))
            const { spawnSync } = await import('node:child_process')
            // Use the window id (not contentBounds) so we capture with all
            // the native shadow/rounded corners and transparency intact.
            const result = spawnSync(
              'screencapture',
              ['-x', '-o', '-t', 'png', `-l${nativeId}`, SCREENSHOT_PATH],
              { stdio: 'pipe' },
            )
            if (result.status === 0) {
              captured = true
              console.log(
                `[screenshot] saved ${SCREENSHOT_PATH} via screencapture (window ${nativeId})`,
              )
            } else {
              const stderr = result.stderr?.toString() || ''
              console.warn(`[screenshot] screencapture failed: ${stderr || result.status}`)
              if (/could not create image|not authorized|permission/i.test(stderr)) {
                console.warn(
                  '[screenshot] Electron needs Screen Recording permission to produce',
                )
                console.warn(
                  '[screenshot] real glass screenshots. Grant it in:',
                )
                console.warn(
                  '[screenshot]   System Settings > Privacy & Security > Screen Recording',
                )
                console.warn(
                  '[screenshot] then add the "Electron" / "Freyja" app and relaunch.',
                )
                console.warn(
                  '[screenshot] Falling back to capturePage (composited against black).',
                )
              }
            }
          } catch (err) {
            console.warn('[screenshot] screencapture error:', err)
          }
        }
        if (!captured) {
          const img = await w.webContents.capturePage()
          const fs = await import('node:fs')
          fs.writeFileSync(SCREENSHOT_PATH, img.toPNG())
          console.log(`[screenshot] saved ${SCREENSHOT_PATH} via capturePage (transparent>black)`)
        }
      } catch (err) {
        console.error('[screenshot] failed:', err)
      } finally {
        app.quit()
      }
    })
  }

  app.on('activate', () => {
    // The island is a window too, so count the main window itself.
    if (!mainWindow) {
      createWindow()
      return
    }
    // A Dock click, or `open` on the running app, lands here. A window
    // that is hidden or minimized comes back; before, this did nothing,
    // so an app whose window never showed could not be reached at all.
    if (mainWindow.isMinimized()) mainWindow.restore()
    if (!mainWindow.isVisible()) {
      mainWindow.show()
      desktopLog('window shown (app activated)')
    }
  })
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})

// Release ⌥Space back to the OS as early as possible in teardown —
// before-quit's unregisterAll also covers it, but will-quit fires on
// every quit path (incl. autoUpdater-style relaunches that skip
// before-quit handlers' window closing).
let persistenceFlushedForQuit = false
app.on('will-quit', (event) => {
  try {
    if (activeVoiceHotkey) globalShortcut.unregister(activeVoiceHotkey)
    if (activeAppshotHotkey) globalShortcut.unregister(activeAppshotHotkey)
    if (activeIslandHotkey) globalShortcut.unregister(activeIslandHotkey)
  } catch {}
  // Session saves are written off-thread; the last ones (the renderer
  // flushes its pending saves as the window goes away) may still be in
  // flight. Hold the quit until they land, briefly, so a quit right after
  // a turn doesn't leave the older file on disk.
  if (!persistenceFlushedForQuit && hasPendingPersistenceWrites()) {
    persistenceFlushedForQuit = true
    event.preventDefault()
    void flushPersistenceWrites(3000).finally(() => app.exit(0))
  }
})

app.on('before-quit', () => {
  desktopLog('quitting')
  dropControlAuth()
  try {
    globalShortcut.unregisterAll()
  } catch {}
  island?.close()
  island = null
  gatewayLogTailer?.stop()
  schedulerDaemonLogTailer?.stop()
  bridge?.stop().catch(() => {})
  captureProxy?.close()
  artifactServer?.close()
  inputProxy?.close()
})
