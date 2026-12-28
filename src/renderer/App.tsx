import { useCallback, useEffect, useRef, useState } from 'react'
import { unstable_batchedUpdates } from 'react-dom'
import { useHarness } from './state/store'
import { isSchedulerEvent, useSchedulerStore } from './state/scheduler-store'
import { bindVoiceBridge, useVoiceStore } from './state/voice-store'
import { startIslandFeed } from './lib/islandFeed'
import { TitleBar } from './components/TitleBar'
import { Sidebar } from './components/Sidebar'
import { SessionPanes } from './components/SessionPanes'
import { InputDock } from './components/InputDock'
import { ActivityPanel } from './components/ActivityPanel'
import { CommandPalette } from './components/CommandPalette'
import { SubagentDetail } from './components/SubagentDetail'
import { Toast } from './components/Toast'
import { DebugDrawer } from './components/DebugDrawer'
import { ModelPicker } from './components/ModelPicker'
import { PermissionPrompt } from './components/PermissionPrompt'
import { McpElicitationPrompt } from './components/mcp/McpElicitationPrompt'
import { McpOAuthNotices } from './components/mcp/McpOAuthNotice'
import { SkillToast } from './components/SkillToast'
import { SettingsModal } from './components/SettingsModal'
import { EmergencyPanic } from './components/EmergencyPanic'
import { ComputerPermissionWizard } from './components/ComputerPermissionWizard'
import { ComputerHotkeyOverlay } from './components/ComputerHotkeyOverlay'
import { MissionDashboard } from './components/MissionDashboard'
import { ScheduledJobsDashboard } from './components/ScheduledJobsDashboard'
import { SlackSetupWizard } from './components/SlackSetupWizard'
import { MetricsDashboard } from './components/MetricsDashboard'
import { ArtifactsBrowser } from './components/ArtifactsBrowser'
import { MorningRoom } from './components/MorningRoom'
import { RecallPanel } from './components/RecallPanel'
import { SplashScreen } from './components/SplashScreen'
import { IdleSleep } from './components/IdleSleep'
import { QuickSwitcher } from './components/QuickSwitcher'
import { VoiceHUD } from './components/voice/VoiceHUD'
import { startInRendererDemo } from './lib/inRendererDemo'
import { getEffectiveTheme, oppositeTheme, useEffectiveTheme } from './lib/theme'
import { extractConversationSummary } from './lib/conversationSummary'
import {
  batchStoreUpdates,
  flushScheduledPersists,
  forkSliceForBranch,
  schedulePersistIndex,
  schedulePersistSession,
} from './state/store'

function runPostEventEffects(event: any, api: any) {
  // Coalesced (see schedulePersistSession): a swarm spawns and finishes
  // sub-agents in bursts, and each of these used to re-save the parent
  // and the whole index on the spot.
  if (event?.type === 'session_spawned') {
    schedulePersistSession(event.parentSessionId as string | undefined)
    schedulePersistSession(event.sessionId as string | undefined)
    schedulePersistIndex()
  }
  if (event?.type === 'turn_complete' || event?.type === 'turn_failed' || event?.type === 'session_completed') {
    const state = useHarness.getState()
    schedulePersistSession((event.sessionId as string | undefined) || state.activeSessionId)
    schedulePersistIndex()
  }
  // A child's terminal state reaches the record in its parent's slice
  // with this update, which the bridge sends just AFTER the child's
  // `session_completed` — save the parent, or its file keeps the record
  // `running` until the parent's next turn (forever, if the app dies
  // first). Coalesced like the rest: a swarm finishing is a burst of
  // these, and the save reads the parent's state when it fires.
  if (
    event?.type === 'subagent_update' &&
    ['done', 'failed', 'cancelled'].includes(event.patch?.state)
  ) {
    const state = useHarness.getState()
    schedulePersistSession((event.sessionId as string | undefined) || state.activeSessionId)
  }
  // A fork just landed. The reducer already seeded an archive slice for
  // every clone it had source state for; write those to disk, fill in
  // any child whose source wasn't in memory from its persisted file,
  // update the index, and only THEN switch — so the switch never has to
  // fall back to a text-only synthesis from the cloned transcript.
  if (event?.type === 'session_branched') {
    const remap = (event.idRemap || {}) as Record<string, string>
    const newSessionId = event.newSessionId as string
    void (async () => {
      const state = useHarness.getState()
      for (const [oldId, newId] of Object.entries(remap)) {
        try {
          if (!useHarness.getState().sessionArchive[newId]) {
            const loaded = await state.loadPersistedSessionIntoArchive(oldId)
            const src = useHarness.getState().sessionArchive[oldId]
            if (loaded && src) {
              const seeded = forkSliceForBranch(src, remap, null)
              useHarness.setState((prev) => ({
                sessionArchive: { ...prev.sessionArchive, [newId]: seeded },
              }))
            }
          }
          await state.persistSession(newId)
        } catch {
          /* best effort — the transcript on disk still makes it resumable */
        }
      }
      try {
        await state.persistSessionIndex()
      } catch {
        /* ignore */
      }
      try {
        await useHarness.getState().switchSession(newSessionId)
      } catch {
        /* switchSession reports its own toast */
      }
    })()
  }
  // Auto-rename from the bridge needs to land on disk — without
  // persistence the new title vanishes on next app start. The reducer
  // already updated the in-memory list; mirror that to disk here.
  if (event?.type === 'session_renamed') {
    const sid = event.sessionId as string | undefined
    if (sid) {
      schedulePersistSession(sid)
      schedulePersistIndex()
    }
  }
  // Legacy fallback: bridge couldn't find a transcript file for a
  // persisted session. If we have UI messages for it, extract a text
  // summary and send it so the model has context.
  if (
    event?.type === 'system_event' &&
    event?.subtype === 'transcript_not_found'
  ) {
    const sid = event.sessionId as string | undefined
    const state = useHarness.getState()
    if (sid && sid === state.activeSessionId && state.messages.length > 0) {
      const summary = extractConversationSummary(state.messages, state.toolCalls)
      if (summary) {
        api?.sendCommand?.({
          type: 'restore_context',
          sessionId: sid,
          summary,
        })
      }
    }
  }
}

const OPEN_CHAT_KEY = 'freyja.openChat'

/** After the page reloads (it crashed, or ⌘R), open the chat it was showing.
 *  sessionStorage ends with the window, so a new launch starts fresh. A chat
 *  is noted once it has been open for a while: one that crashes the page as
 *  it opens is not opened again. */
async function reopenChat(): Promise<void> {
  const id = sessionStorage.getItem(OPEN_CHAT_KEY)
  sessionStorage.removeItem(OPEN_CHAT_KEY)
  let timer: ReturnType<typeof setTimeout> | undefined
  const note = () => {
    clearTimeout(timer)
    timer = setTimeout(
      () => sessionStorage.setItem(OPEN_CHAT_KEY, useHarness.getState().activeSessionId),
      5000,
    )
  }
  useHarness.subscribe((state, prev) => {
    if (state.activeSessionId !== prev.activeSessionId) note()
  })
  note()
  const { sessions, activeSessionId, switchSession } = useHarness.getState()
  if (id && id !== activeSessionId && sessions.some((s) => s.id === id)) await switchSession(id)
}

export function App() {
  const toggleCommandPalette = useHarness((s) => s.toggleCommandPalette)
  const commandPaletteOpen = useHarness((s) => s.commandPaletteOpen)
  const missionDashboardOpen = useHarness((s) => s.missionDashboardOpen)
  const toggleArtifactsBrowser = useHarness((s) => s.toggleArtifactsBrowser)
  const morningRoomOpen = useHarness((s) => s.morningRoomOpen)
  const toggleMissionDashboard = useHarness((s) => s.toggleMissionDashboard)
  const recallDrawer = useHarness((s) => s.recallDrawer)
  const closeRecallDrawer = useHarness((s) => s.closeRecallDrawer)
  const recallSessionId = useHarness((s) => s.activeSessionId)
  const slackSetupOpen = useHarness((s) => s.slackSetupOpen)
  const toggleSlackSetup = useHarness((s) => s.toggleSlackSetup)
  const activeSubagentId = useHarness((s) => s.activeSubagentId)
  const openSubagent = useHarness((s) => s.openSubagent)
  const isStreaming = useHarness((s) => s.isStreaming)
  const cancelTurn = useHarness((s) => s.cancelTurn)
  const newSession = useHarness((s) => s.newSession)
  const toggleDebug = useHarness((s) => s.toggleDebug)
  const debugOpen = useHarness((s) => s.debugOpen)
  const modelPickerOpen = useHarness((s) => s.modelPickerOpen)
  const toggleModelPicker = useHarness((s) => s.toggleModelPicker)
  const settingsOpen = useHarness((s) => s.settingsOpen)
  const toggleSettings = useHarness((s) => s.toggleSettings)
  const hydrateSettings = useHarness((s) => s.hydrateSettings)
  const schedulerOpen = useSchedulerStore((s) => s.showDashboard)
  const openScheduler = useSchedulerStore((s) => s.openDashboard)
  const closeScheduler = useSchedulerStore((s) => s.closeDashboard)
  const sidebarCollapsed = useHarness((s) => s.sidebarCollapsed)
  const activityPanelCollapsed = useHarness((s) => s.activityPanelCollapsed)
  const focusMode = useHarness((s) => s.focusMode)
  const splitView = useHarness((s) => {
    const panes = s.sessionPanes
    if (panes.length > 1) return true
    if (panes.length === 1 && panes[0].sessionId !== s.activeSessionId) return true
    return false
  })
  const bridgeApiRef = useRef<any>(null)
  const eventQueueRef = useRef<any[]>([])
  const rafRef = useRef<number | null>(null)
  // Boot splash plays once per process lifetime — App only mounts once,
  // so this state survives reloads of the underlying session but is
  // re-evaluated on every cold launch.
  const [splashShowing, setSplashShowing] = useState(true)

  const flushBridgeEvents = useCallback(() => {
    rafRef.current = null
    const events = eventQueueRef.current
    if (events.length === 0) return
    eventQueueRef.current = []
    // One store notification for the whole frame's events — see
    // batchStoreUpdates. Without it every event re-ran every selector.
    unstable_batchedUpdates(() => batchStoreUpdates(() => {
      for (const event of events) {
        useHarness.getState().handleEvent(event)
        // Mirror scheduler-targeted events into the scheduler store
        // so the dashboard updates without going through the main
        // harness store (which has no scheduler awareness).
        if (isSchedulerEvent(event)) {
          // Lazy import — scheduler-store is small but the App.tsx
          // import graph already has a lot of weight; this defers
          // the cost to the first scheduler event. Includes both the
          // response envelope and the push lifecycle events
          // (scheduler_run_* / scheduler_job_*, and a run's system
          // events) so the dashboard stays live without polling.
          import('./state/scheduler-store').then(({ useSchedulerStore }) => {
            useSchedulerStore.getState().handleEvent(event)
          }).catch(() => {})
        }
        // Mirror voice_* events into the voice store — same pattern as
        // the scheduler mirroring above, but synchronous: the store is
        // already statically imported for the Esc-priority handler and
        // the ⌥Space toggle, so there's no lazy-load win to be had.
        if (typeof event?.type === 'string' && event.type.startsWith('voice_')) {
          useVoiceStore.getState().handleEvent(event)
        }
      }
    }))
    for (const event of events) {
      runPostEventEffects(event, bridgeApiRef.current)
    }
  }, [])

  const enqueueBridgeEvent = useCallback(
    (event: any) => {
      eventQueueRef.current.push(event)
      const flushNow =
        event?.type === 'turn_complete' ||
        event?.type === 'turn_failed' ||
        event?.type === 'session_completed' ||
        event?.type === 'permission_request' ||
        event?.type === 'emergency_stop'
      if (flushNow) {
        if (rafRef.current != null) cancelAnimationFrame(rafRef.current)
        flushBridgeEvents()
        return
      }
      if (rafRef.current != null) return
      rafRef.current = requestAnimationFrame(flushBridgeEvents)
    },
    [flushBridgeEvents],
  )

  // Keep header bars a constant distance from the macOS traffic lights at any
  // zoom. The native buttons sit at a fixed device-point position and DON'T
  // zoom, but our CSS left-inset does — so on ⌘-/⌘+ the logo (and the swarm /
  // artifact / brief headers) drift toward/away from them. Counter-scale the
  // inset by the zoom factor (exposed as the `--titlebar-inset` CSS var that
  // every header bar consumes) so its rendered size stays put. Lives here at
  // the root so it tracks zoom regardless of which top-level view is mounted.
  // A `resize` fires on every zoom change (zoom alters the CSS-px viewport).
  useEffect(() => {
    const BASE_INSET = 82
    // Traffic lights render at native y:16 with ~14px buttons, so their
    // centerline sits ≈23 native px down — a 46px bar at zoom 1. Counter-
    // scale the bar height alongside the inset: at zoom-out the CSS bar
    // would otherwise shrink on screen while the buttons stay put, leaving
    // them hanging below the header row (and at heavy zoom-out, overlapping
    // the content underneath).
    const BASE_HEIGHT = 46
    const apply = () => {
      const api = (window as { harness?: { getZoomFactor?: () => number } }).harness
      const z = typeof api?.getZoomFactor === 'function' ? api.getZoomFactor() : 1
      const zoom = Number.isFinite(z) && z > 0 ? z : 1
      const root = document.documentElement.style
      root.setProperty('--titlebar-inset', `${BASE_INSET / zoom}px`)
      root.setProperty('--titlebar-height', `${BASE_HEIGHT / zoom}px`)
    }
    apply()
    window.addEventListener('resize', apply)
    return () => window.removeEventListener('resize', apply)
  }, [])

  useEffect(() => {
    const api = (window as any).harness
    bridgeApiRef.current = api
    if (api) {
      const unsub = api.onEvent((event: any) => {
        enqueueBridgeEvent(event)
      })
      // Saves are coalesced by a second or so; don't strand one on reload
      // or quit. The IPC request leaves synchronously, so it goes out
      // before the page does.
      window.addEventListener('pagehide', flushScheduledPersists)
      api.getMode().then((mode: string) => {
        // After a reload main has already repeated the bridge's own.
        if (useHarness.getState().ready) return
        useHarness.getState().handleEvent({
          type: 'ready',
          sessionId: 'session-local',
          mode: mode as any,
          capabilities: {},
        })
      })
      // Hydrate persisted sessions into the sidebar.
      useHarness
        .getState()
        .hydrateFromDisk()
        .then(() => {
          reopenChat().catch(() => {})
          return useHarness.getState().persistSessionIndex()
        })
        .catch(() => {})
      // Load settings from disk and push the permission policy to the bridge.
      hydrateSettings().catch(() => {})

      // Bind the scheduler IPC client to the bridge so the dashboard
      // can call listJobs / createJob / etc. The preload exposes
      // `sendCommand` (not `send`), and we await it so failures
      // propagate cleanly. Then do a one-time hydration of jobs,
      // recent runs, metrics, and daemon status so the dashboard
      // opens with content already populated.
      import('./state/scheduler-store').then(({ bindSchedulerBridge, schedulerApi }) => {
        bindSchedulerBridge({
          send: (cmd: any) => {
            // Best-effort fire-and-forget — sendCommand returns a
            // promise we don't await here; the bridge's response
            // arrives via onEvent as scheduler_response.
            try { api.sendCommand?.(cmd) } catch { /* ignore */ }
          },
        })
        schedulerApi.listJobs().catch(() => {})
        schedulerApi.recentRuns(50).catch(() => {})
        schedulerApi.metrics().catch(() => {})
        schedulerApi.daemonStatus().catch(() => {})
      }).catch(() => {})

      // Voice (Galdr) wiring — same fire-and-forget send contract as
      // the scheduler binding; replies come back through onEvent as
      // voice_* events and are mirrored in flushBridgeEvents. hydrate()
      // pulls config + recent receipts so the title-bar sigil and the
      // activity-panel section are populated on boot. ⌥Space arrives
      // from the main process globalShortcut via the voice:toggle IPC.
      bindVoiceBridge({
        send: (cmd: any) => {
          try { api.sendCommand?.(cmd) } catch { /* ignore */ }
        },
      })
      useVoiceStore.getState().hydrate()
      // The island (the notch mini view) sees a digest of this store and
      // sends its actions back here; see lib/islandFeed.ts.
      const stopIslandFeed = startIslandFeed(api)
      const unsubVoiceToggle =
        typeof api.onVoiceToggle === 'function'
          ? api.onVoiceToggle(() => useVoiceStore.getState().toggleVoice())
          : undefined

      // Morning Room landing policy: open automatically on the FIRST
      // launch of a day. If today's edition exists we land on it; if it's
      // MISSING (e.g. the 6am fire slept through), we still open so the
      // room can surface its ask-first recovery prompt ("generate today's?")
      // — the briefing is never generated without an explicit click.
      // localStorage tracks the last auto-open date so subsequent launches
      // the same day land in the normal shell (⌘⇧B reopens it).
      ;(async () => {
        try {
          const res = await api.getBriefing?.()
          // Local calendar date — the briefer writes its date dir with
          // `date +%F` (local), and toISOString() is UTC, which is the
          // wrong day every morning east of Greenwich / evening west.
          const { localToday } = await import('./components/MorningRoom')
          const today = localToday()
          const seenKey = 'freyja.morningRoom.lastAutoOpen'
          const firstLaunchToday = localStorage.getItem(seenKey) !== today
          const hasTodayEdition = res?.json && res?.date === today
          // A briefer job means recovery is possible even with no edition.
          const canRecover = !!res?.brieferJobId
          if (firstLaunchToday && (hasTodayEdition || canRecover)) {
            localStorage.setItem(seenKey, today)
            useHarness.getState().toggleMorningRoom(true)
          }
        } catch {
          /* no briefing surface available — land in the shell as usual */
        }
      })()

      // Auto-refresh the session list so gateway-created sessions
      // (Slack DMs, etc.) appear in the sidebar without requiring an
      // app restart. The gateway daemon is a separate process — when
      // it writes a new transcript to ~/.freyja/sessions/, the
      // renderer has no way to know without re-querying. Two
      // triggers:
      //
      //   · window focus — instant refresh when the operator clicks
      //     back into Freyja (most likely moment to look at the
      //     sidebar; refresh cost is one IPC call)
      //   · 30s background poll — covers the "I'm staring at the
      //     sidebar live, waiting for a new Slack session to land"
      //     case. hydrateFromDisk is idempotent + dedupes by id, so
      //     the cost is mostly the IPC round-trip on a quiet system.
      const refresh = () => {
        useHarness.getState().hydrateFromDisk().catch(() => {})
      }
      const focusHandler = () => refresh()
      window.addEventListener('focus', focusHandler)
      const pollTimer = setInterval(refresh, 30_000)

      return () => {
        unsub()
        window.removeEventListener('pagehide', flushScheduledPersists)
        unsubVoiceToggle?.()
        stopIslandFeed()
        window.removeEventListener('focus', focusHandler)
        clearInterval(pollTimer)
        if (rafRef.current != null) cancelAnimationFrame(rafRef.current)
        flushBridgeEvents()
        bridgeApiRef.current = null
      }
    }
    // No Electron bridge — run a pure-renderer demo so the UI can be reviewed
    // in a regular browser or when loaded as a plain HTML file.
    const driver = startInRendererDemo((ev) => enqueueBridgeEvent(ev))
    ;(window as any).__harnessDemo = driver
    // Seed a representative voice config through the normal event path
    // so the settings voice group and title-bar sigil are reviewable in
    // demo mode too ("every surface is live"). Real config only ever
    // arrives from the bridge as a voice_config event.
    useVoiceStore.getState().handleEvent({
      type: 'voice_config',
      config: {
        enabled: true,
        model: 'gpt-live-1.2',
        voice: 'marin',
        vadMode: 'semantic_vad',
        idleTimeoutSec: 25,
        proactiveVoice: false,
        quietHours: { start: 22, end: 8 },
        liveBackend: 'gpt-6.2-sol',
        available: {
          models: ['gpt-live-1.2', 'gpt-live-1.1', 'gpt-realtime-2.1-mini', 'gpt-realtime-2.1'],
          voices: ['marin', 'cedar', 'alloy', 'echo'],
          backends: ['gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6-luna', 'gpt-6-astra'],
        },
        hasApiKey: true,
        spotifySearch: false,
      },
    })
    return () => {
      driver.stop()
      if (rafRef.current != null) cancelAnimationFrame(rafRef.current)
      flushBridgeEvents()
    }
  }, [enqueueBridgeEvent, flushBridgeEvents, hydrateSettings])

  // Screenshot / design-review rig: ?voicedemo=1 opens the voice HUD on
  // boot; voice-store detects the flag and runs the scripted demo walk
  // instead of a real engine session. Ran-once ref + active check keep
  // this idempotent under StrictMode's dev-mode double effect run —
  // a bare toggleVoice() would open the demo and instantly close it.
  const voiceDemoBootedRef = useRef(false)
  useEffect(() => {
    if (voiceDemoBootedRef.current) return
    voiceDemoBootedRef.current = true
    if (new URLSearchParams(window.location.search).get('voicedemo') === '1') {
      const voice = useVoiceStore.getState()
      if (!voice.active) voice.toggleVoice()
    }
  }, [])

  // Triple-Esc detection state. Resets after 1 second of inactivity.
  const escTimesRef = useRef<number[]>([])

  // Ctrl+Tab quick switcher state. `null` means closed; otherwise we
  // hold a frozen candidate list (computed at open time so the order
  // doesn't shift mid-cycle as background sessions finish streaming)
  // plus the current selection index. Local state (not store) so the
  // keydown capture handler can mutate it cheaply without bouncing
  // through a reducer for every Tab press.
  const [quickSwitcher, setQuickSwitcher] = useState<{
    candidates: string[]
    selected: number
  } | null>(null)

  const buildSwitcherCandidates = useCallback((): string[] => {
    const state = useHarness.getState()
    const active = state.activeSessionId
    const sessionById = new Map(state.sessions.map((s) => [s.id, s]))

    // MRU sessions the operator actually visited, in recency order,
    // leaving out anything that no longer exists (deleted / unloaded).
    const mru = state.sessionMRU.filter((id) => id !== active && sessionById.has(id))

    // Currently-streaming sessions (excluding active), most recently
    // updated first. These are "wants your attention now."
    const streaming = state.sessions
      .filter(
        (s) =>
          s.id !== active &&
          !!state.sessionArchive[s.id]?.isStreaming,
      )
      .sort((a, b) => b.updatedAt - a.updatedAt)
      .map((s) => s.id)

    // The rest of the sessions, most recently active first, so a
    // fresh-launch operator (empty MRU) still gets a useful switcher
    // rather than an empty one.
    const others = state.sessions
      .slice()
      .sort((a, b) => b.updatedAt - a.updatedAt)
      .map((s) => s.id)

    // The previous session comes first, so one Ctrl+Tab goes back to it
    // even while other sessions stream in the background. Then the
    // streaming sessions, the rest of the MRU and the others.
    const seen = new Set<string>([active])
    const out: string[] = []
    for (const id of [...mru.slice(0, 1), ...streaming, ...mru, ...others]) {
      if (seen.has(id)) continue
      seen.add(id)
      out.push(id)
    }
    return out.slice(0, 10)
  }, [])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      // Ctrl+Tab opens / advances; Ctrl+Shift+Tab reverses. We keep
      // Ctrl as the modifier on macOS too — Cmd+Tab is the OS app
      // switcher and never reaches the renderer anyway.
      if (e.ctrlKey && e.key === 'Tab') {
        e.preventDefault()
        e.stopPropagation()
        setQuickSwitcher((prev) => {
          if (!prev) {
            const candidates = buildSwitcherCandidates()
            if (candidates.length === 0) return null
            // First Tab while holding Ctrl lands on index 0 — the
            // previously-active session if MRU has any entries, else
            // the most-recently-streaming session. Mirrors browser /
            // IDE Tab-switch muscle memory.
            return { candidates, selected: 0 }
          }
          const step = e.shiftKey ? -1 : 1
          const n = prev.candidates.length
          const next = ((prev.selected + step) % n + n) % n
          return { ...prev, selected: next }
        })
        return
      }
      // Esc while the switcher is open → cancel without switching.
      // Must run before the existing Esc handler so panel-dismiss
      // logic doesn't fire underneath the overlay.
      if (e.key === 'Escape' && quickSwitcher) {
        e.preventDefault()
        e.stopPropagation()
        setQuickSwitcher(null)
        return
      }
    }
    const onKeyUp = (e: KeyboardEvent) => {
      // Releasing Ctrl commits the selection. We tolerate the user
      // releasing Ctrl mid-flight (e.g. cramped-hand reshuffle) by
      // only committing when the switcher is actually open.
      if (e.key !== 'Control') return
      setQuickSwitcher((prev) => {
        if (!prev) return null
        const target = prev.candidates[prev.selected]
        if (target) {
          useHarness
            .getState()
            .openSessionPane(target, 'replace')
            .catch(() => {})
        }
        return null
      })
    }
    // Capture phase so we intercept Tab before any focused input
    // consumes it as a focus-shift key.
    window.addEventListener('keydown', onKeyDown, true)
    window.addEventListener('keyup', onKeyUp, true)
    // If the user alt-tabs the OS while holding Ctrl, the keyup
    // never fires for the renderer. Treat a blur as "Ctrl released" so
    // the overlay doesn't strand open.
    const onBlur = () => setQuickSwitcher(null)
    window.addEventListener('blur', onBlur)
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      window.removeEventListener('keyup', onKeyUp, true)
      window.removeEventListener('blur', onBlur)
    }
  }, [buildSwitcherCandidates, quickSwitcher])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const isMac = navigator.platform.toLowerCase().includes('mac')
      const mod = isMac ? e.metaKey : e.ctrlKey

      // ⌘⇧Esc — instant emergency stop (no modifier-less escape conflict).
      if (mod && e.shiftKey && e.key === 'Escape') {
        e.preventDefault()
        useHarness.getState().emergencyStopComputer('cmd-shift-esc')
        return
      }

      // Triple-Esc inside 1s — also emergency stop. This is the
      // "muscle memory" version; the user mashes Esc when they want
      // the agent to stop touching their computer.
      if (e.key === 'Escape') {
        const now = Date.now()
        const recent = escTimesRef.current.filter((t) => now - t < 1000)
        recent.push(now)
        escTimesRef.current = recent
        if (recent.length >= 3) {
          escTimesRef.current = []
          const hasActive = Object.values(
            useHarness.getState().computerSessions,
          ).some((s) => s.status === 'running')
          if (hasActive) {
            e.preventDefault()
            useHarness.getState().emergencyStopComputer('triple-esc')
            return
          }
        }
      }

      if (mod && e.key === 'k') {
        e.preventDefault()
        toggleCommandPalette()
        return
      }
      if (mod && e.shiftKey && (e.key === 'm' || e.key === 'M')) {
        e.preventDefault()
        toggleMissionDashboard()
        return
      }
      // ⌘⇧A — Artifacts: every file every session ever produced.
      if (mod && e.shiftKey && (e.key === 'a' || e.key === 'A')) {
        e.preventDefault()
        toggleArtifactsBrowser()
        return
      }
      // ⌘⇧S — open the scheduled jobs modal (idempotent — second press
      // is a no-op so users can mash it without flicker; Esc closes).
      if (mod && e.shiftKey && (e.key === 's' || e.key === 'S')) {
        e.preventDefault()
        if (schedulerOpen) closeScheduler()
        else openScheduler()
        return
      }
      // ⌘⇧B — Morning Room (the daily briefing landing view).
      if (mod && e.shiftKey && (e.key === 'b' || e.key === 'B')) {
        e.preventDefault()
        useHarness.getState().toggleMorningRoom()
        return
      }
      // ⌘⇧L — flip the shell between dark and light. Pins the opposite
      // of what is on screen; Settings → appearance restores `system`.
      if (mod && e.shiftKey && (e.key === 'l' || e.key === 'L')) {
        e.preventDefault()
        void useHarness.getState().setAppearanceTheme(oppositeTheme(getEffectiveTheme()))
        return
      }
      if (mod && e.key === 'b') {
        // ⌘B: child session → back to parent. At the top-level session
        // this is a no-op (we used to fire a demo "burst" message here,
        // but that auto-sent a full prompt to the live model which
        // conflicted with the core "go to parent" semantics).
        e.preventDefault()
        const state = useHarness.getState()
        const active = state.sessions.find((s) => s.id === state.activeSessionId)
        if (active?.parentSessionId) {
          state.switchToParent()
        }
        return
      }
      if (mod && e.key === 'n') {
        e.preventDefault()
        newSession()
        return
      }
      if (mod && e.key === 'd') {
        e.preventDefault()
        toggleDebug()
        return
      }
      if (mod && e.key === ',') {
        e.preventDefault()
        toggleSettings()
        return
      }
      if (mod && e.key === 'o') {
        e.preventDefault()
        toggleMissionDashboard(true, 'overview')
        return
      }
      if (mod && e.key === '[') {
        e.preventDefault()
        useHarness.getState().toggleSidebar()
        return
      }
      if (mod && e.key === ']') {
        e.preventDefault()
        useHarness.getState().toggleActivityPanel()
        return
      }
      if (mod && e.key === '\\') {
        // ⌘\ toggles FOCUS MODE — hide BOTH side panels for maximum
        // conversation real estate. Second press restores both.
        // Delegated to the store so the "one panel open + one
        // closed" state is handled deterministically (previously
        // this was a no-op in that mixed state).
        e.preventDefault()
        useHarness.getState().toggleFocusMode()
        return
      }
      // ⌘Esc cancels the current turn. We intentionally do NOT bind
      // BARE Escape to cancel anymore: when the agent uses
      // `press_key("escape")` as a diagnostic keystroke, macOS
      // routes the injected Esc back into this very window, which
      // would call cancelTurn() here — a self-cancel loop that
      // can deadlock the in-flight tool call. Requiring ⌘ means the
      // agent's plain Escape presses don't accidentally kill its own
      // turn. Users still have ⌘Esc, ⌘⇧Esc (global), triple-Esc
      // (still handled above), and the floating panic button.
      if (mod && e.key === 'Escape') {
        if (isStreaming) {
          e.preventDefault()
          cancelTurn()
          return
        }
      }
      if (e.key === 'Escape') {
        // An Escape the find bar, a menu, the inline editor or a composer
        // popup already used is done. Without this one press closed the
        // find bar and also ended the voice session or closed a drawer.
        if (e.defaultPrevented) return
        // Voice HUD has Esc priority — one press ends the exchange (or
        // dismisses a mint-error capsule) before any dialog handling
        // below runs. Read via getState() so the handler doesn't churn
        // on every voice event. The HUD's inline floor-command input
        // stops propagation of its own Esc, so it never reaches here.
        // SettingsModal / PermissionPrompt register their OWN window
        // Esc listeners that fire no matter what we do — while either
        // is up, let it own the keypress so one Esc doesn't both
        // dismiss the modal and kill the voice session.
        // Skipped while a computer-use session is running: the agent's
        // press_key("escape") is routed back into this very window by
        // macOS (the same self-interference that forced cancelTurn onto
        // ⌘Esc above), and an injected Esc must not kill a live voice
        // exchange. The operator still has ⌥Space, the sigil, and the
        // HUD itself to end the session while the agent works.
        const voice = useVoiceStore.getState()
        const computerActive = Object.values(
          useHarness.getState().computerSessions,
        ).some((s) => s.status === 'running')
        if (
          voice.hudOpen &&
          !computerActive &&
          !settingsOpen &&
          useHarness.getState().permissionQueue.length === 0
        ) {
          e.preventDefault()
          voice.endVoice('esc')
          return
        }
        // Dialog dismissal — these are fine to handle on bare Esc
        // because they're no-ops when no dialog is open, and the
        // agent's injected Esc won't match any of these conditions.
        if (settingsOpen) toggleSettings(false)
        else if (modelPickerOpen) toggleModelPicker(false)
        else if (schedulerOpen) closeScheduler()
        else if (missionDashboardOpen) toggleMissionDashboard(false)
        else if (commandPaletteOpen) toggleCommandPalette(false)
        else if (useHarness.getState().morningRoomOpen) useHarness.getState().toggleMorningRoom(false)
        else if (debugOpen) toggleDebug(false)
        else if (activeSubagentId) openSubagent(null)
        return
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [
    toggleCommandPalette,
    commandPaletteOpen,
    missionDashboardOpen,
    toggleMissionDashboard,
    toggleArtifactsBrowser,
    activeSubagentId,
    openSubagent,
    isStreaming,
    cancelTurn,
    newSession,
    toggleDebug,
    debugOpen,
    modelPickerOpen,
    toggleModelPicker,
    settingsOpen,
    toggleSettings,
    hydrateSettings,
    schedulerOpen,
    openScheduler,
    closeScheduler,
  ])

  // Opt-in faux backdrop so headless screenshots can showcase the glass
  // effect. The real app stays fully transparent so vibrancy works against
  // whatever the user has behind it.
  const showBackdrop =
    typeof window !== 'undefined' &&
    (new URLSearchParams(window.location.search).get('backdrop') === '1' ||
      (window as any).__SCREENSHOT_BACKDROP__ === true)

  return (
    <div className="relative flex h-full w-full flex-col text-fg-0">
      {showBackdrop && <FauxBackdrop />}
      {splashShowing && <SplashScreen onComplete={() => setSplashShowing(false)} />}
      <div className="app-tint relative flex h-full w-full flex-col">
        <TitleBar />
        <div className={`flex min-h-0 flex-1 gap-2 px-2 pb-3 ${focusMode ? 'pt-2' : 'pt-4'}`}>
          {!sidebarCollapsed && <Sidebar />}
          <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
            <SessionPanes />
            {!splitView && <InputDock />}
          </main>
          {!activityPanelCollapsed && <ActivityPanel />}
        </div>
        {quickSwitcher && (
          <QuickSwitcher
            candidateIds={quickSwitcher.candidates}
            selectedIndex={quickSwitcher.selected}
          />
        )}
        {commandPaletteOpen && <CommandPalette />}
        {missionDashboardOpen && <MissionDashboard />}
        {schedulerOpen && <ScheduledJobsDashboard />}
        {morningRoomOpen && <MorningRoom />}
        <SlackSetupWizard
          open={slackSetupOpen}
          onClose={() => toggleSlackSetup(false)}
        />
        <MetricsDashboard />
        {/* Always mounted so useEscapeClose registers its capture-phase
            listener before the ancestor handlers — see the hook's doc. It
            self-gates on `artifactsBrowserOpen`. */}
        <ArtifactsBrowser />
        <RecallPanel
          open={recallDrawer.open}
          onClose={closeRecallDrawer}
          sessionId={recallSessionId}
          initialQuery={recallDrawer.query}
        />

        {activeSubagentId && <SubagentDetail id={activeSubagentId} />}
        {modelPickerOpen && <ModelPicker />}
        <SettingsModal />
        {/* Voice capsule — z-40, above the shell, below PermissionPrompt. */}
        <VoiceHUD />
        {/* MCP elicitation sits one layer under PermissionPrompt (z-49). */}
        <McpElicitationPrompt />
        <PermissionPrompt />
        <SkillToast />
        <ComputerPermissionWizard />
        <ComputerHotkeyOverlay />
        <EmergencyPanic />
        <Toast />
        <McpOAuthNotices />
        <DebugDrawer />
        {!splashShowing && <IdleSleep />}
      </div>
    </div>
  )
}

/** Simulated desktop visible only in screenshot mode — a night-sky
 *  wallpaper under the dark shell, a hazy daylight one under the light
 *  shell, so headless captures show each glass over the ground it is
 *  tuned for. */
function FauxBackdrop() {
  const theme = useEffectiveTheme()
  const light = theme === 'light'
  return (
    <div
      aria-hidden
      className="absolute inset-0"
      style={{
        background: light
          ? 'radial-gradient(1200px 800px at 20% 20%, #e8e2d6 0%, #d3cbbd 35%, #b9c3d2 70%, #a3b0c4 100%), linear-gradient(180deg, #ebe6dc 0%, #b9c4d6 100%)'
          : 'radial-gradient(1200px 800px at 20% 20%, #1e2a3a 0%, #0f1626 35%, #05070e 70%, #02030a 100%), linear-gradient(180deg, #151d2e 0%, #080a14 100%)',
      }}
    >
      <div
        className="absolute inset-0"
        style={{
          backgroundImage: light
            ? 'radial-gradient(circle at 70% 30%, rgba(255,255,255,0.55), transparent 45%), radial-gradient(circle at 30% 80%, rgba(255,214,170,0.35), transparent 40%), radial-gradient(circle at 85% 85%, rgba(120,160,220,0.25), transparent 35%)'
            : 'radial-gradient(circle at 70% 30%, rgba(168,212,252,0.18), transparent 45%), radial-gradient(circle at 30% 80%, rgba(255,180,120,0.12), transparent 40%)',
        }}
      />
    </div>
  )
}
