import { create, type StateCreator } from 'zustand'
import type {
  AppearanceTheme,
  AppshotMeta,
  AppshotSummary,
  BridgeCommand,
  BridgeEvent,
  BridgeMode,
  CoordinationStrategy,
  ArtifactRecord,
  DesktopSettings,
  FileChangeSet,
  InboxKind,
  InjectedItem,
  MemoMeta,
  MemoryRecord,
  Message,
  MessageFingerprint,
  MessagePart,
  PendingFollowup,
  PermissionTier,
  SessionSnapshot,
  Skill,
  SubagentRecord,
  ToolCallRecord,
  ToolCatalogEntry,
} from '@shared/events'
import { applyBrowserPreference } from '../lib/theme'
import {
  getPersistableFrame,
  normalizeFrame,
  registerFrame,
  releaseFrame,
  retainFrame,
  type FrameRef,
} from '../lib/frameMedia'
import { extractConversationSummary } from '../lib/conversationSummary'
import { mergeKanbanTask } from '../lib/kanbanSnapshot'
import {
  addAppshotAttachment,
  appshotToAttachment,
  appshotToast,
  type PendingAttachment,
} from '../lib/appshotAttachment'
import {
  mcpMessageIsOneLiner,
  normalizeMcpRow,
  parseMcpSlash,
  upsertMcpRows,
} from '../lib/mcp'
import type {
  McpCommandAction,
  McpElicitationSchema,
  McpServerRow,
} from '@shared/events'

/** A single `mcp_command_result`, kept by requestId so the Settings panel
 *  can pick up replies to the requests it issued. */
export interface McpCommandResultRecord {
  requestId: string
  ok: boolean
  action?: string
  message: string
  servers?: McpServerRow[]
  rows?: Array<Record<string, unknown>>
  data?: unknown
  at: number
}

/** OAuth flow notice for one server — persists until the result lands
 *  (then shows success/failure) or the operator dismisses it. */
export interface McpPendingLogin {
  server: string
  status: 'waiting' | 'ok' | 'failed'
  url?: string
  redirectUri?: string
  /** Wall-clock ms at which the authorization URL stops being valid. */
  expiresAt?: number
  /** Bridge already launched the system browser. */
  opened?: boolean
  error?: string
  scopes?: string[]
  tokenExpiresAt?: number | string | null
  updatedAt: number
}

export interface McpElicitationRecord {
  requestId: string
  server: string
  message: string
  mode: 'form' | 'url'
  requestedSchema?: McpElicitationSchema
  url?: string
  timeoutS: number
  /** Wall-clock ms when the request was received (countdown anchor). */
  receivedAt: number
}

export interface McpSliceState {
  /** Latest snapshot rows, normalized to camelCase. */
  servers: McpServerRow[]
  /** Replies keyed by requestId (bounded; oldest evicted). */
  lastResults: Record<string, McpCommandResultRecord>
  /** In-flight / just-finished OAuth flows keyed by server. */
  pendingLogins: Record<string, McpPendingLogin>
  /** FIFO of server-initiated elicitation prompts. Head is displayed. */
  elicitations: McpElicitationRecord[]
  /** Last time we received a full status snapshot (ms), 0 = never. */
  statusAt: number
}

/** Per-computer-session live state: latest screenshot frame, planned
 *  action (for the highlight ring), and action history. */
export interface ComputerSessionState {
  sessionId: string
  parentSessionId?: string
  goal: string
  targetApp?: string
  status: 'idle' | 'running' | 'done' | 'failed' | 'stopped' | 'cancelled'
  latestFrame?: FrameRef
  /** Total number of screenshot_frame events received for this session.
   *  Surfaced in the UI as a diagnostic badge. */
  frameCount: number
  plannedAction?: {
    action: string
    description?: string
    x?: number
    y?: number
    w?: number
    h?: number
    plannedAt: number
  }
  history: Array<{
    action: string
    description?: string
    success: boolean
    durationMs: number
    at: number
  }>
  summary?: string
  /** The session's own agent opened this entry by using the computer tools
   *  itself (or a general sub-agent did, with the parent's tools), not
   *  through a computer_use or jev run. Nothing sends an end event for that
   *  use, so the entry counts as running only from its latest frame or
   *  action until the agent's turn ends. */
  direct?: boolean
}

/** Whether a computer_use or jev run is driving the screen. The panic button
 *  shows only for these. An agent that uses the computer tools in its own
 *  turn is stopped with that turn. */
function computerRunActive(map: Record<string, ComputerSessionState>): boolean {
  return Object.values(map).some((s) => s.status === 'running' && !s.direct)
}

/** End the running entries that the given sessions' own agents opened (see
 *  `ComputerSessionState.direct`). Returns a patch, or null if nothing ends. */
function endDirectComputerUse(
  prev: Pick<HarnessState, 'computerSessions'>,
  sessionIds: Array<string | undefined>,
): Partial<HarnessState> | null {
  let map: Record<string, ComputerSessionState> | null = null
  for (const id of sessionIds) {
    const s = id ? prev.computerSessions[id] : undefined
    if (!s?.direct || s.status !== 'running') continue
    map = map ?? { ...prev.computerSessions }
    map[id!] = { ...s, status: 'done', plannedAction: undefined }
  }
  return map ? { computerSessions: map, computerActive: computerRunActive(map) } : null
}

/** A new bridge process: whatever the old one was doing on the screen ended
 *  with it, and no end event will come for it. */
function endComputerUseOfOldBridge(
  map: Record<string, ComputerSessionState>,
): Record<string, ComputerSessionState> {
  let next: Record<string, ComputerSessionState> | null = null
  for (const [id, s] of Object.entries(map)) {
    if (s.status !== 'running') continue
    next = next ?? { ...map }
    next[id] = { ...s, status: s.direct ? 'done' : 'cancelled', plannedAction: undefined }
  }
  return next ?? map
}

export interface SystemEventRecord {
  id: string
  subtype: string
  message: string
  at: number
  details?: Record<string, unknown>
}

/**
 * Per-session state snapshot — everything that gets swapped when the user
 * switches between sessions. Components still read flat fields off the
 * top-level store, and switchSession archives/restores these slices.
 */
export interface SessionSlice {
  messages: Message[]
  currentStreamingMessageId: string | null
  currentTurnId: string | null
  thinking: string
  isStreaming: boolean
  toolCalls: Record<string, ToolCallRecord>
  toolCallOrder: string[]
  fileChanges: FileChangeSet[]
  subagents: Record<string, SubagentRecord>
  subagentOrder: string[]
  usage: {
    currentContextTokens: number
    totalInputTokens: number
    totalOutputTokens: number
    totalCacheReadTokens: number
    totalCacheWriteTokens: number
    totalCost: number
    lastTurnInputTokens: number
    lastTurnOutputTokens: number
    contextWindow: number
    /** Estimated composition of the request context: which of system-prompt /
     *  tool-schema / transcript dominates the floor. Set from usage events;
     *  preserved across plain `usage` ticks that don't carry them. */
    systemPromptTokens?: number
    toolTokens?: number
    transcriptTokens?: number
    /** Tool count registered in this session. */
    toolCount?: number
  }
  /** Number of the last bridge event in this slice (`_seq`). A session read
   *  back from disk takes the later ones from its events file. */
  lastEventSeq?: number
  systemEvents: SystemEventRecord[]
  /** Durable per-card kanban snapshot. Keyed by `card_NNN` id; value
   *  is the raw `details.task` dict from the most recent `kanban_*`
   *  event for that card. Unlike `systemEvents` (which is a rolling
   *  100-entry buffer), this map is NEVER trimmed — so completed
   *  cards from earlier in a long session don't disappear when the
   *  parent moves on to a new batch of work. The bridge keeps the
   *  authoritative state in memory + on the journal; this is the
   *  renderer's copy so card-state reconstruction never depends on
   *  ephemeral events being present. When that event sent the card
   *  without its history, the card keeps the history it had. */
  kanbanCards: Record<string, Record<string, unknown>>
  busMessages: Array<import('@shared/events').BusMessageRecord>
  /** Inbox events — every inter-agent or operator→agent message that
   *  touched this session (sent OR received). Used for inline chip
   *  rendering in the parent transcript and "you have N unread"
   *  indicators in the sidebar. Capped at 100 most recent. */
  inboxEvents: Array<{
    id: string
    action: 'enqueued' | 'delivered' | 'dropped' | 'withdrawn'
    fromSession: string
    fromLabel: string
    fromRole: 'operator' | 'agent'
    content: string
    force: boolean
    replyTo: string | null
    timestamp: number
    sessionId: string  // the session that received this event
    /** `'spawn'` if this event was synthesized at sub-agent spawn time
     *  (no real inbox push happened — the runner already delivers the
     *  task as the first user message). Lets the conversation chip
     *  rail render spawn events as ambient stage directions instead
     *  of duplicate message cards. */
    kind?: InboxKind
    /** Memo payload (kind `'memo'`): which sub-agent finished and how. */
    meta?: MemoMeta
  }>
  artifacts: Array<import('@shared/events').ArtifactRecord>
  /** Generative-UI widgets keyed by the tool call that emitted them.
   *  The conversation renderer reads this when rendering a `show_widget`
   *  tool-call part — if a record exists for that call id, an inline
   *  iframe is mounted just below the tool-call chip. */
  widgets: Record<string, {
    id: string
    title: string
    kind: 'html' | 'svg'
    code: string
    loadingMessages: string[]
    createdAt: number
  }>
  /** Kanban auto-dispatch (autopilot) state. Tracks the bridge's
   *  `auto_dispatch_enabled` flag per session so the dashboard can
   *  render a discoverable toggle instead of forcing the operator
   *  to know about `/autopilot on`. Updated reactively from the
   *  `kanban_autopilot_enabled` / `kanban_autopilot_disabled`
   *  system events the bridge emits whenever the flag flips. */
  autoDispatchEnabled: boolean
  model: string
  reasoningLevel: string
  coordinationStrategy: CoordinationStrategy
  /** Execution runtime — see SessionRuntime in shared/events. 'native'
   *  by default; non-native means the session is delegated to an external
   *  CLI harness. Stamped at creation time + round-tripped through disk. */
  runtime: import('@shared/events').SessionRuntime
  /** Opaque harness sessionId echoed back from session/new. Persisted
   *  so resume can attempt session/load on the next bridge incarnation. */
  harnessSessionId?: string
  /** What the harness itself runs, as it last said (`harness_model`). A
   *  Codex session runs Codex's model, not `model`: one set to Claude
   *  Opus 5.5 ran GPT-6 Astra while the app named Opus. */
  harnessModel?: { model: string; reasoningEffort?: string }
  /** System prompt sent to the model. Captured from the bridge's
   *  `system_prompt_set` event for session export / training data. */
  systemPrompt?: string
}

export interface SessionPane {
  id: string
  sessionId: string
  createdAt: number
}

export interface ModelChoice {
  id: string
  family: string
  label: string
  tier: string
  contextWindow: number
  description: string
  thinking?: boolean
  reasoningMode?: 'none' | 'adaptive' | 'budget' | 'effort' | 'binary' | 'required'
  reasoningLevels?: string[]
  reasoningDefault?: string
  reasoningHistory?: string[]
  envVar?: string
  available?: boolean
  /** Why the model cannot be picked, when it is not the usual missing key
   *  (e.g. a gated rollout the provider has not opened to API keys). */
  unavailableReason?: string
}

export interface HarnessState extends SessionSlice {
  mode: BridgeMode
  modeDetail: string
  ready: boolean
  activeSessionId: string
  sessions: SessionSnapshot[]
  /** Recency-ordered list of recently-activated session ids (most
   *  recent first). Powers the Ctrl+Tab quick switcher — index 0 is
   *  the previously-active session, which is what the first Tab press
   *  should land on. Capped to MRU_LIMIT entries; the currently active
   *  session is intentionally excluded. */
  sessionMRU: string[]
  /** Archived per-session slices, keyed by session id. */
  sessionArchive: Record<string, SessionSlice>
  /** Center workspace panes. Only the active engine session is writable;
   *  split panes are live read-only views of archived session slices. */
  sessionPanes: SessionPane[]
  activePaneId: string
  skills: Record<string, Skill>
  memories: Record<string, MemoryRecord>
  logs: Array<{ level: string; message: string; at: number }>
  toolCatalog: Record<string, ToolCatalogEntry>
  availableModels: ModelChoice[]
  /** Harness CLIs the bridge can drive as a sub-runtime (Claude Code,
   *  Codex, etc.). Populated from the ready event; empty until the
   *  bridge advertises them. */
  availableHarnesses: import('@shared/events').HarnessChoice[]
  // File picker matches for the current @query
  fileMatches: Array<{ path: string; name: string }>
  fileQuery: string
  // Pending permission requests from the bridge, most-recent first.
  permissionQueue: Array<{
    requestId: string
    sessionId?: string
    level: 'info' | 'low' | 'medium' | 'high' | 'dangerous'
    prompt: string
    reason?: string
    details?: string
  }>
  /** Drafter-produced skill candidates awaiting operator decision.
   *  Newest first. SkillToast renders the head of the queue as a
   *  non-modal toast at the bottom of the screen. */
  skillCandidateQueue: Array<{
    candidateId: string
    sessionId?: string
    name: string
    description: string
    skillType: 'build' | 'guard' | 'reference' | 'workflow'
    bodyPreview: string
    triggers: string[]
    tags: string[]
    guardVerdict: 'safe' | 'caution'
    guardSummary?: string
    draftedAt: number
    sourceTurnId?: string
    /** Stats vs. the existing on-disk SKILL.md with the same name.
     *  Surfaced in SkillToast + SkillCandidatesPanel as a "↻ overwrites
     *  existing: +X / -Y" badge. ``isDestructive`` flips the PROMOTE
     *  button to a red "REPLACE & DELETE -Y LINES" confirmation so
     *  large content losses can't slip through accidentally. */
    existingSkill?: import('@shared/events').ExistingSkillStats
  }>
  /** Candidate ids the operator has explicitly dismissed from the
   *  bottom-right toast. The candidate STAYS in the queue (and in the
   *  SkillCandidatesPanel — it's still pending) but the toast hides
   *  it so the operator can keep working without losing it. New
   *  candidates arriving after a dismiss still surface normally. */
  dismissedSkillCandidates: Set<string>
  /** Drafter + cadence telemetry surfaced in DrafterActivityStrip.
   *  Populated from bridge events: ``skill_drafter_pass`` (post-run
   *  decision + rationale) and ``cadence_state`` (per-turn counter
   *  snapshot). Both fields are optional so the strip degrades to "no
   *  data yet" when the bridge hasn't fired anything. */
  drafterActivity: {
    lastDecision?: 'save' | 'skip' | 'discard' | 'error'
    lastRationale?: string
    lastModel?: string
    lastRanAt?: number
    lastCandidateName?: string
    lastCandidateId?: string
    turnsSinceLastReview?: number
    turnsUntilTrip?: number
    lastTrippedAt?: number
  }
  /** Recent drafter runs, newest first. Populated from the
   *  ``skill_drafter_started`` → ``skill_drafter_pass`` event pair.
   *  Capped at 25 entries (the Activity panel's "Drafter Runs"
   *  section paginates beyond that). The list is global rather than
   *  per-session because the drafter cadence counter is workspace-
   *  global — a run triggered in any session is operator-relevant
   *  activity worth surfacing in the activity feed. */
  drafterRuns: Array<{
    runId: string
    sessionId: string
    startedAt: number
    finishedAt?: number
    trigger: 'cadence' | 'learn_this' | 'unknown'
    guidance: string
    loadedSkills: string[]
    allSkillsCount: number
    conversationCharCount: number
    model: string
    // populated by skill_drafter_pass
    decision?: 'save' | 'skip' | 'discard' | 'error'
    rationale?: string
    candidateName?: string
    candidateId?: string
    // populated by skill_drafter_run_linked once the agentic drafter's
    // sub-agent session is resolved
    subagentSessionId?: string
  }>
  /** Operator-visible cache of per-skill value rollups. Filled on
   *  demand by getSkillRollup; the renderer reuses entries while a
   *  drawer / inspector is open instead of re-IPC'ing on every paint. */
  skillRollups: Record<string, NonNullable<import('@shared/events').SkillRollupResult['rollup']>>
  skillCandidatesCache: import('@shared/events').SkillCandidateRecord[] | null
  skillRejectedCache: import('@shared/events').SkillRejectedRecord[] | null
  skillPromotedCache: import('@shared/events').SkillPromotedRecord[] | null
  // Attachments queued for the next send. Videos are Gemini-only —
  // attachVideo refuses to enqueue when the active session isn't on a
  // google-family model. The bridge re-checks at message-build time.
  // An appshot rides here too: an image entry (or a text-only `appshot`
  // entry when its image failed) that carries the captured window's text.
  pendingAttachments: PendingAttachment[]
  /** Label of the global appshot hotkey main registered ("⌃⌥⌘a"), or null
   *  when every candidate was taken. Read by the composer's hint. */
  appshotHotkeyLabel: string | null
  /** Bumped when something wants the composer focused (a finished appshot,
   *  so the operator can type the question at once; see focusComposer). */
  composerFocusNonce: number
  /** Operator messages sent while a session's turn was running, keyed by
   *  session id, waiting for the bridge to slide them in. They render as
   *  pending bubbles above the composer and become real user messages
   *  where the bridge reports they landed (`inbox_injected` /
   *  `followups_promoted`). Not persisted — the bridge's inbox is the
   *  durable copy and its injection event carries the text. */
  pendingFollowups: Record<string, PendingFollowup[]>
  // Derived / UI
  inputDraft: string
  commandPaletteOpen: boolean
  /** Text the palette opens with (the island hands a sentence over); cleared once read. */
  commandPaletteQuery: string | null
  missionDashboardOpen: boolean
  // 'swarm' / 'findings' / 'telemetry' are kept for legacy callers; the
  // live tab set is overview / tasks / activity / profiles.
  missionDashboardTab:
    | 'overview'
    | 'tasks'
    | 'activity'
    | 'profiles'
    | 'swarm'
    | 'findings'
    | 'telemetry'
    | 'scheduler'
  /** A task the dashboard's tasks tab should open as soon as it renders.
   *  Set by `openDashboardTask`; the tasks view clears it once the card
   *  is open. */
  missionDashboardFocusTaskId: string | null
  /** Cross-session compaction metrics dashboard (header button toggle). */
  metricsDashboardOpen: boolean
  /** Global artifact browser (⌘⇧A) — every file every session ever produced,
   *  read from the main-process artifact index rather than from `artifacts`,
   *  which only ever holds the ACTIVE session's slice. */
  artifactsBrowserOpen: boolean
  /** Artifact path the browser should select on open. Set when something
   *  deep-links into a specific file (a session library row, a note). */
  artifactsBrowserFocusPath: string | null
  /** Morning Room — the daily briefing landing view (⌘⇧B). Opens
   *  automatically on the first launch of a day that has a briefing. */
  morningRoomOpen: boolean
  /** Grounded Memory recall drawer ("The Morgue"). Opened from the
   *  working-memory section header and the inline memory cards via
   *  `openRecallDrawer`; the single RecallPanel instance mounts in App. */
  recallDrawer: { open: boolean; query: string }
  activeSubagentId: string | null
  focusedPanel: 'sidebar' | 'conversation' | 'activity'
  debugOpen: boolean
  modelPickerOpen: boolean
  slackSetupOpen: boolean
  settingsOpen: boolean
  /** User preference — hide the left Sidebar panel for a focused view. */
  sidebarCollapsed: boolean
  /** User preference — hide the right Activity panel for a focused view. */
  activityPanelCollapsed: boolean
  focusMode: boolean
  preFocusPanelState: {
    sidebarCollapsed: boolean
    activityPanelCollapsed: boolean
  } | null
  /** Tool-call focus target used by changes/artifacts navigation. */
  focusedToolCallId: string | null
  focusedToolCallSerial: number
  /** User preference — pixel width of the Activity panel when open.
   *  Persisted to localStorage so the preference survives reloads. */
  activityPanelWidth: number
  /** User preference — pixel width of the Sidebar workspace panel when
   *  open. Same drag-handle pattern as the activity panel, mirrored to
   *  the right edge. Persisted to localStorage. */
  sidebarWidth: number
  settings: DesktopSettings
  toast: { id: string; message: string; tone: 'info' | 'ok' | 'warn' | 'danger'; at: number } | null
  /** Live state for each active computer-use session. Frames are
   *  latest-only (no history) to keep memory bounded. */
  computerSessions: Record<string, ComputerSessionState>
  /** Floating panic window is visible whenever a computer_use or jev
   *  run is running (`computerRunActive`). Derived from
   *  computerSessions but cached here for cheap selector access. */
  computerActive: boolean
  /** Wizard state for the permission setup flow. */
  computerWizardOpen: boolean
  /** MCP v2 management surface (servers, request/reply matching, OAuth
   *  notices, elicitation queue). */
  mcp: McpSliceState
}

export interface HarnessActions {
  handleEvent(ev: BridgeEvent): void
  /** Send an `mcp_command`. `surface: 'panel'` tags the requestId so the
   *  reply is routed to `mcp.lastResults` only (Settings panel) instead of
   *  being posted into the conversation. Returns the requestId. */
  sendMcpCommand(
    action: McpCommandAction,
    opts?: {
      server?: string
      args?: string[]
      tool?: string
      arguments?: Record<string, unknown>
      surface?: 'conversation' | 'panel'
    },
  ): string
  /** Reply to a server-initiated elicitation and pop it from the queue. */
  answerMcpElicitation(
    requestId: string,
    action: 'accept' | 'decline' | 'cancel',
    content?: Record<string, unknown>,
  ): Promise<void>
  /** Remove an OAuth notice (finished or abandoned) for a server. */
  dismissMcpLogin(server: string): void
  /** Drop a reply the panel has consumed. */
  clearMcpResult(requestId: string): void
  setInputDraft(v: string): void
  /** Send from the composer. While the session's turn is running the
   *  message becomes a follow-up the bridge slides into that turn at its
   *  next step; `force` (Ctrl+Enter) cuts the current step short so it
   *  lands now. Otherwise it starts a turn as usual. */
  /** keepComposer: send only `content`, leaving the draft and queued files where they are. */
  sendMessage(content: string, opts?: { force?: boolean; afterTurn?: boolean; keepComposer?: boolean }): Promise<void>
  /** Upgrade a pending follow-up to inject-now. */
  injectFollowupNow(sessionId: string, clientId: string): Promise<void>
  /** Ask to take a pending follow-up back. Its text (and attachments)
   *  return to the composer only once the bridge confirms the agent had
   *  not read it yet — otherwise it would be answered AND sitting in the
   *  composer, one Enter from being sent twice. */
  withdrawFollowup(sessionId: string, clientId: string): Promise<void>
  /** Take back every pending follow-up of a session (Esc in the composer). */
  withdrawAllFollowups(sessionId: string): Promise<void>
  /** Stop the running background sub-agents of the active session
   *  (the turn, if any, keeps going). */
  stopSubagents(): Promise<void>
  /** Operator-typed message into any agent session's inbox. Routes
   *  through the bridge's TalkRouter so root sessions, live sub-agents,
   *  and archived (re-wakeable) sub-agents all work uniformly.
   *  - sessionId can be any visible session id.
   *  - force=true interrupts the recipient mid-operation. */
  operatorTalk(sessionId: string, content: string, force?: boolean): Promise<void>
  /** Create a kanban card from the operator. Flows through the
   *  bridge's `kanban_operator_create` IPC, which calls
   *  `SessionKanbanBoard.create()` with actor="operator" so the card's
   *  provenance is preserved everywhere downstream (renderer chip,
   *  audit trail, agent-visible board state). */
  addOperatorKanbanCard(payload: {
    sessionId: string
    title: string
    body?: string
    assignee?: string
    priority?: number
    parents?: string[]
    children?: string[]
  }): Promise<void>
  /** Toggle the kanban auto-dispatch (autopilot) flag on the bridge.
   *  Mirrors the `/autopilot on|off` slash command, but used by the
   *  dashboard toggle so the operator doesn't have to know the slash
   *  command exists. The bridge fires `kanban_autopilot_enabled` /
   *  `_disabled` system events on flip; the store's `system_event`
   *  reducer picks those up to keep `autoDispatchEnabled` in sync. */
  setKanbanAutopilot(sessionId: string, enabled: boolean): Promise<void>
  /** Per-card operator overrides on the kanban board. Each wraps a
   *  one-shot bridge IPC: cancel kills the running worker, unblock
   *  pops the card back into ready, forceDispatch sends the card to
   *  a worker now (bypassing the autopilot toggle + cadence), and
   *  reassign updates the card's `assignee` so future dispatches
   *  pick a different agent_type. */
  cancelKanbanCard(sessionId: string, cardId: string): Promise<void>
  unblockKanbanCard(sessionId: string, cardId: string): Promise<void>
  forceDispatchKanbanCard(sessionId: string, cardId: string): Promise<void>
  reassignKanbanCard(sessionId: string, cardId: string, assignee?: string): Promise<void>
  cancelTurn(): Promise<void>
  setModel(model: string, reasoningLevel?: string): Promise<void>
  setReasoningLevel(reasoningLevel: string): Promise<void>
  setCoordinationStrategy(strategy: CoordinationStrategy): Promise<void>
  openSubagent(id: string | null): void
  toggleCommandPalette(open?: boolean, query?: string): void
  toggleMissionDashboard(
    open?: boolean,
    tab?: HarnessState['missionDashboardTab'],
  ): void
  /** Open the mission dashboard on its tasks tab with one task's card open. */
  openDashboardTask(taskId: string): void
  clearDashboardTaskFocus(): void
  toggleMetricsDashboard(open?: boolean): void
  toggleArtifactsBrowser(open?: boolean, focusPath?: string | null): void
  toggleMorningRoom(open?: boolean): void
  /** Open/close the Grounded Memory recall drawer; `query` seeds the
   *  search field (omit to open on the recent-dispatches timeline). */
  openRecallDrawer(query?: string): void
  closeRecallDrawer(): void
  toggleModelPicker(open?: boolean): void
  toggleSlackSetup(open?: boolean): void
  setFocusedPanel(p: HarnessState['focusedPanel']): void
  requestDemoBurst(): Promise<void>
  newSession(
    model?: string,
    reasoningLevel?: string,
    runtime?: import('@shared/events').SessionRuntime,
  ): Promise<void>
  switchSession(sessionId: string): Promise<void>
  openSessionPane(sessionId: string, mode?: 'replace' | 'split'): Promise<void>
  closeSessionPane(paneId: string): Promise<void>
  setActiveSessionPane(paneId: string): void
  /** Memory CRUD bridged via IPC. The bridge writes through to disk
   *  and broadcasts a memory_updated event the store picks up; these
   *  helpers are thin wrappers around sendCommand. */
  updateMemory(id: string, patch: { text?: string; kind?: string; scope?: string; tags?: string[]; note?: string }): Promise<void>
  deleteMemory(id: string, note?: string): Promise<void>
  restoreMemory(id: string, note?: string): Promise<void>
  /** Ask the bridge for every memory on disk, archived ones too
   *  (`memories_snapshot`). Events alone bring only the memories this
   *  run retrieved or changed. */
  listMemories(): Promise<void>
  mergeMemories(ids: string[], text: string, opts?: { kind?: string; scope?: string; tags?: string[]; note?: string }): Promise<void>
  listTools(): Promise<void>
  toggleDebug(open?: boolean): void
  toggleSidebar(collapsed?: boolean): void
  toggleActivityPanel(collapsed?: boolean): void
  setActivityPanelWidth(width: number): void
  setSidebarWidth(width: number): void
  focusToolCall(id: string): void
  toggleFocusMode(focus?: boolean): void
  showToast(message: string, tone?: 'info' | 'ok' | 'warn' | 'danger'): void
  clearToast(): void
  runSlashCommand(name: string, args?: string): boolean
  /** Goal brief CRUD bridged via IPC. The brief is the operator-authored
   *  instruction set the judge consumes on every turn (rigor, voice,
   *  must/should/may criteria, never-do list, when-to-stop). */
  updateJudgeRules(brief: {
    voice: string
    rigorScore: number
    judgeProfile: 'skip' | 'quick' | 'standard' | 'deep'
    criteria: Array<{ id: string; text: string; priority: 'must' | 'should' | 'may' }>
    neverDo: string[]
    whenToStop: string
    judgeTools?: string[]
  }): void
  /** Operator-initiated judge calibration. Always overwrites existing
   *  rules with the calibrator's proposal. Auto-fires once on /goal set
   *  too (in that case, only applies if rules are still default). */
  recalibrateJudge(): void
  /** Adopt the calibrator's pending proposal (when auto-apply was
   *  blocked because the operator had pre-authored rules). */
  acceptCalibratorProposal(): void
  /** Dismiss the pending proposal without adopting it. */
  dismissCalibratorProposal(): void
  attachImage(file: File | Blob): Promise<void>
  /** Queue a video attachment for the next send. Gemini-only — refuses
   *  with a toast when the active model isn't a google-family one, or
   *  when the file exceeds the inline cap (~20MB; Gemini's hard limit
   *  for non-Files-API content). */
  attachVideo(file: File): Promise<void>
  removeAttachment(id: string): void
  /** Ask the bridge to capture the frontmost window that is not Freyja's.
   *  The result arrives as an `appshot_captured` event and lands in the
   *  composer tray. The global hotkey sends the same command from main. */
  captureAppshot(source: 'button' | 'palette'): Promise<void>
  /** Put the caret back in the composer. For a find bar, picker, dialog or
   *  inline editor that closes: focus would otherwise drop to <body>, and
   *  typing would go nowhere. */
  focusComposer(): void
  /** Edit a user message in place — local state truncates to before the
   *  message and reinserts a new user message; bridge truncates the
   *  engine transcript and runs a fresh turn. */
  editUserMessage(messageId: string, content: string): Promise<void>
  /** Re-run a user message verbatim — local state drops everything from
   *  the message onward; bridge truncates and re-issues the same content. */
  rerunUserMessage(messageId: string): Promise<void>
  /** Delete a message and everything after it. No follow-up turn. */
  deleteMessagesFrom(messageId: string): Promise<void>
  /** Pin (or unpin) a message so the compactor preserves it verbatim
   *  through every future summary. */
  toggleEntryPin(messageId: string, pinned: boolean): Promise<void>
  /** Fork a session into a new one. With `messageId`, the new session
   *  contains everything BEFORE that message; with `null`, everything up
   *  to now. Sub-agent runs, sidecars and the project dir (artifacts,
   *  ledger, working memory) are cloned by the bridge; the renderer
   *  seeds + persists the UI slice so the fork opens fully populated.
   *  `opts.sessionId` forks a non-active session (sidebar action). */
  branchSessionFrom(
    messageId: string | null,
    newName?: string,
    opts?: { sessionId?: string },
  ): Promise<void>
  requestFileMatches(query: string): Promise<void>
  answerPermission(requestId: string, approved: boolean): Promise<void>
  /** Resolve a drafter-produced skill candidate. ``promote`` writes it to
   *  ~/.freyja/skills/<name>/SKILL.md (optionally with edits). ``discard``
   *  moves it to the negative library so the drafter consults the
   *  rejection on future passes. */
  resolveSkillCandidate(
    candidateId: string,
    action: 'promote' | 'discard',
    edits?: { name?: string; description?: string; body?: string },
    /** Pass true when the candidate intentionally updates an existing
     *  skill (the +X/-Y badge case). The backend refuses by default to
     *  protect curated skill directories; this flag is the operator's
     *  explicit "yes, overwrite" signal. */
    overwrite?: boolean,
  ): Promise<void>
  /** Dismiss the candidate from the bottom-right toast WITHOUT
   *  resolving it. Operator can still find it in the SkillCandidatesPanel
   *  (pending tab) and promote/discard from there. Used when the toast
   *  is in the way and the operator wants to come back to the decision
   *  later. */
  dismissSkillToast(candidateId: string): void
  /** Fetch the per-skill value rollup (V score + outcome timeline)
   *  via IPC and cache it under skillRollups[name]. Inspector + Sidebar
   *  call this when they want to display V data. */
  getSkillRollup(
    skillName: string,
  ): Promise<NonNullable<import('@shared/events').SkillRollupResult['rollup']> | null>
  /** Refresh the pending-candidates queue from disk (out-of-band — the
   *  bridge already pushes live candidates via skill_candidate). Used by
   *  the SkillCandidatesPanel on mount to surface candidates produced
   *  while the desktop was closed. */
  refreshSkillCandidates(): Promise<void>
  /** Load the negative library (rejected candidates). */
  refreshRejectedSkills(limit?: number): Promise<void>
  /** Load the recently-promoted skill list (EVENT_PROMOTED rows
   *  hydrated with each SKILL.md frontmatter). Powers the "learned"
   *  tab in SkillCandidatesPanel. */
  refreshPromotedSkills(limit?: number): Promise<void>
  /** Read the raw SKILL.md body so the inspector can show the full
   *  document. Caller handles caching. */
  readSkillFile(skillName: string): Promise<string | null>
  /** Persist an operator-edited body to ~/.freyja/skills/<name>/SKILL.md.
   *  Returns true on success. */
  saveSkillFile(skillName: string, body: string): Promise<boolean>
  /** Reveal the SKILL.md file in the host OS file viewer / editor. */
  openSkillFile(skillName: string): Promise<void>
  hydrateFromDisk(): Promise<void>
  persistSession(sessionId: string): Promise<void>
  persistSessionIndex(): Promise<void>
  persistActiveSession(): Promise<void>
  persistAllSessions(): Promise<void>
  loadPersistedSessionIntoArchive(sessionId: string): Promise<boolean>
  toggleSettings(open?: boolean): void
  hydrateSettings(): Promise<void>
  setPermissionTier(tier: PermissionTier): Promise<void>
  /** Appearance: `system` follows macOS, `dark` / `light` pin the shell. */
  setAppearanceTheme(theme: AppearanceTheme): Promise<void>
  /** The island, the notch-hugging mini view: shown or not. */
  setIslandEnabled(enabled: boolean): Promise<void>
  escalateSessionPolicy(tier: PermissionTier, sessionId?: string): Promise<void>
  switchToParent(): Promise<void>
  // ─── Session management ──────────────────────────────────────
  renameSession(sessionId: string, title: string): void
  deleteSession(sessionId: string): Promise<void>
  downloadSession(sessionId: string): Promise<void>
  // ─── Computer control ────────────────────────────────────────
  setComputerEnabled(enabled: boolean): Promise<void>
  openComputerWizard(open?: boolean): void
  emergencyStopComputer(reason?: string): Promise<void>
}

// Tool names that create or modify files — used to extract artifacts
const FILE_WRITE_TOOLS = new Set([
  'write_file', 'write', 'edit_file', 'edit', 'edit_json',
])

let messageCounter = 0
/** The part of an appshot a sent message keeps. */
function appshotSummary(a: AppshotMeta): AppshotSummary {
  return {
    app: a.app,
    bundleId: a.bundleId,
    windowTitle: a.windowTitle,
    capturedAt: a.capturedAt,
    textStatus: a.textStatus,
    chars: a.chars,
    truncated: a.truncated,
    imageStatus: a.imageStatus,
  }
}

function nextId(prefix = 'm'): string {
  messageCounter += 1
  return `${prefix}_${Date.now().toString(36)}_${messageCounter}`
}

/** Find a message's 0-indexed ordinal among the message-bearing entries
 *  (user + assistant) in the renderer's view. The bridge counts engine
 *  transcript entries the same way, so this index round-trips to the
 *  right entry on the bridge side. Returns -1 if not found. */
function messageOrdinalById(messages: Message[], messageId: string): number {
  let ordinal = -1
  for (const m of messages) {
    if (m.role !== 'user' && m.role !== 'assistant') continue
    ordinal += 1
    if (m.id === messageId) return ordinal
  }
  return -1
}

/** What tells the bridge that the first engine entry a compaction summary
 *  kept is this message's own, when the summary did not record how far it
 *  reaches (see `anchor_summarized` in bridge/transcript_persistence.py).
 *  Without it, edit, rerun, pin, delete and fork refuse that message. */
function messageFingerprint(
  messages: Message[],
  messageId: string,
): MessageFingerprint | undefined {
  const m = messages.find((x) => x.id === messageId)
  if (!m || (m.role !== 'user' && m.role !== 'assistant')) return undefined
  const toolCallId =
    m.role === 'assistant'
      ? m.parts.find((p) => p.type === 'tool_call' && p.toolCallId)?.toolCallId
      : undefined
  const chars = Array.from(
    m.parts
      .filter((p) => p.type === 'text')
      .map((p) => p.text ?? '')
      .join(' ')
      .split(/\s+/)
      .filter(Boolean)
      .join(' '),
  )
  // Messages are not always in createdAt order (a follow-up is placed
  // where it landed): the next user message is the earliest later one.
  let nextUserCreatedAt: number | undefined
  for (const x of messages) {
    if (x.role === 'user' && x.createdAt > m.createdAt) {
      nextUserCreatedAt = Math.min(nextUserCreatedAt ?? Infinity, x.createdAt)
    }
  }
  return {
    role: m.role,
    ...(toolCallId ? { toolCallId } : {}),
    ...(chars.length > 0
      ? { textHead: chars.slice(0, 100).join(''), textTail: chars.slice(-100).join('') }
      : {}),
    ...(nextUserCreatedAt != null ? { nextUserCreatedAt } : {}),
  }
}

/** The chat an edit, rerun or delete cut when it was sent, by session (the
 *  latest per session): what the cut took out, the edited message put in
 *  its place, and the turn it took off screen. A `rewind_refused` from the
 *  bridge puts it back. */
type TurnOnScreen = Pick<SessionSlice, 'isStreaming' | 'currentStreamingMessageId' | 'currentTurnId' | 'thinking'>
const pendingRewinds = new Map<
  string,
  {
    requestId: string
    at: number
    removed: Message[]
    edited?: { id: string; text: string }
    turn: TurnOnScreen
  }
>()

const turnOnScreen = (s: TurnOnScreen): TurnOnScreen => ({
  isStreaming: s.isStreaming,
  currentStreamingMessageId: s.currentStreamingMessageId,
  currentTurnId: s.currentTurnId,
  thinking: s.thinking,
})

/** The model, mode and autopilot changes the app showed for a session at
 *  once, by session, oldest first, each with its request id and what the
 *  session had before it. For a Slack session the gateway, or the app's
 *  bridge when no gateway runs, can refuse a change (`model_change_refused`,
 *  `coordination_strategy_refused`, `control_command_skipped` for
 *  `kanban_autopilot`, with the command's request id), and the refusal
 *  puts back what the session had before it. */
type ShownChange<T> = { requestId: string; before: T }
const modelChanges = new Map<string, ShownChange<{ model: string; reasoningLevel: string }>[]>()
const modeChanges = new Map<string, ShownChange<CoordinationStrategy>[]>()
const autopilotChanges = new Map<string, ShownChange<boolean>[]>()

function showChange<T>(changes: Map<string, ShownChange<T>[]>, sessionId: string, before: T): string {
  const requestId = nextId('change')
  changes.set(sessionId, [...(changes.get(sessionId) ?? []), { requestId, before }])
  return requestId
}

/** Forget the refused change, and return what to show instead: what the
 *  session had before it, unless a later change is on screen. That one
 *  now replaces what the refused one replaced. A refusal without a
 *  request id (a gateway not restarted since) is for the latest change. */
function takeBackChange<T>(
  changes: Map<string, ShownChange<T>[]>,
  sessionId: string,
  requestId: unknown,
): T | undefined {
  const list = changes.get(sessionId) ?? []
  const i =
    typeof requestId === 'string' ? list.findIndex((c) => c.requestId === requestId) : list.length - 1
  if (i < 0) return undefined
  const [refused] = list.splice(i, 1)
  if (!list.length) changes.delete(sessionId)
  if (i < list.length) {
    list[i].before = refused.before
    return undefined
  }
  return refused.before
}

/** Show the model, mode or autopilot `sessionId` had before the change
 *  the bridge refused, on its slice, active or archived, and the model or
 *  mode on its row too. */
function undoRefusedChange<S extends HarnessState>(
  state: S,
  sessionId: string,
  subtype: string,
  details: Record<string, unknown> | undefined,
): S {
  const requestId = details?.requestId
  let patch: Partial<SessionSlice> | undefined
  let onRow = true
  if (subtype === 'model_change_refused') {
    patch = takeBackChange(modelChanges, sessionId, requestId)
  } else if (subtype === 'coordination_strategy_refused') {
    const mode = takeBackChange(modeChanges, sessionId, requestId)
    if (mode) patch = { coordinationStrategy: mode }
  } else if (
    subtype === 'control_command_skipped' &&
    details?.command === 'kanban_autopilot' &&
    // `/autopilot` showed nothing at once, and its refusal names no change.
    typeof requestId === 'string'
  ) {
    const on = takeBackChange(autopilotChanges, sessionId, requestId)
    if (on !== undefined) patch = { autoDispatchEnabled: on }
    onRow = false
  }
  if (!patch) return state
  if (onRow) queueMicrotask(() => schedulePersistSession(sessionId))
  const sessions = onRow
    ? state.sessions.map((s) => (s.id === sessionId ? { ...s, ...patch } : s))
    : state.sessions
  const usageFor = (usage: SessionSlice['usage']) =>
    patch.model ? { usage: { ...usage, contextWindow: contextWindowFor(patch.model) } } : {}
  if (sessionId === state.activeSessionId) {
    return { ...state, ...patch, ...usageFor(state.usage), sessions }
  }
  const archived = state.sessionArchive[sessionId]
  if (!archived) return { ...state, sessions }
  return {
    ...state,
    sessions,
    sessionArchive: {
      ...state.sessionArchive,
      [sessionId]: { ...archived, ...patch, ...usageFor(archived.usage) },
    },
  }
}

/** Slack sessions whose `/autopilot` waits for the gateway's answer. The
 *  gateway turns autopilot on or off, or keeps it off for a thread not in
 *  kanban mode, so the toast says what it did, not what was asked. */
const autopilotAsked = new Set<string>()

/** Toast the gateway's answer to a Slack session's `/autopilot`. */
function answerAutopilot(sessionId: string, subtype: string, message: string, details?: Record<string, unknown>): void {
  if (!autopilotAsked.has(sessionId)) return
  if (subtype === 'control_command_skipped' && details?.command === 'kanban_autopilot') {
    // The gateway has no such thread, and its note is in the chat.
    autopilotAsked.delete(sessionId)
    return
  }
  const on = subtype === 'kanban_autopilot_enabled'
  if (!on && subtype !== 'kanban_autopilot_disabled') return
  autopilotAsked.delete(sessionId)
  const unavailable = details?.reason === 'strategy_not_kanban'
  queueMicrotask(() =>
    useHarness.getState().showToast(unavailable ? message : `autopilot ${on ? 'on' : 'off'}`, unavailable ? 'warn' : 'info'),
  )
}

/** The operator's presses on a kanban card, by session, card and command,
 *  until the bridge answers. It can refuse each one (a card that moved on,
 *  a parent it waits on, no free worker slot), so the toast says what it
 *  did, not what was asked. */
const kanbanCardAsked = new Set<string>()

/** The bridge's answers to the card commands: for each event, the command
 *  it answers (when it comes from that source: the tick sends the same
 *  event), and the toast when it says the command was done. A refusal
 *  toasts its own message. */
const KANBAN_CARD_ANSWERS: Record<
  string,
  { command: string; source?: string; toast?: (cardId: string, details?: Record<string, unknown>) => string }
> = {
  kanban_operator_cancelled: { command: 'kanban_operator_cancel', toast: (cardId) => `Cancelled ${cardId}` },
  kanban_operator_cancel_failed: { command: 'kanban_operator_cancel' },
  kanban_operator_unblocked: { command: 'kanban_operator_unblock', toast: (cardId) => `Unblocked ${cardId}` },
  kanban_operator_unblock_failed: { command: 'kanban_operator_unblock' },
  kanban_dispatched: {
    command: 'kanban_operator_force_dispatch',
    source: 'operator_force',
    toast: (cardId) => `Force-dispatched ${cardId}`,
  },
  // A card in review goes to the judge. The bridge says so once the judge
  // runs; a judge that does not start sends kanban_judge_failed alone.
  kanban_review_started: { command: 'kanban_operator_force_dispatch', toast: (cardId) => `Judging ${cardId}` },
  kanban_judge_failed: { command: 'kanban_operator_force_dispatch' },
  kanban_operator_force_dispatch_failed: { command: 'kanban_operator_force_dispatch' },
  kanban_operator_reassigned: {
    command: 'kanban_operator_reassign',
    toast: (cardId, details) =>
      typeof details?.assignee === 'string' && details.assignee
        ? `Reassigned ${cardId} → ${details.assignee}`
        : `Cleared assignee on ${cardId}`,
  },
  kanban_operator_reassign_failed: { command: 'kanban_operator_reassign' },
}

/** Send a card command and wait for the bridge's answer to toast. */
async function askKanbanCard(command: string, sessionId: string, cardId: string, extra?: Record<string, unknown>): Promise<void> {
  if (!sessionId || !cardId) return
  const api = (window as any).harness
  if (!api?.sendCommand) return
  kanbanCardAsked.add(`${sessionId} ${cardId} ${command}`)
  await api.sendCommand({ type: command, sessionId, cardId, ...extra })
}

/** Toast the bridge's answer to a card command: the reason it refused,
 *  or what it did. A Slack session's commands run in the gateway, which
 *  refuses them all when it is not running or has no such thread. */
function answerKanbanCard(sessionId: string, subtype: string, message: string, details?: Record<string, unknown>): void {
  const showToast = (text: string, tone: 'info' | 'warn') => queueMicrotask(() => useHarness.getState().showToast(text, tone))
  if (subtype === 'control_command_skipped' && typeof details?.command === 'string') {
    const asked = [...kanbanCardAsked].filter((key) => key.startsWith(`${sessionId} `) && key.endsWith(` ${details.command}`))
    for (const key of asked) kanbanCardAsked.delete(key)
    if (asked.length) showToast(message, 'warn')
    return
  }
  const answer = KANBAN_CARD_ANSWERS[subtype]
  if (!answer || (answer.source && details?.source !== answer.source)) return
  const cardId = typeof details?.cardId === 'string' ? details.cardId : ''
  if (!kanbanCardAsked.delete(`${sessionId} ${cardId} ${answer.command}`)) return
  showToast(answer.toast ? answer.toast(cardId, details) : message, answer.toast ? 'info' : 'warn')
}

/** What was attached to a message the bridge may refuse (`send_refused`,
 *  see sendMayBeRefused), keyed on its bubble, for as long as the bubble
 *  stays. The bubble keeps only previews, so a refusal gives these back to
 *  the composer, as a refused follow-up gives back its own. */
const refusableAttachments = new WeakMap<Message, PendingAttachment[]>()

interface SessionTreeIndex {
  byId: Map<string, SessionSnapshot>
  childrenOf: Map<string, string[]>
}

// Keyed on the `sessions` array itself: it is replaced (never mutated) on
// every change, so an entry is valid for exactly as long as its array.
const sessionTreeIndexes = new WeakMap<SessionSnapshot[], SessionTreeIndex>()

/** Id lookup + parent → children lists for a sessions array, built once
 *  per array. The cost roll-ups run inside selectors on every store
 *  update; walking ~1.5k sessions once per descendant there cost ~1ms a
 *  call on a 90-sub-agent session. */
export function sessionTreeIndex(sessions: SessionSnapshot[]): SessionTreeIndex {
  let index = sessionTreeIndexes.get(sessions)
  if (index) return index
  const byId = new Map<string, SessionSnapshot>()
  const childrenOf = new Map<string, string[]>()
  for (const s of sessions) {
    if (!byId.has(s.id)) byId.set(s.id, s)
    if (!s.parentSessionId) continue
    const kids = childrenOf.get(s.parentSessionId)
    if (kids) kids.push(s.id)
    else childrenOf.set(s.parentSessionId, [s.id])
  }
  index = { byId, childrenOf }
  sessionTreeIndexes.set(sessions, index)
  return index
}

/** A Slack session, or a sub-agent under one. The gateway runs and saves
 *  those; the app only shows them. */
export function isInSlackThread(sessions: SessionSnapshot[], sessionId: string): boolean {
  const byId = new Map(sessions.map((s) => [s.id, s]))
  let id: string | undefined = sessionId
  for (let depth = 0; id && depth < 32; depth += 1) {
    const s = byId.get(id)
    if (id.startsWith('freyja:') || s?.agentType === 'gateway-slack') return true
    id = s?.parentSessionId
  }
  return false
}

/** A scheduled job's session, or a sub-agent under one. The process that
 *  owns the scheduler's tick runs and saves those, which may be the app's
 *  bridge or another. */
function isInScheduledJob(sessions: SessionSnapshot[], sessionId: string): boolean {
  const byId = new Map(sessions.map((s) => [s.id, s]))
  let id: string | undefined = sessionId
  for (let depth = 0; id && depth < 32; depth += 1) {
    if (id.startsWith('scheduler:')) return true
    id = byId.get(id)?.parentSessionId
  }
  return false
}

/** Deletes of a scheduled job's session waiting for the bridge to say
 *  whether it deleted the files or kept them (`session_deleted`), with how
 *  many sub-agents went with each. */
const pendingJobDeletes = new Map<string, number>()

/** Where the view goes when the session on screen is deleted: its parent
 *  when a sub-agent goes alone, else the last session viewed, else the
 *  newest top-level session left. Null when every session goes. */
function deleteFallbackSession(
  state: HarnessState,
  deletedId: string,
  idsToDelete: Set<string>,
): string | null {
  const { byId } = sessionTreeIndex(state.sessions)
  const usable = (id: string | undefined): id is string =>
    !!id && !idsToDelete.has(id) && byId.has(id)
  const parent = byId.get(deletedId)?.parentSessionId
  if (usable(parent)) return parent
  const recent = state.sessionMRU.find(usable)
  if (recent) return recent
  let newest: SessionSnapshot | null = null
  for (const s of state.sessions) {
    if (s.parentSessionId || !usable(s.id)) continue
    if (!newest || s.updatedAt > newest.updatedAt) newest = s
  }
  return newest?.id ?? null
}

/** The session whose goal the dashboard's judge controls act on: the
 *  mission it shows, which is the parent when a worker or judge
 *  sub-session is on screen. The controls wrote to that sub-session. */
function goalSessionId(state: HarnessState): string {
  const active = sessionTreeIndex(state.sessions).byId.get(state.activeSessionId)
  return active?.parentSessionId ?? state.activeSessionId
}

function deletedToast(subagents: number): string {
  if (subagents === 0) return 'Session deleted'
  const noun = subagents === 1 ? 'subagent' : 'subagents'
  return `Session deleted — ${subagents} ${noun} also removed`
}

/** True when the bridge may refuse a message typed for `sessionId`
 *  (`send_refused`): a Slack session's, or a sub-agent's under one, goes to
 *  the gateway; a sub-agent's may have nothing saved to resume; a scheduled
 *  job's session runs in the background scheduler. A desktop session's
 *  never is, so its attachments are not kept twice for as long as its
 *  bubble stays. */
function sendMayBeRefused(sessions: SessionSnapshot[], sessionId: string): boolean {
  if (sessionId.startsWith('scheduler:') || sessionId.startsWith('sub_')) return true
  if (sessions.some((s) => s.id === sessionId && s.parentSessionId)) return true
  return isInSlackThread(sessions, sessionId)
}

/** Walk the parent-child session graph and return every descendant id of
 *  `parentId`, in BFS order. Used to enumerate which subagent transcripts
 *  the bridge should clone alongside the parent during a branch. */
export function collectDescendantSessionIds(
  sessions: SessionSnapshot[],
  parentId: string,
): string[] {
  const { childrenOf } = sessionTreeIndex(sessions)
  const out: string[] = []
  const queue: string[] = [parentId]
  const seen = new Set<string>([parentId])
  for (let i = 0; i < queue.length; i += 1) {
    for (const id of childrenOf.get(queue[i]) ?? []) {
      if (seen.has(id)) continue
      seen.add(id)
      out.push(id)
      queue.push(id)
    }
  }
  return out
}

/** Deep-copy `obj`, replacing every string that exactly equals an old
 *  session id with its new id (keys included — `subagents` and
 *  `kanbanCards` are keyed by id). Mirrors the bridge's `remap_ids` so
 *  the fork's UI slice and its on-disk files agree about who is who. */
export function remapIdsDeep<T>(obj: T, remap: Record<string, string>): T {
  const table = new Map(Object.entries(remap))
  if (table.size === 0) return obj
  const walk = (v: unknown): unknown => {
    if (typeof v === 'string') return table.get(v) ?? v
    if (Array.isArray(v)) return v.map(walk)
    if (v && typeof v === 'object') {
      const out: Record<string, unknown> = {}
      for (const [k, val] of Object.entries(v as Record<string, unknown>)) {
        out[table.get(k) ?? k] = walk(val)
      }
      return out
    }
    return v
  }
  return walk(obj) as T
}

/** Build the UI slice for a forked session from its source slice.
 *  With `cutoffMs`, every timestamped record at/after the cutoff is
 *  dropped (branch-before-message); without it the slice is copied
 *  whole (fork at current point). Compaction events are held to
 *  `compactionRecordsUntil` instead when given: the bridge sets it past
 *  the cutoff when the fork keeps a summary made after the anchor.
 *  Sub-agent cards survive only for children the bridge actually
 *  cloned (present in `remap`), and all ids are rewritten to the
 *  fork's. Kanban cards are `kanbanCards` when given: the board the
 *  bridge replayed from the journal rows it kept, so they stop at the
 *  cut too. Streaming state is reset — a fork is never mid-turn. */
export function forkSliceForBranch(
  source: SessionSlice,
  remap: Record<string, string>,
  cutoffMs: number | null,
  compactionRecordsUntil: number | null = null,
  kanbanCards: Array<Record<string, unknown>> | null = null,
): SessionSlice {
  const before = (t: number | undefined) =>
    cutoffMs == null || typeof t !== 'number' || t < cutoffMs
  const recordBefore = (t: number | undefined) =>
    cutoffMs == null || typeof t !== 'number' || t < (compactionRecordsUntil ?? cutoffMs)
  const toolCalls: SessionSlice['toolCalls'] = {}
  for (const [id, tc] of Object.entries(source.toolCalls)) {
    if (before(tc.startedAt)) toolCalls[id] = tc
  }
  const subagents: SessionSlice['subagents'] = {}
  const subagentOrder: string[] = []
  const subagentIds = [
    ...source.subagentOrder,
    ...Object.keys(source.subagents).filter((id) => !source.subagentOrder.includes(id)),
  ]
  for (const id of subagentIds) {
    const rec = source.subagents[id]
    if (!rec || typeof remap[id] !== 'string') continue
    subagents[id] = rec
    subagentOrder.push(id)
  }
  const widgets: SessionSlice['widgets'] = {}
  for (const [id, w] of Object.entries(source.widgets)) {
    if (before(w.createdAt)) widgets[id] = w
  }
  const forked: SessionSlice = {
    ...source,
    messages: source.messages.filter((m) => before(m.createdAt)),
    currentStreamingMessageId: null,
    currentTurnId: null,
    thinking: '',
    isStreaming: false,
    toolCalls,
    toolCallOrder: source.toolCallOrder.filter((id) => id in toolCalls),
    fileChanges: source.fileChanges.filter((f) => before(f.createdAt)),
    subagents,
    subagentOrder,
    systemEvents: source.systemEvents.filter((e) =>
      e.subtype.startsWith('compaction_') ? recordBefore(e.at) : before(e.at),
    ),
    kanbanCards: kanbanCards
      ? Object.fromEntries(kanbanCards.map((task) => [String(task.id), task]))
      : source.kanbanCards,
    busMessages: source.busMessages.filter((b) => before(b.timestamp)),
    inboxEvents: source.inboxEvents.filter((e) => before(e.timestamp)),
    artifacts: source.artifacts.filter((a) => before(a.createdAt)),
    widgets,
    harnessSessionId: undefined,
    // Spend is per session, and the fork has spent nothing yet: its
    // bridge session starts a fresh cost accumulator, so the renderer
    // must too or the sidebar / title bar / receipt show the source's
    // bill until the fork's first turn. The context-size fields stay —
    // the fork carries the same transcript.
    usage: {
      ...source.usage,
      totalInputTokens: 0,
      totalOutputTokens: 0,
      totalCacheReadTokens: 0,
      totalCacheWriteTokens: 0,
      totalCost: 0,
    },
  }
  return remapIdsDeep(forked, remap)
}

/** The set of session IDs the activity-panel should scope to: the
 *  active session itself plus all transitive descendants (sub-agents,
 *  their sub-agents, etc.). Returns null when there's no active session.
 *
 *  Used by SkillCandidatesPanel + DrafterRunsPanel to filter their
 *  globally-fed lists (drafter runs, pending / learned / rejected
 *  candidates all live on disk across every session) down to "what this
 *  session tree did" — the right panel is meant to be session-scoped,
 *  not global. */
export function activeSessionScope(
  activeId: string | undefined | null,
  sessions: SessionSnapshot[],
): Set<string> | null {
  if (!activeId) return null
  const scope = new Set<string>([activeId])
  for (const id of collectDescendantSessionIds(sessions, activeId)) {
    scope.add(id)
  }
  return scope
}

/** Best-known cumulative cost for a session: live `slice.usage.totalCost`
 *  when the session is loaded, otherwise the snapshot's persisted
 *  `totalCost` so unloaded subagents still contribute their tracked
 *  spend. Returns 0 when neither source has it. */
function costForSessionId(state: HarnessState, sessionId: string): number {
  const snapshot = sessionTreeIndex(state.sessions).byId.get(sessionId)
  if (state.activeSessionId === sessionId) {
    return state.usage?.totalCost ?? snapshot?.totalCost ?? 0
  }
  const archive = state.sessionArchive[sessionId]
  if (archive?.usage?.totalCost != null) return archive.usage.totalCost
  return snapshot?.totalCost ?? 0
}

/** Per-session cost rows for a session tree: the session itself first,
 *  then every descendant sub-agent session with its own tracked spend.
 *  Used by the session receipt to show total-first-then-breakdown. */
export function sessionCostBreakdown(
  state: HarnessState,
  sessionId: string,
): Array<{ id: string; title: string; cost: number; isRoot: boolean }> {
  const rows = [
    {
      id: sessionId,
      title: 'this session',
      cost: costForSessionId(state, sessionId),
      isRoot: true,
    },
  ]
  for (const id of collectDescendantSessionIds(state.sessions, sessionId)) {
    const snap = sessionTreeIndex(state.sessions).byId.get(id)
    rows.push({
      id,
      title: snap?.title || id,
      cost: costForSessionId(state, id),
      isRoot: false,
    })
  }
  return rows
}

/** Sum a session's own cost with the cost of every descendant subagent.
 *  Used by the activity panel so the "session spend" for a parent
 *  reflects total work (parent + spawned agents + nested subagents). */
export function aggregateSessionCost(
  state: HarnessState,
  sessionId: string,
): number {
  let total = costForSessionId(state, sessionId)
  for (const descendantId of collectDescendantSessionIds(
    state.sessions,
    sessionId,
  )) {
    total += costForSessionId(state, descendantId)
  }
  return total
}

/** Re-encode an image down to fit under the LLM provider's image cap.
 *  Tries progressively smaller (max-dim, JPEG-quality) settings until
 *  the raw byte size lands under `targetBytes`. Returns null on failure
 *  so the caller can fall back to the original blob.
 *
 *  Anthropic's API caps each image's base64 STRING at 5 MiB; raw bytes
 *  inflate ~33% as base64, so a 3.5 MiB raw target gives ~10% headroom
 *  on the 5 MiB ceiling. Always re-encodes as JPEG (PNGs are what blow
 *  past the cap when screenshots carry alpha + lossless compression). */
async function downscaleImageForLLM(
  file: File | Blob,
  targetBytes = 3_500_000,
): Promise<{ bytes: Uint8Array; mimeType: string } | null> {
  let url: string | null = null
  try {
    url = URL.createObjectURL(file)
    const img = new Image()
    await new Promise<void>((resolve, reject) => {
      img.onload = () => resolve()
      img.onerror = () => reject(new Error('image decode failed'))
      img.src = url!
    })
    const attempts: Array<[number, number]> = [
      [2400, 0.88],
      [1800, 0.85],
      [1400, 0.82],
      [1100, 0.78],
      [900, 0.75],
      [720, 0.72],
    ]
    let lastResult: { bytes: Uint8Array; mimeType: string } | null = null
    for (const [maxDim, quality] of attempts) {
      const scale = Math.min(1, maxDim / Math.max(img.width || 1, img.height || 1))
      const w = Math.max(1, Math.round((img.width || 1) * scale))
      const h = Math.max(1, Math.round((img.height || 1) * scale))
      const canvas = document.createElement('canvas')
      canvas.width = w
      canvas.height = h
      const ctx = canvas.getContext('2d')
      if (!ctx) continue
      ctx.drawImage(img, 0, 0, w, h)
      const blob = await new Promise<Blob | null>((resolve) =>
        canvas.toBlob(resolve, 'image/jpeg', quality),
      )
      if (!blob) continue
      const buf = new Uint8Array(await blob.arrayBuffer())
      lastResult = { bytes: buf, mimeType: 'image/jpeg' }
      if (buf.length <= targetBytes) return lastResult
    }
    // Last resort — return the smallest attempt even if still over.
    return lastResult
  } catch {
    return null
  } finally {
    if (url) URL.revokeObjectURL(url)
  }
}

// Renderer-side fallback for `usage.contextWindow` before the bridge
// has sent its first usage event. Read by contextWindowFor() below;
// the activity panel's `REQUEST CONTEXT N/M` denominator uses this
// until the bridge takes over. See docs/ADDING-A-MODEL.md — keep in
// sync with engine/constants.py and bridge/freyja_bridge.py
// (AVAILABLE_MODELS). A missing entry falls back to 200k and shows
// the wrong denominator on cold start.
const MODEL_CONTEXT_WINDOWS: Record<string, number> = {
  // Fable 5
  'claude-fable-5-2': 1_000_000,
  'claude-fable-5-2-fast': 1_000_000,
  'claude-fable-5-1': 1_000_000,
  'claude-fable-5': 1_000_000,
  // Claude 5.6
  'claude-opus-5-6': 1_000_000,
  'claude-sonnet-5-6': 1_000_000,
  // Claude 5.5
  'claude-opus-5-5': 1_000_000,
  'claude-opus-5-5-fast': 1_000_000,
  // Claude Sonnet 5.5
  'claude-sonnet-5-5': 1_000_000,
  // Claude 4.8
  'claude-opus-4-8': 1_000_000,
  // Claude 4.7
  'claude-opus-4-7': 1_000_000,
  // Claude 5
  'claude-sonnet-5': 1_000_000,
  // Claude 4.6
  'claude-opus-4-6': 1_000_000,
  'claude-sonnet-4-6': 1_000_000,
  // Claude Haiku 5.5
  'claude-haiku-5-5': 1_000_000,
  // Claude 4.5 / 4
  'claude-haiku-4-5': 200_000,
  'claude-opus-4-5': 200_000,
  'claude-sonnet-4': 200_000,
  'claude-opus-4': 200_000,
  // OpenAI
  'gpt-6.3-astra': 1_050_000,
  'gpt-6.2-astra': 1_050_000,
  'gpt-6.2-sol': 1_050_000,
  'gpt-6.2-astra-ultrafast': 1_050_000,
  'gpt-6.2-sol-ultrafast': 1_050_000,
  'gpt-6.1-terra': 1_050_000,
  'gpt-6-astra': 1_050_000,
  'gpt-6-astra-ultrafast': 1_050_000,
  'gpt-6.1-sol': 1_050_000,
  'gpt-6.1-sol-ultrafast': 1_050_000,
  'gpt-6-luna': 1_050_000,
  'gpt-5.6-sol': 1_050_000,
  'gpt-5.6-terra': 1_050_000,
  'gpt-5.6-luna': 1_050_000,
  'gpt-5.5': 1_050_000,
  'gpt-5.4': 1_050_000,
  'gpt-5.4-pro': 1_050_000,
  'gpt-5.4-mini': 400_000,
  'gpt-4-turbo': 128_000,
  // Keep these in sync with engine/providers.py MODEL_META.
  // Previously anything not listed here silently defaulted to 200k,
  // so zai-glm-4.7 sessions showed `ctx X/200k` while the actual
  // Cerebras context window is 131k — compaction triggers felt
  // "wrong" because the UI denominator didn't match the provider.
  'deepseek-v4p1-flash': 1_048_576,
  'minimax-m3': 524_288,
  'minimax-m3.1-flash': 1_040_000,
  'kimi-k3.1-pro': 1_048_576,
  'kimi-k3': 1_048_576,
  'kimi-k3-fast': 1_048_576,
  // Z.ai first-party (+ the same models via Fireworks)
  'glm-5.3': 1_048_576,
  'glm-5.3-flash': 1_048_576,
  'glm-5.3-fireworks': 1_048_576,
  'glm-5.3-flash-fireworks': 1_048_576,
  // Google Gemini (keep in sync with engine/providers.py MODEL_REGISTRY).
  // These were missing here, so gemini-* sessions showed `ctx N/200k` while
  // the real window is ~1M — the dashboard denominator (not the provider /
  // compaction, which read the registry) was wrong.
  'gemini-4-neon': 1_048_576,
  'gemini-4-carbon': 1_048_576,
  'gemini-4-hydrogen': 1_048_576,
  'gemini-4-argon': 1_048_576,
  'gemini-3.1-pro-preview': 1_048_576,
  'gemini-3.8-flash': 1_048_576,
  'gemini-3.6-flash': 1_048_576,
  'gemini-3.5-flash-lite': 1_048_576,
  'gemini-3.1-flash-lite': 1_048_576,
}

function contextWindowFor(model: string): number {
  return MODEL_CONTEXT_WINDOWS[model] ?? 200_000
}

// Renderer-side fallback for reasoning capability when the bridge
// hasn't sent its `ready` event yet. See docs/ADDING-A-MODEL.md —
// keep in sync with bridge/freyja_bridge.py:MODEL_REASONING_META.
const MODEL_REASONING_FALLBACKS: Record<string, { levels: string[]; defaultLevel: string }> = {
  // Fable tiers: thinking is always on, so there is no 'none' rung.
  'claude-fable-5-2': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'claude-fable-5-2-fast': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'claude-fable-5-1': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'claude-fable-5': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  // The 5.6 pair: no 'none' rung on either, unlike Sonnet 5.5.
  'claude-opus-5-6': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'claude-sonnet-5-6': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  // Opus 5.5: no 'none' rung — thinking cannot be disabled on this model.
  'claude-opus-5-5': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'claude-opus-5-5-fast': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'claude-opus-4-8': { levels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'claude-opus-4-7': { levels: ['auto'], defaultLevel: 'auto' },
  'claude-opus-4-6': { levels: ['none', 'low', 'medium', 'high', 'max'], defaultLevel: 'max' },
  // Sonnet 5.5 keeps 'none', but it means between_tools (no up-front
  // thinking) rather than an omitted thinking field — see the bridge's
  // MODEL_REASONING_META comment.
  'claude-sonnet-5-5': { levels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'claude-sonnet-5': { levels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'claude-sonnet-4-6': { levels: ['none', 'low', 'medium', 'high'], defaultLevel: 'high' },
  // Haiku 5.5: 'none' is sent as thinking {type: 'disabled'}.
  'claude-haiku-5-5': { levels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'claude-haiku-4-5': { levels: ['none', 'low', 'medium', 'high'], defaultLevel: 'high' },
  'claude-opus-4-5': { levels: ['none', 'low', 'medium', 'high'], defaultLevel: 'high' },
  // Astra: no 'none' or 'minimal' rung. The GPT-6.2 pair and 6.3 Astra keep
  // that ladder.
  'gpt-6.3-astra': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'gpt-6.2-astra': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'gpt-6.2-sol': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-6.2-astra-ultrafast': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'gpt-6.2-sol-ultrafast': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-6.1-terra': { levels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-6-astra': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'gpt-6-astra-ultrafast': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'gpt-6.1-sol': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-6.1-sol-ultrafast': { levels: ['low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-6-luna': { levels: ['none', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-5.6-sol': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'high' },
  'gpt-5.6-terra': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'medium' },
  'gpt-5.6-luna': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'], defaultLevel: 'low' },
  'gpt-5.5': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], defaultLevel: 'high' },
  'gpt-5.4': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], defaultLevel: 'high' },
  'gpt-5.4-pro': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], defaultLevel: 'high' },
  'gpt-5.4-mini': { levels: ['none', 'minimal', 'low', 'medium', 'high', 'xhigh'], defaultLevel: 'medium' },
  'deepseek-v4p1-flash': { levels: ['none', 'low', 'medium', 'high', 'max'], defaultLevel: 'high' },
  'kimi-k3.1-pro': { levels: ['none', 'low', 'medium', 'high', 'max'], defaultLevel: 'high' },
  'kimi-k3': { levels: ['none', 'low', 'medium', 'high', 'max'], defaultLevel: 'high' },
  'kimi-k3-fast': { levels: ['none', 'low', 'medium', 'high', 'max'], defaultLevel: 'high' },
  'minimax-m3': { levels: ['low', 'medium', 'high'], defaultLevel: 'medium' },
  'minimax-m3.1-flash': { levels: ['none', 'low', 'medium', 'high', 'max'], defaultLevel: 'medium' },
  // GLM 5.3 family — reasoning is mandatory (no 'none' rung), on both
  // the Z.ai and Fireworks routes.
  'glm-5.3': { levels: ['low', 'high', 'max'], defaultLevel: 'high' },
  'glm-5.3-flash': { levels: ['low', 'high', 'max'], defaultLevel: 'high' },
  'glm-5.3-fireworks': { levels: ['low', 'high', 'max'], defaultLevel: 'high' },
  'glm-5.3-flash-fireworks': { levels: ['low', 'high', 'max'], defaultLevel: 'high' },
  // Google Gemini (keep in sync with bridge MODEL_REASONING_META).
  'gemini-4-argon': { levels: ['low', 'medium', 'high'], defaultLevel: 'medium' },
  'gemini-4-carbon': { levels: ['low', 'medium', 'high'], defaultLevel: 'medium' },
  // Neon and Hydrogen are the Geminis with an 'xhigh' rung.
  'gemini-4-neon': { levels: ['low', 'medium', 'high', 'xhigh'], defaultLevel: 'high' },
  'gemini-4-hydrogen': { levels: ['low', 'medium', 'high', 'xhigh'], defaultLevel: 'high' },
  // 3.1 Pro rejects MINIMAL (400), so it has no 'minimal' rung.
  'gemini-3.1-pro-preview': { levels: ['low', 'medium', 'high'], defaultLevel: 'high' },
  'gemini-3.8-flash': { levels: ['low', 'medium', 'high'], defaultLevel: 'medium' },
  'gemini-3.6-flash': { levels: ['minimal', 'low', 'medium', 'high'], defaultLevel: 'medium' },
  'gemini-3.5-flash-lite': { levels: ['minimal', 'low', 'medium', 'high'], defaultLevel: 'low' },
  'gemini-3.1-flash-lite': { levels: ['minimal', 'low', 'medium', 'high'], defaultLevel: 'low' },
}

function modelChoiceFor(model: string, models: ModelChoice[] = []): ModelChoice | undefined {
  return models.find((m) => m.id === model)
}

function reasoningLevelsFor(model: string, models: ModelChoice[] = []): string[] {
  const choice = modelChoiceFor(model, models)
  if (choice?.reasoningLevels?.length) return choice.reasoningLevels
  return MODEL_REASONING_FALLBACKS[model]?.levels ?? []
}

function defaultReasoningFor(model: string, models: ModelChoice[] = []): string {
  const choice = modelChoiceFor(model, models)
  const fallback = MODEL_REASONING_FALLBACKS[model]
  const levels = reasoningLevelsFor(model, models)
  if (levels.length === 0 || choice?.reasoningMode === 'none') return 'none'
  const candidate = choice?.reasoningDefault || fallback?.defaultLevel || levels[0] || 'none'
  return levels.includes(candidate) ? candidate : levels[0]
}

function normalizeReasoningFor(
  model: string,
  reasoningLevel: string | undefined,
  models: ModelChoice[] = [],
): string {
  const levels = reasoningLevelsFor(model, models)
  if (levels.length === 0) return 'none'
  const normalized = (reasoningLevel || defaultReasoningFor(model, models)).toLowerCase()
  if (normalized === 'off' && levels.includes('none')) return 'none'
  if (levels.includes(normalized)) return normalized
  return defaultReasoningFor(model, models)
}

function normalizeCoordinationStrategy(value?: string | null): CoordinationStrategy {
  if (value === 'kanban' || value === 'bus' || value === 'goal') return value
  // Former isolated-mode aliases — all redirect to bus
  if (value === 'isolated' || value === 'solo' || value === 'delegate' || value === 'tasks' || value === 'task') return 'bus'
  if (value === 'board') return 'kanban'
  if (value === 'goals' || value === 'goal-loop' || value === 'ralph') return 'goal'
  return 'bus'
}

function emptySlice(
  model: string = 'glm-5.3-fireworks',
  reasoningLevel?: string,
  models: ModelChoice[] = [],
  coordinationStrategy: CoordinationStrategy = 'bus',
  runtime: import('@shared/events').SessionRuntime = 'native',
): SessionSlice {
  const normalizedReasoning = normalizeReasoningFor(model, reasoningLevel, models)
  return {
    messages: [],
    currentStreamingMessageId: null,
    currentTurnId: null,
    thinking: '',
    isStreaming: false,
    toolCalls: {},
    toolCallOrder: [],
    fileChanges: [],
    subagents: {},
    subagentOrder: [],
    usage: {
      currentContextTokens: 0,
      totalInputTokens: 0,
      totalOutputTokens: 0,
      totalCacheReadTokens: 0,
      totalCacheWriteTokens: 0,
      totalCost: 0,
      lastTurnInputTokens: 0,
      lastTurnOutputTokens: 0,
      contextWindow: contextWindowFor(model),
    },
    systemEvents: [],
    kanbanCards: {},
    busMessages: [],
    inboxEvents: [],
    artifacts: [],
    widgets: {},
    autoDispatchEnabled: false,
    model,
    reasoningLevel: normalizedReasoning,
    coordinationStrategy: normalizeCoordinationStrategy(coordinationStrategy),
    runtime,
    // Named, so spreading a fresh slice over the state clears the old one's.
    lastEventSeq: undefined,
  }
}

function emptyState(): HarnessState {
  const bootId = 'session-boot'
  return {
    ...emptySlice(),
    mode: 'error',
    modeDetail: 'initializing',
    ready: false,
    activeSessionId: bootId,
    sessions: [
      {
        id: bootId,
        title: 'Current session',
        workspace: '',
        model: 'glm-5.3-fireworks',
        reasoningLevel: defaultReasoningFor('glm-5.3-fireworks'),
        coordinationStrategy: 'bus',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        messageCount: 0,
        totalInputTokens: 0,
        totalOutputTokens: 0,
        cacheReadTokens: 0,
      },
    ],
    sessionArchive: {},
    sessionMRU: [],
    sessionPanes: [{ id: 'pane-main', sessionId: bootId, createdAt: Date.now() }],
    activePaneId: 'pane-main',
    skills: {},
    memories: {},
    logs: [],
    toolCatalog: {},
    availableModels: [],
    availableHarnesses: [],
    fileMatches: [],
    fileQuery: '',
    permissionQueue: [],
    skillCandidateQueue: [],
    dismissedSkillCandidates: new Set<string>(),
    drafterActivity: {},
    drafterRuns: [],
    skillRollups: {},
    skillCandidatesCache: null,
    skillRejectedCache: null,
    skillPromotedCache: null,
    pendingAttachments: [],
    appshotHotkeyLabel: null,
    composerFocusNonce: 0,
    pendingFollowups: {},
    inputDraft: '',
    commandPaletteOpen: false,
    commandPaletteQuery: null,
    missionDashboardOpen: false,
    missionDashboardTab: 'overview',
    missionDashboardFocusTaskId: null,
    metricsDashboardOpen: false,
    artifactsBrowserOpen: false,
    artifactsBrowserFocusPath: null,
    morningRoomOpen: false,
    recallDrawer: { open: false, query: '' },
    modelPickerOpen: false,
    slackSetupOpen: false,
    activeSubagentId: null,
    focusedPanel: 'conversation',
    debugOpen: false,
    settingsOpen: false,
    sidebarCollapsed:
      (typeof localStorage !== 'undefined' &&
        localStorage.getItem('ah.sidebarCollapsed') === '1') || false,
    activityPanelCollapsed:
      (typeof localStorage !== 'undefined' &&
        localStorage.getItem('ah.activityPanelCollapsed') === '1') || false,
    focusMode: false,
    preFocusPanelState: null,
    focusedToolCallId: null,
    focusedToolCallSerial: 0,
    activityPanelWidth: (() => {
      if (typeof localStorage === 'undefined') return 320
      const raw = localStorage.getItem('ah.activityPanelWidth')
      const parsed = raw ? parseInt(raw, 10) : NaN
      // Clamp to a sane range so a stale/corrupt value can't render
      // the panel unusable.
      if (!Number.isFinite(parsed)) return 320
      return Math.max(260, Math.min(900, parsed))
    })(),
    sidebarWidth: (() => {
      if (typeof localStorage === 'undefined') return 256
      const raw = localStorage.getItem('ah.sidebarWidth')
      const parsed = raw ? parseInt(raw, 10) : NaN
      if (!Number.isFinite(parsed)) return 256
      return Math.max(220, Math.min(640, parsed))
    })(),
    settings: {
      version: 1,
      permissions: { autoApprove: 'low' },
      computer: {
        enabled: false,
        wizardState: 'never',
        allowlist: [],
        blocklist: [
          'com.agilebits.onepassword7',
          'com.agilebits.onepassword8',
          'com.apple.keychainaccess',
          'com.bitwarden.desktop',
          'com.lastpass.LastPass',
          'com.dashlane.mac',
        ],
        maxStepsDefault: 60,
        showScreenshotsInline: true,
      },
      appearance: { theme: 'system' },
      island: { enabled: true, notchWidth: null },
    },
    toast: null,
    computerSessions: {},
    computerActive: false,
    computerWizardOpen: false,
    mcp: {
      servers: [],
      lastResults: {},
      pendingLogins: {},
      elicitations: [],
      statusAt: 0,
    },
  }
}

/** Pull the slice fields out of a HarnessState. */
function sliceFromState(s: HarnessState): SessionSlice {
  return {
    messages: s.messages,
    currentStreamingMessageId: s.currentStreamingMessageId,
    currentTurnId: s.currentTurnId,
    thinking: s.thinking,
    isStreaming: s.isStreaming,
    toolCalls: s.toolCalls,
    toolCallOrder: s.toolCallOrder,
    fileChanges: s.fileChanges,
    subagents: s.subagents,
    subagentOrder: s.subagentOrder,
    usage: s.usage,
    systemEvents: s.systemEvents,
    kanbanCards: s.kanbanCards,
    busMessages: s.busMessages,
    inboxEvents: s.inboxEvents,
    artifacts: s.artifacts,
    widgets: s.widgets,
    autoDispatchEnabled: s.autoDispatchEnabled,
    model: s.model,
    reasoningLevel: s.reasoningLevel,
    coordinationStrategy: s.coordinationStrategy,
    runtime: s.runtime,
    harnessSessionId: s.harnessSessionId,
    harnessModel: s.harnessModel,
    systemPrompt: s.systemPrompt,
    lastEventSeq: s.lastEventSeq,
  }
}

const HARNESS_EVENTS = new Set(['session_switched', 'harness_session_ready', 'harness_session_recreated', 'harness_model'])
const RUNTIMES = new Set<string>(['native', 'claude_code', 'codex_app_server'])

/**
 * The runtime a session runs on, its harness thread and the harness's
 * model, as the session's own system events last reported them.
 *
 * The bridge echoes the runtime and thread on every switch and names a new
 * thread when it opens one, but the saved fields went stale: a Codex
 * session saved itself as `native` and kept the id of a thread Codex had
 * replaced, so the next restart would have moved it to Freyja's own loop,
 * or back to the old thread. The events are kept with the session, so a
 * saved session repairs itself on load.
 */
export function harnessFromEvents(events: readonly SystemEventRecord[] | undefined): {
  runtime?: import('@shared/events').SessionRuntime
  harnessSessionId?: string
  harnessModel?: { model: string; reasoningEffort?: string }
} {
  const out: ReturnType<typeof harnessFromEvents> = {}
  for (let i = (events?.length ?? 0) - 1; i >= 0; i--) {
    const e = events![i]
    if (!HARNESS_EVENTS.has(e.subtype)) continue
    const d = e.details ?? {}
    if (!out.runtime && typeof d.runtime === 'string' && RUNTIMES.has(d.runtime)) {
      out.runtime = d.runtime as import('@shared/events').SessionRuntime
    }
    if (!out.harnessSessionId && typeof d.harnessSessionId === 'string' && d.harnessSessionId) {
      out.harnessSessionId = d.harnessSessionId
    }
    if (!out.harnessModel && e.subtype === 'harness_model' && typeof d.model === 'string' && d.model) {
      out.harnessModel = {
        model: d.model,
        ...(typeof d.reasoningEffort === 'string' && d.reasoningEffort ? { reasoningEffort: d.reasoningEffort } : {}),
      }
    }
    if (out.runtime && out.harnessSessionId && out.harnessModel) break
  }
  return out
}

type PersistedSessionMetaPayload = {
  version: 1
  id: string
  title: string
  model: string
  reasoningLevel?: string
  coordinationStrategy?: CoordinationStrategy
  workspace: string
  createdAt: number
  updatedAt: number
  messageCount: number
  totalInputTokens: number
  totalOutputTokens: number
  cacheReadTokens: number
  totalCost?: number
  parentSessionId?: string
  childSessionIds?: string[]
  task?: string
  agentType?: string
  completed?: boolean
  completedAt?: number
  success?: boolean
  runtime?: import('@shared/events').SessionRuntime
  harnessSessionId?: string
}

type PersistedSessionPayload = PersistedSessionMetaPayload & {
  slice: SessionSlice
}

function sliceForSession(state: HarnessState, sessionId: string): SessionSlice | undefined {
  return sessionId === state.activeSessionId
    ? sliceFromState(state)
    : state.sessionArchive[sessionId]
}

// ─── Sub-agent records vs. the bridge ────────────────────────────────
// Sub-agents live only in the bridge process, but each session slice
// keeps (and persists) its own copy of their records. When the bridge
// dies those copies keep saying `running` forever. The bridge reports
// what is really running (`session_switched.details.runningSubagentIds`,
// and `subagents_snapshot` in reply to `list_subagents`); records it
// doesn't list are settled. Never settle on load alone: after a renderer
// reload the bridge is still alive and its children may be running.

const SUBAGENT_INTERRUPTED = 'Interrupted: the app restarted while this was running'

const isLiveSubagent = (rec: SubagentRecord) =>
  rec.state === 'running' || rec.state === 'pending'

/** The running sub-agent ids an event reports for its session, or null
 *  when the event doesn't carry them. */
function reportedRunningSubagents(ev: BridgeEvent): string[] | null {
  if (ev.type === 'subagents_snapshot') {
    return Array.isArray(ev.runningIds) ? ev.runningIds : null
  }
  if (ev.type === 'system_event' && ev.subtype === 'session_switched') {
    const ids = ev.details?.runningSubagentIds
    return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === 'string') : null
  }
  return null
}

/** Gateway sessions (Slack) run their sub-agents in the gateway daemon,
 *  which the local bridge knows nothing about — its answer can't settle
 *  them. */
function subagentsHostedElsewhere(state: HarnessState, sessionId: string): boolean {
  return (
    sessionId.startsWith('freyja:') ||
    state.sessions.find((s) => s.id === sessionId)?.agentType === 'gateway-slack'
  )
}

/** Sessions whose slice (active or archived) still shows a sub-agent as
 *  running — the ones worth asking the bridge about. */
function sessionsWithLiveSubagents(state: HarnessState): string[] {
  const ids: string[] = []
  const consider = (sessionId: string, slice: SessionSlice | undefined) => {
    if (!slice || subagentsHostedElsewhere(state, sessionId)) return
    if (Object.values(slice.subagents ?? {}).some(isLiveSubagent)) ids.push(sessionId)
  }
  consider(state.activeSessionId, sliceFromState(state))
  for (const [sessionId, slice] of Object.entries(state.sessionArchive)) {
    if (sessionId !== state.activeSessionId) consider(sessionId, slice)
  }
  return ids
}

/** Ask the bridge which of a session's sub-agents are really running.
 *  The reply (`subagents_snapshot`) settles the ones it no longer has. */
function requestSubagentSnapshot(sessionId: string): void {
  const api = (window as any).harness
  if (!sessionId || !api?.sendCommand) return
  Promise.resolve(api.sendCommand({ type: 'list_subagents', sessionId })).catch(() => {})
}

/** Settle `sessionId`'s sub-agent records that still say running but
 *  aren't in the bridge's `runningIds`: a child whose own completion
 *  already reached its session row takes that outcome; the rest failed
 *  with the bridge that ran them. Their session rows are marked
 *  completed so the sidebar stops spinning. Returns the state patch, or
 *  null when nothing changes. */
function settleStaleSubagents(
  state: HarnessState,
  sessionId: string,
  runningIds: string[],
): Partial<HarnessState> | null {
  const slice = sliceForSession(state, sessionId)
  if (!slice || subagentsHostedElsewhere(state, sessionId)) return null
  const running = new Set(runningIds)
  const settled = new Set<string>()
  const subagents = { ...slice.subagents }
  for (const rec of Object.values(slice.subagents ?? {})) {
    if (!isLiveSubagent(rec) || running.has(rec.id)) continue
    const row = state.sessions.find((s) => s.id === rec.id)
    subagents[rec.id] = row?.completed
      ? { ...rec, state: row.success ? 'done' : 'failed' }
      : { ...rec, state: 'failed', result: SUBAGENT_INTERRUPTED }
    settled.add(rec.id)
  }
  if (settled.size === 0) return null
  const now = Date.now()
  const sessions = state.sessions.map((s) =>
    settled.has(s.id) && !s.completed
      ? { ...s, completed: true, completedAt: now, success: false }
      : s,
  )
  return sessionId === state.activeSessionId
    ? { subagents, sessions }
    : {
        sessions,
        sessionArchive: { ...state.sessionArchive, [sessionId]: { ...slice, subagents } },
      }
}

function hasPersistableSessionState(
  session: SessionSnapshot,
  slice?: SessionSlice,
): boolean {
  const messageCount = slice?.messages.length ?? session.messageCount ?? 0
  return (
    messageCount > 0 ||
    !!slice?.isStreaming ||
    !!session.parentSessionId ||
    !!session.childSessionIds?.length ||
    !!session.task ||
    !!session.completed
  )
}

function persistedMetaFromSession(
  session: SessionSnapshot,
  slice?: SessionSlice,
): PersistedSessionMetaPayload {
  const usage = slice?.usage
  return {
    version: 1,
    id: session.id,
    title: session.title || 'Session',
    model: slice?.model || session.model,
    reasoningLevel: slice?.reasoningLevel || session.reasoningLevel,
    coordinationStrategy: normalizeCoordinationStrategy(
      slice?.coordinationStrategy || session.coordinationStrategy,
    ),
    workspace: session.workspace || '~/',
    createdAt: session.createdAt,
    updatedAt: session.updatedAt || Date.now(),
    messageCount: slice?.messages.length ?? session.messageCount ?? 0,
    totalInputTokens: usage?.totalInputTokens ?? session.totalInputTokens ?? 0,
    totalOutputTokens: usage?.totalOutputTokens ?? session.totalOutputTokens ?? 0,
    cacheReadTokens: usage?.totalCacheReadTokens ?? session.cacheReadTokens ?? 0,
    totalCost: usage?.totalCost ?? session.totalCost ?? 0,
    parentSessionId: session.parentSessionId,
    childSessionIds: session.childSessionIds,
    task: session.task,
    agentType: session.agentType,
    completed: session.completed,
    completedAt: session.completedAt,
    success: session.success,
    runtime: slice?.runtime ?? session.runtime,
    harnessSessionId: slice?.harnessSessionId ?? session.harnessSessionId,
  }
}

// The index rows the last successful save sent, by id (persistSessionIndex).
let indexRowsSent: Map<string, PersistedSessionMetaPayload> | null = null

/** Whether two index rows hold the same values. Arrays (childSessionIds)
 *  compare by element; other objects by their JSON. */
export function sameIndexRow(
  a: PersistedSessionMetaPayload | undefined,
  b: PersistedSessionMetaPayload,
): boolean {
  if (!a) return false
  const x = a as unknown as Record<string, unknown>
  const y = b as unknown as Record<string, unknown>
  const keys = new Set([...Object.keys(x), ...Object.keys(y)])
  for (const key of keys) {
    const u = x[key]
    const v = y[key]
    if (u === v) continue
    if (Array.isArray(u) && Array.isArray(v)) {
      if (u.length !== v.length || u.some((item, i) => item !== v[i])) return false
      continue
    }
    if (u && v && typeof u === 'object' && typeof v === 'object') {
      if (JSON.stringify(u) !== JSON.stringify(v)) return false
      continue
    }
    return false
  }
  return true
}

function persistedPayloadFromSession(
  session: SessionSnapshot,
  slice: SessionSlice,
): PersistedSessionPayload {
  return {
    ...persistedMetaFromSession(session, slice),
    slice: materializeFramesForPersistence(slice),
  }
}

function materializeFramesForPersistence(slice: SessionSlice): SessionSlice {
  let changed = false
  const toolCalls: Record<string, ToolCallRecord> = {}
  for (const [id, call] of Object.entries(slice.toolCalls)) {
    let nextCall = call
    if (call.frame) {
      const frame = getPersistableFrame(call.frame as FrameRef)
      if (frame && frame !== call.frame) {
        changed = true
        nextCall = { ...nextCall, frame }
      }
    }
    if (call.resultImages?.length) {
      const resultImages = call.resultImages
        .map((image) => {
          const frame = getPersistableFrame(image as FrameRef)
          return frame ? { ...frame, label: image.label } : image
        })
      if (resultImages.some((image, idx) => image !== call.resultImages?.[idx])) {
        changed = true
        nextCall = { ...nextCall, resultImages }
      }
    }
    toolCalls[id] = nextCall
  }
  return changed ? { ...slice, toolCalls } : slice
}

function normalizePersistedFrames(slice: SessionSlice): SessionSlice {
  const model = slice.model || 'claude-sonnet-5-5'
  const contextWindow = slice.usage?.contextWindow ?? contextWindowFor(model)
  const totalInputTokens = slice.usage?.totalInputTokens ?? 0
  const persistedContext = (slice.usage as any)?.currentContextTokens
  const currentContextTokens =
    typeof persistedContext === 'number'
      ? persistedContext
      : totalInputTokens > contextWindow
        ? 0
        : totalInputTokens
  slice = {
    ...slice,
    model,
    reasoningLevel: normalizeReasoningFor(model, slice.reasoningLevel),
    coordinationStrategy: normalizeCoordinationStrategy(slice.coordinationStrategy),
    fileChanges: slice.fileChanges ?? [],
    // Defensive default for sessions persisted before the durable
    // kanbanCards snapshot was introduced — load them as empty so
    // downstream consumers can `... ?? {}` cleanly.
    kanbanCards: slice.kanbanCards ?? {},
    widgets: slice.widgets ?? {},
    lastEventSeq: slice.lastEventSeq,
    usage: {
      ...slice.usage,
      currentContextTokens,
      totalInputTokens,
      totalOutputTokens: slice.usage?.totalOutputTokens ?? 0,
      totalCacheReadTokens: slice.usage?.totalCacheReadTokens ?? 0,
      totalCacheWriteTokens: slice.usage?.totalCacheWriteTokens ?? 0,
      totalCost: slice.usage?.totalCost ?? 0,
      lastTurnInputTokens: slice.usage?.lastTurnInputTokens ?? totalInputTokens,
      lastTurnOutputTokens: slice.usage?.lastTurnOutputTokens ?? 0,
      contextWindow,
    },
  }
  let changed = false
  const toolCalls: Record<string, ToolCallRecord> = {}
  for (const [id, call] of Object.entries(slice.toolCalls)) {
    const nextCall = normalizeToolCallFrames(call)
    if (nextCall !== call) changed = true
    toolCalls[id] = nextCall
  }
  return changed ? { ...slice, toolCalls } : slice
}

function normalizeToolCallFrames(call: ToolCallRecord): ToolCallRecord {
  let changed = false
  let nextCall = call
  const frame = normalizeFrame(call.frame as FrameRef | undefined)
  if (frame) retainFrame(frame)
  if (frame && frame !== call.frame) {
    changed = true
    nextCall = { ...nextCall, frame }
  }
  if (call.resultImages?.length) {
    const resultImages = call.resultImages.map((image) => {
      const frameRef = normalizeFrame(image as FrameRef | undefined)
      if (frameRef) retainFrame(frameRef)
      return frameRef ? { ...frameRef, label: image.label } : image
    })
    if (resultImages.some((image, idx) => image !== call.resultImages?.[idx])) {
      changed = true
      nextCall = { ...nextCall, resultImages }
    }
  }
  return changed ? nextCall : call
}

function releaseSliceFrames(slice?: SessionSlice): void {
  if (!slice) return
  for (const call of Object.values(slice.toolCalls)) {
    releaseFrame(call.frame as FrameRef | undefined)
    for (const image of call.resultImages ?? []) {
      releaseFrame(image as FrameRef | undefined)
    }
  }
}

function upsertArtifactsFromChangeSet(
  artifacts: ArtifactRecord[],
  changeSet: FileChangeSet,
  creator = 'parent',
  creatorLabel = 'Main agent',
): ArtifactRecord[] {
  let next = artifacts
  for (const file of changeSet.files) {
    const artifact: ArtifactRecord = {
      id: `${changeSet.id}:${file.path}`,
      path: file.path,
      filename: file.filename,
      creator,
      creatorLabel,
      createdAt: changeSet.createdAt || Date.now(),
      fileType: file.fileType,
      operation: file.operation,
      changeSetId: changeSet.id,
      toolCallId: changeSet.toolCallId,
      additions: file.additions,
      deletions: file.deletions,
      binary: file.binary,
      diffTruncated: file.diffTruncated,
    }
    const idx = next.findIndex((a) => a.path === file.path && a.creator === creator)
    if (idx === -1) {
      next = [...next, artifact]
    } else {
      next = next.map((a, i) =>
        i === idx
          ? {
              ...a,
              ...artifact,
              // Preserve the original id if this file was already visible
              // from an older heuristic artifact entry.
              id: a.id || artifact.id,
            }
          : a,
      )
    }
  }
  return next
}

/**
 * Pure function: fold a bridge event into a SessionSlice and return a new
 * slice. Used both for live updates (against the top-level slice) and for
 * cold updates to archived sessions.
 */
/** Put a follow-up's text back into the composer without clobbering
 *  whatever the operator has typed since. */
function restoreIntoDraft(draft: string, content: string): string {
  if (!content.trim()) return draft
  return draft.trim() ? `${content}\n\n${draft}` : content
}

/** Place an operator follow-up in the transcript at `createdAt`. If the
 *  renderer already shows it (sent while it looked idle, so it went in as
 *  an ordinary message), move that message to where it actually landed. */
function placeFollowupMessage(
  messages: Message[],
  item: { clientId?: string | null; messageId?: string | null; content?: string | null; force?: boolean },
  pending: PendingFollowup | undefined,
  createdAt: number,
  midTurn: boolean,
): Message[] {
  const id = item.clientId || item.messageId || nextId('msg')
  const idx = messages.findIndex((m) => m.id === id)
  const existing = idx >= 0 ? messages[idx] : undefined
  const text = pending?.content ?? item.content ?? ''
  const msg: Message = {
    ...(existing ?? {
      id,
      role: 'user' as const,
      parts: text ? [{ type: 'text' as const, text }] : [],
      attachments: pending?.attachments,
    }),
    createdAt,
    followup: { force: !!(item.force ?? pending?.force), midTurn },
  }
  const rest = idx >= 0 ? [...messages.slice(0, idx), ...messages.slice(idx + 1)] : messages
  return [...rest, msg]
}

function pendingFor(
  pending: PendingFollowup[] | undefined,
  clientId: string | null | undefined,
): PendingFollowup | undefined {
  if (!pending || !clientId) return undefined
  return pending.find((p) => p.clientId === clientId)
}

/** Events the slice reducer applies to a session's transcript. */
const TRANSCRIPT_EVENTS = new Set<string>([
  'bus_message', 'file_change_set', 'followups_promoted', 'inbox_event', 'inbox_injected',
  'message_appended', 'stream_reset', 'stream_start', 'subagent_done', 'subagent_spawn',
  'subagent_update', 'system_event', 'text_delta', 'thinking_delta', 'tool_input_delta',
  'tool_input_end', 'tool_result', 'tool_use_start', 'turn_complete', 'turn_start',
  'usage_snapshot', 'usage', 'widget_render',
])
function frameFromEvent(ev: Extract<BridgeEvent, { type: 'screenshot_frame' }>): FrameRef {
  return registerFrame({
    sha256: ev.pngSha256,
    pngBase64: ev.pngBase64,
    byteSize: ev.byteSize,
    mimeType: ev.mimeType ?? 'image/png',
    width: ev.width,
    height: ev.height,
    takenAt: ev.takenAt,
    reason: ev.reason,
  }, ev.sessionId)
}

/** Put a screenshot on the session's running tool call, so its chip shows it
 *  inline: the most recent running one, or the most recent of all, since the
 *  tool may have returned by the time its frame lands. */
function attachFrameToLatestTool(
  toolCalls: Record<string, ToolCallRecord>,
  toolCallOrder: string[],
  frame: FrameRef,
): Record<string, ToolCallRecord> {
  const newestFirst = [...toolCallOrder].reverse()
  const targetId = newestFirst.find((id) => toolCalls[id]?.status === 'running') ?? newestFirst[0]
  const target = targetId ? toolCalls[targetId] : undefined
  if (!targetId || !target) return toolCalls
  releaseFrame(target.frame as FrameRef | undefined)
  retainFrame(frame)
  return { ...toolCalls, [targetId]: { ...target, frame } }
}

/** Apply an event, and keep its number so a saved slice says what it holds. */
function foldEvent(slice: SessionSlice, ev: BridgeEvent): SessionSlice {
  const next = applyEventToSlice(slice, ev)
  if (ev._seq) next.lastEventSeq = Math.max(ev._seq, slice.lastEventSeq ?? 0)
  return next
}

/** Bring a slice read from disk up to date with the events its window never
 *  saved: it crashed, reloaded or closed during a turn. */
function foldMissedEvents(slice: SessionSlice, missed: BridgeEvent[]): SessionSlice {
  for (const ev of missed) {
    if (ev.type === 'screenshot_frame') {
      const toolCalls = attachFrameToLatestTool(slice.toolCalls, slice.toolCallOrder, frameFromEvent(ev))
      slice = { ...slice, toolCalls }
    } else if (TRANSCRIPT_EVENTS.has(ev.type)) {
      slice = foldEvent(slice, ev)
    }
  }
  return slice
}

/** The number of the last event each session read from disk came with. The
 *  bridge may have sent some of those here as well; they apply once. */
const loadedThroughSeq = new Map<string, number>()

/** Events held for a session whose saved transcript is loading. */
const eventsAwaitingLoad = new Map<string, BridgeEvent[]>()
/** Sessions whose saved transcript could not be read. Their events apply
 *  to an empty slice, which must then never be saved over the file. */
const unreadableSessions = new Set<string>()

function mustLoadBeforeApplying(state: HarnessState, sessionId: string, ev: BridgeEvent): boolean {
  if (!TRANSCRIPT_EVENTS.has(ev.type)) return false
  if (sessionId === state.activeSessionId || state.sessionArchive[sessionId]) return false
  if (unreadableSessions.has(sessionId)) return false
  const row = sessionTreeIndex(state.sessions).byId.get(sessionId)
  return !!row && (row.messageCount ?? 0) > 0
}

/** Reads of saved sessions now under way. A chat that is opened while its
 *  events arrive is asked for twice; two reads would end at different events,
 *  and the ones between them would show in only one of the copies. */
const sessionLoads = new Map<string, Promise<boolean>>()

async function readSessionIntoArchive(sessionId: string): Promise<boolean> {
  const api = (window as any).harness
  if (!api?.sessionLoad) return false
  const res = await api.sessionLoad(sessionId)
  if (!res?.ok || !res.session?.slice) return false
  const saved = normalizePersistedFrames(res.session.slice as SessionSlice)
  const missed: BridgeEvent[] = res.missed ?? []
  const slice = endTurnIfFromOldBridge(foldMissedEvents(saved, missed))
  // The one on screen (a fork reads its source again) goes by what it has
  // applied, not by this copy.
  if (slice.lastEventSeq && sessionId !== useHarness.getState().activeSessionId) {
    loadedThroughSeq.set(sessionId, slice.lastEventSeq)
  }
  useHarness.setState((prev) => ({
    sessionArchive: {
      ...prev.sessionArchive,
      [sessionId]: slice,
    },
    // Repair the snapshot row while we're here: rows hydrated from a
    // pre-totalCost index have no spend, which zeroes this session out
    // of every parent's cost roll-up.
    sessions: prev.sessions.map((row) =>
      row.id === sessionId && slice.usage?.totalCost != null
        ? { ...row, totalCost: slice.usage.totalCost }
        : row,
    ),
  }))
  if (missed.length > 0) {
    schedulePersistSession(sessionId)
    schedulePersistIndex()
  }
  return true
}

async function loadThenApply(sessionId: string): Promise<void> {
  let loaded = false
  try {
    loaded = await useHarness.getState().loadPersistedSessionIntoArchive(sessionId)
  } catch {
    loaded = false
  }
  if (!loaded && !useHarness.getState().sessionArchive[sessionId]) unreadableSessions.add(sessionId)
  const waiting = eventsAwaitingLoad.get(sessionId) ?? []
  eventsAwaitingLoad.delete(sessionId)
  batchStoreUpdates(() => {
    for (const ev of waiting) useHarness.getState().handleEvent(ev)
  })
  // The turn_complete that would have scheduled these saves may have
  // been among the held events.
  schedulePersistSession(sessionId)
  schedulePersistIndex()
}

/** When the running bridge said `ready`. A turn that began before it
 *  belongs to a bridge that is gone. 0 until the first `ready`. */
let bridgeReadyAt = 0

/** End a slice's turn as `turn_complete` would, settling its spinning
 *  tool chips with `reason`. */
function endTurn(slice: SessionSlice, reason: string): SessionSlice {
  const streamingId = slice.currentStreamingMessageId
  if (!slice.isStreaming && !streamingId) return slice
  const message = streamingId ? slice.messages.find((m) => m.id === streamingId) : undefined
  return {
    ...slice,
    messages: message
      ? slice.messages.map((m) =>
          m.id === streamingId ? { ...m, completedAt: m.completedAt ?? Date.now(), attemptMark: undefined } : m,
        )
      : slice.messages,
    toolCalls: settleUnfinishedTools(slice.toolCalls, message?.parts ?? [], reason),
    currentStreamingMessageId: null,
    currentTurnId: null,
    isStreaming: false,
  }
}

/** A slice read from disk that still says a turn is streaming, from a
 *  bridge that has since been replaced: nothing will ever end that turn. */
function endTurnIfFromOldBridge(slice: SessionSlice): SessionSlice {
  if (!bridgeReadyAt || (!slice.isStreaming && !slice.currentStreamingMessageId)) return slice
  const started = slice.messages.find((m) => m.id === slice.currentStreamingMessageId)?.createdAt ?? 0
  return started < bridgeReadyAt ? endTurn(slice, 'Not run: the app restarted') : slice
}

function endTurnsOfOldBridge<T extends HarnessState>(state: T): T {
  const reason = 'Not run: the bridge restarted'
  let sessionArchive = state.sessionArchive
  for (const [id, slice] of Object.entries(state.sessionArchive)) {
    const ended = endTurn(slice, reason)
    if (ended === slice) continue
    if (sessionArchive === state.sessionArchive) sessionArchive = { ...state.sessionArchive }
    sessionArchive[id] = ended
  }
  const active = sliceFromState(state)
  const ended = endTurn(active, reason)
  if (ended === active && sessionArchive === state.sessionArchive) return state
  return {
    ...state,
    sessionArchive,
    ...(ended === active
      ? {}
      : {
          messages: ended.messages,
          toolCalls: ended.toolCalls,
          currentStreamingMessageId: null,
          currentTurnId: null,
          isStreaming: false,
        }),
  }
}

/** The error each session last reported, until its next `turn_failed`. */
const sessionErrors = new Map<string, string>()

/** A session's `error` or a `turn_failed`: the message appended to the
 *  reply being streamed, and the turn ended as `turn_complete` ends it.
 *  No turn_complete follows a turn_failed, and the one that follows an
 *  error from run_turn's own handler finds the turn already over. */
function endTurnWithError(slice: SessionSlice, message: string): SessionSlice {
  const streamingId = slice.currentStreamingMessageId
  const messages = streamingId
    ? slice.messages.map((m) =>
        m.id === streamingId
          ? {
              ...m,
              parts: [...m.parts, { type: 'system', text: message, systemSubtype: 'error' } satisfies MessagePart],
            }
          : m,
      )
    : slice.messages
  return endTurn({ ...slice, messages }, 'Not run: the turn failed')
}

/** Close out tool chips in `parts` that are still running: `error` with
 *  `reason` as the result. Returns `toolCalls` itself when none were. */
function settleUnfinishedTools(
  toolCalls: Record<string, ToolCallRecord>,
  parts: MessagePart[],
  reason: string,
  now = Date.now(),
): Record<string, ToolCallRecord> {
  let out = toolCalls
  for (const part of parts) {
    if (part.type !== 'tool_call' || !part.toolCallId) continue
    const call = out[part.toolCallId]
    if (!call || call.status !== 'running') continue
    if (out === toolCalls) out = { ...toolCalls }
    out[part.toolCallId] = {
      ...call,
      status: 'error',
      result: reason,
      isError: true,
      durationMs: call.durationMs ?? Math.max(0, now - call.startedAt),
    }
  }
  return out
}

/** When main received `ev` (see BridgeEvent's `receivedAt`): the time a
 *  reducer stamps the event with, rather than its own Date.now(). */
const receivedAt = (ev: BridgeEvent): number => ev.receivedAt ?? Date.now()

function applyEventToSlice(slice: SessionSlice, ev: BridgeEvent): SessionSlice {
  const next: SessionSlice = { ...slice }

  switch (ev.type) {
    case 'inbox_injected': {
      // The bridge slid queued input into the running turn. Mid-turn,
      // close the reply streamed so far right here and continue the turn
      // in a fresh message below the injected input — otherwise the rest
      // of the reply would keep growing ABOVE the message it answers
      // (the timeline sorts by createdAt, and the streaming message's
      // createdAt is the turn start). Memos and talk messages are already
      // on screen as inbox chips; the split puts them in the right place
      // too.
      const at = ev.at || receivedAt(ev)
      const followups = ev.items.filter((i) => i.kind === 'followup')
      const streamingId = slice.currentStreamingMessageId
      let messages = slice.messages
      if (ev.midTurn && streamingId) {
        messages = messages.map((m) =>
          m.id === streamingId ? { ...m, completedAt: m.completedAt ?? at, continues: true } : m,
        )
        let t = at
        for (const item of followups) {
          messages = placeFollowupMessage(
            messages, item, pendingFor(ev.pending, item.clientId), t++, true,
          )
        }
        const segmentId = nextId('msg')
        messages = [...messages, { id: segmentId, role: 'assistant', parts: [], createdAt: t }]
        next.currentStreamingMessageId = segmentId
      } else if (followups.length > 0) {
        // Landed at a turn's first step, ahead of its reply. They take
        // the bridge's stamps as mid-turn ones do, since branch, edit and
        // rerun resolve a message by its createdAt, and the reply, which
        // has streamed nothing yet, moves below them.
        let t = at
        for (const item of followups) {
          messages = placeFollowupMessage(
            messages, item, pendingFor(ev.pending, item.clientId), t++, false,
          )
        }
        messages = messages.map((m) =>
          m.id === streamingId && m.createdAt < t ? { ...m, createdAt: t } : m,
        )
      }
      next.messages = messages
      return next
    }

    case 'followups_promoted': {
      // The turn these were aimed at ended first, so the bridge made them
      // the next turn's user message. Show them as ordinary messages just
      // ahead of that turn (whose turn_start follows this event).
      let messages = slice.messages
      let t = (ev.at || receivedAt(ev)) - ev.items.length
      for (const item of ev.items) {
        const id = item.clientId || item.messageId
        if (id && messages.some((m) => m.id === id)) {
          t++
          continue
        }
        const pending = pendingFor(ev.pending, item.clientId)
        const text = pending?.content ?? item.content ?? ''
        messages = [
          ...messages,
          {
            id: id || nextId('msg'),
            role: 'user',
            parts: text ? [{ type: 'text', text }] : [],
            attachments: pending?.attachments,
            createdAt: item.createdAt ?? t,
          },
        ]
        t++
      }
      next.messages = messages
      return next
    }

    case 'turn_start': {
      const msgId = nextId('msg')
      const newMessage: Message = {
        id: msgId,
        role: 'assistant',
        parts: [],
        // Past the turn's user entry, so an anchor on the reply (branch,
        // pin, delete) resolves to the reply's own entries.
        createdAt: ev.at ?? receivedAt(ev),
      }
      next.messages = [...slice.messages, newMessage]
      next.currentStreamingMessageId = msgId
      next.currentTurnId = ev.turnId
      next.isStreaming = true
      next.thinking = ''
      return next
    }

    case 'text_delta': {
      if (!slice.currentStreamingMessageId) return next
      next.messages = slice.messages.map((m) => {
        if (m.id !== slice.currentStreamingMessageId) return m
        const parts = [...m.parts]
        const last = parts[parts.length - 1]
        if (last?.type === 'text') {
          parts[parts.length - 1] = { ...last, text: (last.text ?? '') + ev.text }
        } else {
          parts.push({ type: 'text', text: ev.text })
        }
        return { ...m, parts }
      })
      return next
    }

    case 'thinking_delta': {
      // Also keep the flat string for backwards compat (search, export)
      next.thinking = slice.thinking + ev.thinking
      // Append to the current streaming message as a thinking part
      // so it renders inline, not as a detached block at the bottom.
      if (!slice.currentStreamingMessageId) return next
      const now = receivedAt(ev)
      next.messages = slice.messages.map((m) => {
        if (m.id !== slice.currentStreamingMessageId) return m
        const parts = [...m.parts]
        const last = parts[parts.length - 1]
        if (last?.type === 'thinking') {
          parts[parts.length - 1] = { ...last, text: (last.text ?? '') + ev.thinking, endedAt: now }
        } else {
          parts.push({ type: 'thinking', text: ev.thinking, startedAt: now, endedAt: now })
        }
        return { ...m, parts }
      })
      return next
    }

    case 'stream_start': {
      // A model call starts streaming: remember where it begins, so a
      // retry after it fails can cut back to here (stream_reset).
      const streamingId = slice.currentStreamingMessageId
      if (!streamingId) return next
      next.messages = slice.messages.map((m) => {
        if (m.id !== streamingId) return m
        const last = m.parts[m.parts.length - 1]
        const lastLen = last && (last.type === 'text' || last.type === 'thinking') ? (last.text ?? '').length : 0
        return { ...m, attemptMark: { parts: m.parts.length, lastLen } }
      })
      return next
    }

    case 'stream_reset': {
      // The engine is retrying a model call that failed mid-stream (or the
      // provider switched models mid-reply). What that call streamed is
      // not the reply: drop its thinking, text and never-run tool chips,
      // or the retry would show up after the failed partial.
      const streamingId = slice.currentStreamingMessageId
      const message = streamingId ? slice.messages.find((m) => m.id === streamingId) : undefined
      const mark = message?.attemptMark
      if (!message || !mark || mark.parts > message.parts.length) return next
      const kept = message.parts.slice(0, mark.parts)
      const last = kept[kept.length - 1]
      if (last && (last.type === 'text' || last.type === 'thinking') && (last.text ?? '').length > mark.lastLen) {
        kept[kept.length - 1] = { ...last, text: (last.text ?? '').slice(0, mark.lastLen) }
      }
      const dropped = new Set(
        message.parts
          .slice(mark.parts)
          .filter((p) => p.type === 'tool_call' && p.toolCallId)
          .map((p) => p.toolCallId as string),
      )
      if (dropped.size > 0) {
        const toolCalls = { ...slice.toolCalls }
        const widgets = { ...slice.widgets }
        for (const id of dropped) {
          delete toolCalls[id]
          delete widgets[id]
        }
        next.toolCalls = toolCalls
        next.widgets = widgets
        next.toolCallOrder = slice.toolCallOrder.filter((id) => !dropped.has(id))
      }
      next.messages = slice.messages.map((m) => (m.id === streamingId ? { ...m, parts: kept } : m))
      next.thinking = kept
        .filter((p) => p.type === 'thinking')
        .map((p) => p.text ?? '')
        .join('')
      return next
    }

    case 'tool_use_start': {
      // Determine groupId: calls issued together share one. A call joins
      // the previous call's group when that call is the last part of the
      // message and is still running, so it came in the same response.
      // A finished previous call means this one came in a later response:
      // it ran after it, not with it.
      let groupId = `tg_${Date.now().toString(36)}_${ev.id.slice(-4)}`
      if (slice.currentStreamingMessageId) {
        const curMsg = slice.messages.find((m) => m.id === slice.currentStreamingMessageId)
        if (curMsg) {
          const lastPart = curMsg.parts[curMsg.parts.length - 1]
          if (lastPart?.type === 'tool_call' && lastPart.toolCallId) {
            const prevTc = slice.toolCalls[lastPart.toolCallId]
            if (prevTc?.groupId && prevTc.status === 'running') {
              groupId = prevTc.groupId
            }
          }
        }
      }

      const record: ToolCallRecord = {
        id: ev.id,
        name: ev.name,
        status: 'running',
        startedAt: receivedAt(ev),
        partialJson: '',
        groupId,
      }
      next.toolCalls = { ...slice.toolCalls, [ev.id]: record }
      next.toolCallOrder = [...slice.toolCallOrder, ev.id]
      if (slice.currentStreamingMessageId) {
        next.messages = slice.messages.map((m) =>
          m.id === slice.currentStreamingMessageId
            ? { ...m, parts: [...m.parts, { type: 'tool_call', toolCallId: ev.id } satisfies MessagePart] }
            : m,
        )
      }
      return next
    }

    case 'tool_input_delta': {
      const existing = slice.toolCalls[ev.id]
      if (!existing) return next
      next.toolCalls = {
        ...slice.toolCalls,
        [ev.id]: {
          ...existing,
          partialJson: (existing.partialJson ?? '') + ev.partialJson,
        },
      }
      return next
    }

    case 'tool_input_end': {
      const existing = slice.toolCalls[ev.id]
      if (!existing) return next
      next.toolCalls = {
        ...slice.toolCalls,
        [ev.id]: {
          ...existing,
          arguments: ev.arguments,
          partialJson: undefined,
          // A wrapper (`call_tool`) re-enters the tool path under the same id,
          // so this event names the tool that runs and carries its args. Keep
          // the name, and the wrapper's args that this event replaces: they
          // are what the model sent.
          ...(ev.toolName && ev.toolName !== existing.name
            ? {
                invokes: ev.toolName,
                wrapperArguments: existing.wrapperArguments ?? existing.arguments,
              }
            : {}),
        },
      }
      return next
    }

    case 'file_change_set': {
      const changeSet = ev.changeSet
      next.fileChanges = [
        ...slice.fileChanges.filter((c) => c.id !== changeSet.id),
        changeSet,
      ]
      const existing = slice.toolCalls[changeSet.toolCallId]
      if (existing) {
        next.toolCalls = {
          ...slice.toolCalls,
          [changeSet.toolCallId]: {
            ...existing,
            fileChangeSet: changeSet,
          },
        }
      }
      next.artifacts = upsertArtifactsFromChangeSet(slice.artifacts, changeSet)
      return next
    }

    case 'tool_result': {
      const existing = slice.toolCalls[ev.id]
      if (!existing) return next
      const resultImages = ev.images?.map((image, index) => {
        const frame = registerFrame({
          sha256: image.dataSha256,
          pngBase64: image.dataBase64,
          byteSize: image.byteSize,
          mimeType: image.mimeType || 'image/png',
          width: image.width || 0,
          height: image.height || 0,
          takenAt: receivedAt(ev),
          reason: image.label || `result image ${index + 1}`,
        }, `tool_${ev.id}`)
        retainFrame(frame)
        return { ...frame, label: image.label }
      })
      if (resultImages) {
        for (const image of existing.resultImages ?? []) {
          releaseFrame(image as FrameRef | undefined)
        }
      }
      next.toolCalls = {
        ...slice.toolCalls,
        [ev.id]: {
          ...existing,
          status: ev.isError ? 'error' : 'success',
          result: ev.preview,
          isError: ev.isError,
          durationMs: ev.durationMs,
          ...(resultImages ? { resultImages } : {}),
        },
      }
      // Extract artifact from file-writing tool calls
      if (!ev.isError && FILE_WRITE_TOOLS.has(existing.name)) {
        const args = (existing.arguments ?? {}) as Record<string, unknown>
        const filePath = String(args.path ?? args.file_path ?? args.file ?? '')
        if (filePath) {
          const filename = filePath.split('/').pop() ?? filePath
          const ext = filename.includes('.') ? filename.split('.').pop()?.toLowerCase() ?? '' : ''
          const artifact: import('@shared/events').ArtifactRecord = {
            id: ev.id,
            path: filePath,
            filename,
            creator: 'parent',
            creatorLabel: 'Main agent',
            createdAt: receivedAt(ev),
            fileType: ext,
            operation: existing.name.includes('edit') ? 'edit' : 'write',
          }
          // Don't duplicate if the same path already exists
          const exists = slice.artifacts.some((a) => a.path === filePath)
          if (!exists) {
            next.artifacts = [...slice.artifacts, artifact]
          } else {
            // Update the existing entry's timestamp
            next.artifacts = slice.artifacts.map((a) =>
              a.path === filePath
                ? {
                    ...a,
                    createdAt: receivedAt(ev),
                    operation: a.changeSetId ? a.operation : artifact.operation,
                  }
                : a,
            )
          }
        }
      }
      return next
    }

    case 'bus_message': {
      const rawTimestamp = ev.message.timestamp || receivedAt(ev)
      const timestamp = rawTimestamp < 1_000_000_000_000 ? rawTimestamp * 1000 : rawTimestamp
      next.busMessages = [
        ...slice.busMessages.slice(-100),
        { ...ev.message, timestamp },
      ]
      return next
    }

    case 'inbox_event': {
      if (!ev.sessionId) return next
      const m = ev.message
      const entry: SessionSlice['inboxEvents'][number] = {
        id: m.id,
        action: ev.action,
        fromSession: m.fromSession,
        fromLabel: m.fromLabel,
        fromRole: m.fromRole,
        content: m.content,
        force: !!m.force,
        replyTo: m.replyTo ?? null,
        timestamp: m.timestamp,
        sessionId: ev.sessionId,
        ...(m.kind ? { kind: m.kind } : {}),
        ...(m.meta ? { meta: m.meta } : {}),
      }
      // Coalesced monitor events refresh their existing unread memo. Keep
      // other action history and its timeline position rather than duplicating.
      const existing = ev.action === 'enqueued'
        ? slice.inboxEvents.findIndex((item) => item.id === m.id && item.action === 'enqueued')
        : -1
      next.inboxEvents = existing >= 0
        ? slice.inboxEvents.map((item, index) => index === existing ? entry : item)
        : [...slice.inboxEvents.slice(-99), entry]
      return next
    }

    case 'widget_render': {
      // Generative-UI widget — index by the tool call id so the
      // conversation renderer can mount the iframe right below the
      // matching tool-call chip. Idempotent: a second emit for the
      // same call id overwrites (last-write-wins, useful for
      // partial-stream re-rendering once we add it).
      const w = ev.widget
      next.widgets = {
        ...slice.widgets,
        [ev.toolCallId]: {
          id: w.id,
          title: w.title,
          kind: w.kind,
          code: w.code,
          loadingMessages: w.loadingMessages ?? [],
          createdAt: w.createdAt,
        },
      }
      return next
    }

    case 'system_event': {
      // Generate the system-event id once and reuse it when threading
      // a system part into the message stream — that lets the inline
      // verdict card look up its rich payload by the same id.
      const sysEventId = nextId('sys')
      next.systemEvents = [
        ...slice.systemEvents.slice(-100),
        {
          id: sysEventId,
          subtype: ev.subtype,
          message: ev.message,
          at: receivedAt(ev),
          details: ev.details,
        },
      ]
      // The operator cut in while tools ran: the runner stopped the
      // running ones and skipped the rest. Tools that never started get no
      // tool_result event of their own, so settle every cut chip here or
      // it spins forever.
      if (ev.subtype === 'turn_interrupted' && Array.isArray(ev.details?.cut)) {
        const cut = ev.details.cut as Array<{ id: string; started?: boolean }>
        let toolCalls = slice.toolCalls
        for (const c of cut) {
          const tc = toolCalls[c.id]
          if (!tc || tc.status !== 'running') continue
          toolCalls = {
            ...toolCalls,
            [c.id]: {
              ...tc,
              status: 'error',
              isError: true,
              result: c.started ? 'Interrupted — you cut in' : 'Not run — you cut in first',
              durationMs: tc.durationMs ?? Math.max(0, receivedAt(ev) - tc.startedAt),
            },
          }
        }
        next.toolCalls = toolCalls
      }
      // Durable kanban card snapshot. `kanban_*` events carry the
      // full `task` (or `tasks[]`) payload; upsert into the per-
      // card snapshot map so completed cards aren't lost when the
      // 100-entry systemEvents buffer rolls over. Without this,
      // a parent that builds a second batch of cards in the same
      // session pushes the first batch's create events out of the
      // ring buffer, and `collectKanbanCards` rebuilds with the
      // older cards missing. A card sent without its history (the
      // kanban tool's `list`) keeps the history already here.
      if (ev.subtype.startsWith('kanban_')) {
        const details = (ev.details ?? {}) as Record<string, unknown>
        const taskPayload = details.task
        const tasksList = details.tasks
        const existing = slice.kanbanCards ?? {}
        let mergedKanban: Record<string, Record<string, unknown>> | null = null
        if (taskPayload && typeof taskPayload === 'object') {
          const task = taskPayload as Record<string, unknown>
          const id = typeof task.id === 'string' ? task.id : null
          if (id) {
            mergedKanban = { ...existing, [id]: mergeKanbanTask(existing[id], task) }
          }
        }
        if (Array.isArray(tasksList) && tasksList.length > 0) {
          const merged = mergedKanban ?? { ...existing }
          for (const entry of tasksList) {
            if (!entry || typeof entry !== 'object') continue
            const task = entry as Record<string, unknown>
            const id = typeof task.id === 'string' ? task.id : null
            if (id) merged[id] = mergeKanbanTask(merged[id], task)
          }
          mergedKanban = merged
        }
        if (mergedKanban) {
          next.kanbanCards = mergedKanban
        }
      }
      // Capture the system prompt for session export / training data
      if (ev.subtype === 'system_prompt_set' && ev.details?.systemPrompt) {
        next.systemPrompt = ev.details.systemPrompt as string
      }
      // The bridge stamps the session's real coordination strategy on this
      // event. For Slack/gateway sessions whose mode was set via an inline
      // `--mode` flag (not the desktop picker), this is the only signal the
      // desktop gets — without applying it the mode badge stays at the 'bus'
      // default even though the session ran as goal/kanban.
      if (ev.subtype === 'system_prompt_set' && typeof ev.details?.coordinationStrategy === 'string') {
        next.coordinationStrategy = normalizeCoordinationStrategy(
          ev.details.coordinationStrategy as string,
        )
      }
      // Harness sessions: stamp the harness-allocated sessionId onto
      // the slice so the next save round-trips it through the sidecar
      // (renderer-side resume relies on the persisted id being there
      // before we re-issue switch_session on app restart).
      // The bridge says what it runs this session on (session_switched),
      // which thread (ready, and recreated: the id the next restart must
      // resume) and the harness's model. Only ready was read, so after a
      // new thread the saved id named the old one.
      if (HARNESS_EVENTS.has(ev.subtype)) {
        const h = harnessFromEvents([{ id: '', subtype: ev.subtype, message: '', at: 0, details: ev.details }])
        if (h.runtime) next.runtime = h.runtime
        if (h.harnessSessionId) next.harnessSessionId = h.harnessSessionId
        if (h.harnessModel) next.harnessModel = h.harnessModel
      }
      // Track autopilot state per session so the dashboard toggle can
      // reflect the bridge's actual `auto_dispatch_enabled` flag. The
      // bridge fires `kanban_autopilot_enabled` / `_disabled` whenever
      // the flag flips (via `/autopilot` slash, the dashboard toggle,
      // or future programmatic enables on operator-add). Default is
      // false in `emptySlice`, matching the bridge's `_BridgeSession`
      // init.
      if (ev.subtype === 'kanban_autopilot_enabled') {
        next.autoDispatchEnabled = true
      } else if (ev.subtype === 'kanban_autopilot_disabled') {
        next.autoDispatchEnabled = false
      }
      const chatVisible = ev.details?.chatVisible === true
      const inlineSystemSubtypes = [
        'compaction_start',
        'compaction_complete',
        'compaction_skipped',
        'compaction_failed',
        'tool_truncation',
        'context_pruning',
        'media_pruning',
        // Anthropic Opus 4.7+ refusal categorization — emitted by the
        // bridge with stop_details from the provider response. Renders
        // as a danger-styled inline card in Conversation.tsx so the
        // operator sees the refusal category instead of a turn that
        // just ends silently on a generic stop_reason.
        'refusal_detected',
        // External-harness thread (Codex / Claude Code) was recreated
        // mid-Freyja-session — the agent has no memory of earlier
        // turns. Inline chip so the operator sees the discontinuity
        // instead of getting a generic-greeting reply from a fresh
        // thread and wondering why.
        'harness_session_recreated',
        // Grounded Memory — the runtime noticed the agent's self-model
        // diverging from the durable ledger (forgetting_detected) or
        // relocated work during an LLM compaction (compaction_receipt).
        // Both render as restrained inline memory cards in
        // Conversation.tsx (InlineForgetting / InlineCompactionReceipt).
        'forgetting_detected',
        'compaction_receipt',
        // Working-memory extraction (Call B of compaction). The start chip
        // signals the call is in flight; the complete chip is expandable
        // and shows the raw structured JSON the model returned — the
        // operator's "did it actually fire and what did it produce" surface.
        'working_memory_start',
        'working_memory_complete',
        // The engine asked the agent to check its work before ending its
        // turn (a hidden steering message). The chip says so, and as a part
        // it also starts the reply that follows on a new paragraph.
        'verification_nudge',
      ]
      // The runner's automatic "halved N old tool results" pruning
      // (engine/runner.py:2078,2141) fires on most turns once context
      // pressure crosses ~25%. It's pure noise in the chat — the
      // dashboard's telemetry view still captures every event for
      // anyone who wants to audit. Agent-driven compactions (which
      // also use the context_pruning subtype but carry richer
      // narration) stay visible.
      const isRunnerToolHalving =
        ev.subtype === 'context_pruning' &&
        /halved \d+\s+old tool results/i.test(ev.message ?? '')
      // Embed the full compaction summary / working-memory raw output
      // directly on the part so the expandable inline box survives the
      // rolling systemEvents buffer and a quit/rebuild/reopen (the message
      // stream is what's persisted).
      let inlineExpandableText: string | undefined
      if (ev.subtype === 'compaction_complete') {
        inlineExpandableText =
          typeof ev.details?.summary_text === 'string'
            ? (ev.details.summary_text as string)
            : typeof ev.details?.summary_preview === 'string'
              ? (ev.details.summary_preview as string)
              : undefined
      } else if (ev.subtype === 'working_memory_complete') {
        inlineExpandableText =
          typeof ev.details?.raw_output === 'string'
            ? (ev.details.raw_output as string)
            : undefined
      } else if (ev.subtype === 'verification_nudge') {
        inlineExpandableText =
          typeof ev.details?.prompt === 'string' ? (ev.details.prompt as string) : undefined
      }
      const systemPart: MessagePart = {
        type: 'system',
        text: ev.message,
        systemSubtype: ev.subtype,
        eventId: sysEventId,
        ...(inlineExpandableText ? { systemSummaryText: inlineExpandableText } : {}),
      }
      if (
        slice.currentStreamingMessageId &&
        (chatVisible ||
          (inlineSystemSubtypes.includes(ev.subtype) && !isRunnerToolHalving))
      ) {
        next.messages = slice.messages.map((m) =>
          m.id === slice.currentStreamingMessageId
            ? { ...m, parts: [...m.parts, systemPart] }
            : m,
        )
      } else if (chatVisible) {
        next.messages = [
          ...slice.messages,
          {
            id: nextId('msg'),
            role: 'assistant',
            parts: [systemPart],
            createdAt: receivedAt(ev),
          },
        ]
      }
      return next
    }

    case 'subagent_spawn': {
      next.subagents = { ...slice.subagents, [ev.record.id]: ev.record }
      next.subagentOrder = [...slice.subagentOrder, ev.record.id]
      if (slice.currentStreamingMessageId) {
        next.messages = slice.messages.map((m) =>
          m.id === slice.currentStreamingMessageId
            ? { ...m, parts: [...m.parts, { type: 'subagent', subagentId: ev.record.id }] }
            : m,
        )
      }
      return next
    }

    case 'subagent_update': {
      const existing = slice.subagents[ev.id]
      if (!existing) return next
      next.subagents = { ...slice.subagents, [ev.id]: { ...existing, ...ev.patch } }
      return next
    }

    case 'subagent_done': {
      const existing = slice.subagents[ev.id]
      if (!existing) return next
      next.subagents = {
        ...slice.subagents,
        [ev.id]: { ...existing, state: 'done', result: ev.result, elapsedMs: ev.elapsedMs },
      }
      return next
    }

    case 'usage': {
      const contextTokens = ev.contextTokens ?? ev.inputTokens
      next.usage = {
        ...slice.usage,
        currentContextTokens: contextTokens,
        // The session's totals. inputTokens etc. are the running turn's
        // (a sub-agent's are its run's, and it sends no session fields).
        totalInputTokens: ev.sessionInputTokens ?? ev.inputTokens,
        totalOutputTokens: ev.sessionOutputTokens ?? ev.outputTokens,
        totalCacheReadTokens: ev.sessionCacheReadTokens ?? ev.cacheReadTokens,
        totalCacheWriteTokens: ev.sessionCacheWriteTokens ?? ev.cacheWriteTokens,
        totalCost: ev.cost,
        lastTurnInputTokens: contextTokens,
        lastTurnOutputTokens: ev.outputTokens,
        // Authoritative window from the provider (when sent) overrides the
        // renderer's static per-model fallback so the denominator can't drift.
        contextWindow:
          ev.contextWindow && ev.contextWindow > 0
            ? ev.contextWindow
            : slice.usage.contextWindow,
        // Context-composition breakdown — preserve the last-known value when an
        // event omits it (the breakdown is near-static; only transcript grows).
        systemPromptTokens: ev.systemPromptTokens ?? slice.usage.systemPromptTokens,
        toolTokens: ev.toolTokens ?? slice.usage.toolTokens,
        transcriptTokens: ev.transcriptTokens ?? slice.usage.transcriptTokens,
        toolCount: ev.toolCount ?? slice.usage.toolCount,
      }
      return next
    }

    case 'usage_snapshot': {
      const contextTokens = ev.contextTokens ?? ev.inputTokens
      next.usage = {
        ...slice.usage,
        currentContextTokens: contextTokens,
        totalInputTokens: ev.sessionInputTokens ?? ev.inputTokens,
        totalOutputTokens: ev.sessionOutputTokens ?? ev.outputTokens,
        totalCacheReadTokens: ev.sessionCacheReadTokens ?? ev.cacheReadTokens,
        totalCacheWriteTokens: ev.sessionCacheWriteTokens ?? ev.cacheWriteTokens,
        contextWindow:
          ev.contextWindow && ev.contextWindow > 0
            ? ev.contextWindow
            : slice.usage.contextWindow,
        totalCost: ev.cost || slice.usage.totalCost,
        systemPromptTokens: ev.systemPromptTokens ?? slice.usage.systemPromptTokens,
        toolTokens: ev.toolTokens ?? slice.usage.toolTokens,
        transcriptTokens: ev.transcriptTokens ?? slice.usage.transcriptTokens,
        toolCount: ev.toolCount ?? slice.usage.toolCount,
      }
      return next
    }

    case 'turn_complete': {
      // Only clear streaming state if this is the CURRENT turn. A stale
      // turn_complete from a cancelled turn must not clobber a newer
      // turn that's already streaming — that race causes the UI to go
      // blank while the agent keeps working in the background.
      if (!slice.currentTurnId || ev.turnId === slice.currentTurnId) {
        // Stamp the turn's end on the message it produced. Paired with
        // the `createdAt` written at turn_start, this is the wall-clock
        // span the conversation footer reads back. Never overwritten, so
        // a duplicate turn_complete can't stretch the reported duration.
        const streamingId = slice.currentStreamingMessageId
        if (streamingId) {
          const endedAt = receivedAt(ev)
          next.messages = slice.messages.map((m) =>
            m.id === streamingId
              ? { ...m, completedAt: m.completedAt ?? endedAt, attemptMark: undefined }
              : m,
          )
          // Every tool that runs reports a result. A chip still spinning
          // when its turn ends never ran (a call cut off at the output
          // limit, an unfinished turn): settle it instead of spinning on.
          const message = slice.messages.find((m) => m.id === streamingId)
          const toolCalls = settleUnfinishedTools(
            slice.toolCalls, message?.parts ?? [], 'Not run: the turn ended first', receivedAt(ev),
          )
          if (toolCalls !== slice.toolCalls) next.toolCalls = toolCalls
        }
        next.currentStreamingMessageId = null
        next.currentTurnId = null
        next.isStreaming = false
      }
      return next
    }

    case 'message_appended': {
      // Hard-append a fully-formed message. Used by the bridge to
      // inject out-of-band turns (deep judge synthesis prompt etc.)
      // into a session's transcript so they show up in chat.
      const id = ev.messageId || nextId('msg')
      const newMessage: Message = {
        id,
        role: ev.role,
        parts: ev.content ? [{ type: 'text', text: ev.content }] : [],
        createdAt: ev.createdAt || receivedAt(ev),
      }
      next.messages = [...slice.messages, newMessage]
      return next
    }

    default:
      return next
  }
}

// ─── Coalesced persistence ──────────────────────────────────────────
//
// Event-driven saves (turn ends, spawns, renames) used to write
// immediately, and a swarm fires them in bursts: every sub-agent spawn
// re-saved the parent (27 MB on a long research session) plus the whole
// session index (~9 MB), and the main process JSON-encodes those
// synchronously on the thread that also routes the window's input — ~100
// ms of dead UI per save. These helpers keep at most one pending save per
// session (and one for the index); the write reads the latest state when
// it fires, so nothing is lost, only merged.
const PERSIST_DELAY_MS = 1000
const pendingSessionSaves = new Map<string, ReturnType<typeof setTimeout>>()
let pendingIndexSave: ReturnType<typeof setTimeout> | null = null

/** Sessions whose last save failed. */
const unsavedSessions = new Set<string>()

/** Main stored the attachments that messages held inline: show them from
 *  there, so the window and its next saves do not carry their bytes. */
function showStoredPreviews(sessionId: string, previews: Record<string, string>): void {
  useHarness.setState((prev) => {
    const slice = sliceForSession(prev, sessionId)
    if (!slice) return prev
    const messages = slice.messages.map((m) => {
      if (!m.attachments?.some((a) => previews[`${m.id}/${a.id}`])) return m
      const stored: Message = {
        ...m,
        attachments: m.attachments.map((a) => ({ ...a, previewUrl: previews[`${m.id}/${a.id}`] ?? a.previewUrl })),
      }
      const refusable = refusableAttachments.get(m)
      if (refusable) refusableAttachments.set(stored, refusable)
      return stored
    })
    return sessionId === prev.activeSessionId
      ? { messages }
      : { sessionArchive: { ...prev.sessionArchive, [sessionId]: { ...slice, messages } } }
  })
}

export function schedulePersistSession(sessionId: string | undefined | null): void {
  if (!sessionId || pendingSessionSaves.has(sessionId)) return
  pendingSessionSaves.set(
    sessionId,
    setTimeout(() => {
      pendingSessionSaves.delete(sessionId)
      useHarness.getState().persistSession(sessionId).catch(() => {})
    }, PERSIST_DELAY_MS),
  )
}

export function schedulePersistIndex(): void {
  if (pendingIndexSave) return
  pendingIndexSave = setTimeout(() => {
    pendingIndexSave = null
    useHarness.getState().persistSessionIndex().catch(() => {})
  }, PERSIST_DELAY_MS)
}

/** Fire every pending save now (window unload). */
export function flushScheduledPersists(): void {
  const state = useHarness.getState()
  for (const [sessionId, timer] of pendingSessionSaves) {
    clearTimeout(timer)
    state.persistSession(sessionId).catch(() => {})
  }
  pendingSessionSaves.clear()
  if (pendingIndexSave) {
    clearTimeout(pendingIndexSave)
    pendingIndexSave = null
    state.persistSessionIndex().catch(() => {})
  }
}

// ─── Batched store notifications ────────────────────────────────────
//
// Every mounted `useHarness(selector)` call is a store subscription, and
// zustand re-runs ALL of them on every `set()`. A long session mounts ~5k
// of them (one per transcript part, tool chip, sidebar row …), and the
// bridge streams a `set()` per event — tens to hundreds a second while a
// swarm runs. Profiled live on a 90-sub-agent session, that sweep alone
// kept the renderer ~30% busy at 23 events/s, which is what made typing,
// scrolling and clicks lag.
//
// `batchStoreUpdates(fn)` applies every `set()` inside `fn` immediately
// (so `getState()` stays current mid-batch) but holds listener
// notification until `fn` returns, then notifies once with the state
// from before the batch as `prev`. The event flush wraps each frame's
// events in it, so a frame costs one selector sweep instead of one per
// event. Subscribers that diff `prev` → `state` see the net change of
// the whole batch.
type StoreListener = (state: HarnessState & HarnessActions, prev: HarnessState & HarnessActions) => void
let runBatched: (fn: () => void) => void = (fn) => fn()

export function batchStoreUpdates(fn: () => void): void {
  runBatched(fn)
}

function withBatchedNotifications(
  initializer: StateCreator<HarnessState & HarnessActions>,
): StateCreator<HarnessState & HarnessActions> {
  return (set, get, api) => {
    const listeners = new Set<StoreListener>()
    let depth = 0
    let batchPrev: (HarnessState & HarnessActions) | null = null
    api.subscribe((state, prev) => {
      if (depth > 0) {
        if (batchPrev === null) batchPrev = prev
        return
      }
      listeners.forEach((listener) => listener(state, prev))
    })
    // The React bindings read `api.subscribe` when a hook runs, and
    // `create` copies `api` onto the hook afterwards — replacing it here
    // routes every subscription through the gate above.
    api.subscribe = (listener: StoreListener) => {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    }
    runBatched = (fn) => {
      depth += 1
      try {
        fn()
      } finally {
        depth -= 1
        if (depth === 0 && batchPrev !== null) {
          const prev = batchPrev
          batchPrev = null
          const state = api.getState()
          if (!Object.is(state, prev)) listeners.forEach((listener) => listener(state, prev))
        }
      }
    }
    return initializer(set, get, api)
  }
}

/** Counts session switches. A switch that waits for its session to load
 *  from disk gives up if a newer switch (or a new session) started in the
 *  meantime, so the last click wins. `switchLoadingId` is the session that
 *  the newest switch is still loading. */
let switchSeq = 0
let switchLoadingId: string | null = null

export const useHarness = create<HarnessState & HarnessActions>()(withBatchedNotifications((set, get) => ({
  ...emptyState(),

  handleEvent(ev) {
    // A transcript event for a session with a saved history that is not
    // in memory waits while that history loads, then applies on top of
    // it. Applied to an empty slice, it would show only this turn, and
    // the turn's save would write that stub over the history on disk.
    const targetId = (ev as { sessionId?: string }).sessionId
    if (targetId) {
      const waiting = eventsAwaitingLoad.get(targetId)
      if (waiting) {
        waiting.push(ev)
        return
      }
      if (mustLoadBeforeApplying(get(), targetId, ev)) {
        eventsAwaitingLoad.set(targetId, [ev])
        void loadThenApply(targetId)
        return
      }
      if (ev._seq && ev._seq <= (loadedThroughSeq.get(targetId) ?? 0) && TRANSCRIPT_EVENTS.has(ev.type)) return
    }
    // The bridge said which of a session's sub-agents are really running:
    // settle the records it no longer has and save what changed.
    const reportedRunning = reportedRunningSubagents(ev)
    const reportedFor = (ev as { sessionId?: string }).sessionId
    if (reportedRunning && reportedFor) {
      let settled = false
      set((prev) => {
        const patch = settleStaleSubagents(prev, reportedFor, reportedRunning)
        settled = patch !== null
        return patch ?? prev
      })
      if (settled) {
        schedulePersistSession(reportedFor)
        schedulePersistIndex()
      }
    }
    if (ev.type === 'subagents_snapshot') return
    // A new bridge knows nothing of the old one's sub-agents: ask about
    // every session that still shows some running.
    if (ev.type === 'ready' && ev.mode === 'live') {
      queueMicrotask(() => {
        for (const sessionId of sessionsWithLiveSubagents(get())) {
          requestSubagentSnapshot(sessionId)
        }
      })
    }
    set((prev) => {
      // Non-session global events live in their own section.
      if (ev.type === 'ready') {
        // A new bridge (a restart, a crash and the drop to demo mode):
        // no turn of the old one will ever send turn_complete. End them
        // all, or they tick "thinking" forever and new sends queue as
        // follow-ups to a turn that is gone.
        // When the bridge said it: after a page reload main repeats the
        // last one, and a turn that began since then is still running.
        bridgeReadyAt = ev.receivedAt ?? Date.now()
        prev = endTurnsOfOldBridge(prev)
        const models = (ev.capabilities?.models as ModelChoice[] | undefined) ?? []
        const capModel = (ev.capabilities?.model as string | undefined) ?? prev.model
        const nextReasoning = normalizeReasoningFor(
          capModel,
          prev.reasoningLevel,
          models.length > 0 ? models : prev.availableModels,
        )
        const firstSessionId = ev.sessionId || prev.activeSessionId
        const nextWorkspace = (ev.capabilities?.workspace as string | undefined)
          || prev.sessions.find((s) => s.id === prev.activeSessionId)?.workspace
          || prev.sessions[0]?.workspace
          || ''
        const nextStrategy = normalizeCoordinationStrategy(
          (ev.capabilities?.coordinationStrategy as string | undefined)
          || prev.coordinationStrategy,
        )
        const modeDetail =
          ev.mode === 'live' ? 'live bridge' : ev.mode === 'demo' ? 'demo mode' : 'error'
        const computerSessions = endComputerUseOfOldBridge(prev.computerSessions)
        // The row for the active session is normally RENAMED to the id the
        // bridge just announced: at boot the active row is the
        // `session-local` placeholder (or a just-created empty session)
        // and this is how it acquires its real id. But `ready` also fires
        // when the bridge dies mid-life and the app drops to demo mode —
        // and then the active session is a real conversation. Renaming
        // it forks the whole thing under a `demo-*` id (messages,
        // children, cost) and the next index write drops the original,
        // orphaning every sub-agent in the sidebar. A session that has a
        // user message or sub-agents is real: park it in the archive
        // untouched and open a fresh session for the new id instead.
        const activeIsReal =
          firstSessionId !== prev.activeSessionId &&
          (prev.messages.some((m) => m.role === 'user') ||
            prev.sessions.some(
              (s) =>
                s.id === prev.activeSessionId
                  ? !!s.parentSessionId || !!s.childSessionIds?.length
                  : s.parentSessionId === prev.activeSessionId,
            ))
        if (activeIsReal) {
          const now = Date.now()
          const parked = sliceFromState(prev)
          const fresh = emptySlice(
            capModel,
            nextReasoning,
            models.length > 0 ? models : prev.availableModels,
            nextStrategy,
            'native',
          )
          const existingPanes = prev.sessionPanes.length > 0
            ? prev.sessionPanes
            : [{ id: 'pane-main', sessionId: prev.activeSessionId, createdAt: now }]
          return {
            ...prev,
            ...fresh,
            ready: true,
            mode: ev.mode,
            modeDetail,
            computerSessions,
            computerActive: false,
            activeSessionId: firstSessionId,
            sessionArchive: { ...prev.sessionArchive, [prev.activeSessionId]: parked },
            sessionMRU: [
              prev.activeSessionId,
              ...prev.sessionMRU.filter((id) => id !== prev.activeSessionId),
            ].slice(0, 20),
            sessions: [
              {
                id: firstSessionId,
                title: ev.mode === 'demo' ? 'Demo session' : 'New session',
                workspace: nextWorkspace,
                model: capModel,
                reasoningLevel: nextReasoning,
                coordinationStrategy: nextStrategy,
                runtime: 'native',
                createdAt: now,
                updatedAt: now,
                messageCount: 0,
                totalInputTokens: 0,
                totalOutputTokens: 0,
                cacheReadTokens: 0,
              },
              ...prev.sessions,
            ],
            sessionPanes: existingPanes.map((pane) =>
              pane.sessionId === prev.activeSessionId
                ? { ...pane, sessionId: firstSessionId }
                : pane,
            ),
            availableModels: models.length > 0 ? models : prev.availableModels,
            availableHarnesses: ((ev.capabilities?.harnesses as
              import('@shared/events').HarnessChoice[] | undefined)
              ?? prev.availableHarnesses),
          }
        }
        return {
          ...prev,
          ready: true,
          mode: ev.mode,
          modeDetail,
          computerSessions,
          computerActive: false,
          activeSessionId: firstSessionId,
          sessions: prev.sessions.map((s) =>
            s.id === prev.activeSessionId
              ? {
                  ...s,
                  id: firstSessionId,
                  workspace: nextWorkspace,
                  model: capModel,
                  reasoningLevel: nextReasoning,
                  coordinationStrategy: nextStrategy,
                }
              : s,
          ),
          sessionPanes: (prev.sessionPanes.length > 0
            ? prev.sessionPanes
            : [{ id: 'pane-main', sessionId: prev.activeSessionId, createdAt: Date.now() }]
          ).map((pane) =>
            pane.sessionId === prev.activeSessionId
              ? { ...pane, sessionId: firstSessionId }
              : pane,
          ),
          availableModels: models.length > 0 ? models : prev.availableModels,
          availableHarnesses: ((ev.capabilities?.harnesses as
            import('@shared/events').HarnessChoice[] | undefined)
            ?? prev.availableHarnesses),
          model: capModel,
          reasoningLevel: nextReasoning,
          coordinationStrategy: nextStrategy,
          usage: { ...prev.usage, contextWindow: contextWindowFor(capModel) },
        }
      }
      if (ev.type === 'log') {
        return {
          ...prev,
          logs: [...prev.logs.slice(-200), { level: ev.level, message: ev.message, at: receivedAt(ev) }],
        }
      }
      if (ev.type === 'mcp_status') {
        // v2: `servers` carries a full snapshot → replace. v1 (still
        // emitted per state transition): a bare flat row → upsert. Rows
        // may be snake_case or camelCase; normalize both.
        if (Array.isArray(ev.servers)) {
          const rows = (ev.servers as unknown[])
            .filter((r): r is Record<string, unknown> => !!r && typeof r === 'object')
            .map(normalizeMcpRow)
          return {
            ...prev,
            mcp: { ...prev.mcp, servers: rows, statusAt: Date.now() },
          }
        }
        if (typeof ev.server === 'string' && ev.server) {
          const { type: _t, ...rest } = ev
          const row = normalizeMcpRow(rest as Record<string, unknown>)
          // Only surface states that need operator attention; boot-time
          // connecting/active transitions would be toast noise. Toast via
          // showToast (outside this reducer) so id/auto-clear are handled.
          if (row.state === 'needs-auth' || row.state === 'failed') {
            const msg = `MCP ${row.server}: ${row.state}${row.reason ? ` — ${row.reason}` : ''}`
            queueMicrotask(() => useHarness.getState().showToast(msg, 'warn'))
          }
          return {
            ...prev,
            mcp: { ...prev.mcp, servers: upsertMcpRows(prev.mcp.servers, [row]) },
          }
        }
        return prev
      }
      if (ev.type === 'mcp_command_result') {
        const action = ev.action || ''
        const rows = Array.isArray(ev.servers)
          ? ev.servers
              .filter((r): r is Record<string, unknown> => !!r && typeof r === 'object')
              .map(normalizeMcpRow)
          : undefined
        let message = ev.message || ''
        if (!message && rows) {
          message = rows.length === 0
            ? 'no MCP servers configured (~/.freyja/mcp.json)'
            : rows
                .map((s) => `${s.server}: ${s.state}${s.state === 'active' && s.toolCount != null ? ` (${s.toolCount} tools)` : ''}`)
                .join('\n')
        }
        if (!message) message = ev.ok ? 'ok' : 'failed'

        // Snapshot bookkeeping: status/reload replace the table; any other
        // reply that carries rows (enable/disable/add/remove/test) upserts.
        let servers = prev.mcp.servers
        let statusAt = prev.mcp.statusAt
        if (rows) {
          if (action === 'status' || action === 'reload') {
            servers = rows
            statusAt = Date.now()
          } else {
            servers = upsertMcpRows(servers, rows)
          }
        }
        if (action === 'remove' && ev.ok && (ev as any).server) {
          servers = servers.filter((r) => r.server !== (ev as any).server)
        }
        // add/remove change the configured set; if the reply didn't carry a
        // fresh snapshot, ask for one (panel-scoped so it stays quiet).
        if (ev.ok && (action === 'add' || action === 'remove') && !rows) {
          queueMicrotask(() => useHarness.getState().sendMcpCommand('status', { surface: 'panel' }))
        }

        const requestId = ev.requestId || `anon-${Date.now()}`
        const record: McpCommandResultRecord = {
          requestId,
          ok: ev.ok,
          action: ev.action,
          message,
          servers: rows,
          rows: Array.isArray(ev.rows) ? ev.rows : undefined,
          data: ev.data,
          at: Date.now(),
        }
        // Bound lastResults to the 40 most recent replies.
        const entries = Object.values(prev.mcp.lastResults)
          .sort((a, b) => a.at - b.at)
          .slice(-39)
        const lastResults: Record<string, McpCommandResultRecord> = {}
        for (const r of entries) lastResults[r.requestId] = r
        lastResults[requestId] = record

        const panelSurface = requestId.startsWith('panel-')
        const tone = ev.ok ? 'info' as const : 'danger' as const
        if (!panelSurface) {
          // Conversation surface: always drop a block into the transcript
          // (multi-line replies are unreadable as a 2.6 s toast) and keep a
          // short toast for one-liners.
          if (mcpMessageIsOneLiner(message)) {
            queueMicrotask(() => useHarness.getState().showToast(`mcp — ${message}`, tone))
          } else if (!ev.ok) {
            queueMicrotask(() => useHarness.getState().showToast(`mcp ${action || ''} failed`.trim(), tone))
          }
        } else if (!ev.ok) {
          queueMicrotask(() => useHarness.getState().showToast(`mcp ${action || ''} failed`.trim(), tone))
        }

        let messages = prev.messages
        if (!panelSurface) {
          const part: MessagePart = {
            type: 'system',
            text: message,
            systemSubtype: ev.ok ? 'mcp_result' : 'mcp_error',
            mcpAction: action || undefined,
          }
          if (prev.currentStreamingMessageId) {
            messages = prev.messages.map((m) =>
              m.id === prev.currentStreamingMessageId ? { ...m, parts: [...m.parts, part] } : m,
            )
          } else {
            messages = [
              ...prev.messages,
              { id: nextId('msg'), role: 'assistant', parts: [part], createdAt: receivedAt(ev) },
            ]
          }
        }
        return {
          ...prev,
          messages,
          mcp: { ...prev.mcp, servers, statusAt, lastResults },
        }
      }
      if (ev.type === 'mcp_oauth_url') {
        const expiresInS = typeof ev.expiresInS === 'number' && ev.expiresInS > 0 ? ev.expiresInS : undefined
        const pending: McpPendingLogin = {
          server: ev.server,
          status: 'waiting',
          url: ev.url,
          redirectUri: ev.redirectUri,
          expiresAt: expiresInS ? Date.now() + expiresInS * 1000 : undefined,
          opened: !!ev.opened,
          updatedAt: Date.now(),
        }
        return {
          ...prev,
          mcp: {
            ...prev.mcp,
            pendingLogins: { ...prev.mcp.pendingLogins, [ev.server]: pending },
          },
        }
      }
      if (ev.type === 'mcp_oauth_result') {
        // Replace the waiting notice (or create one if the result arrived
        // without a preceding mcp_oauth_url, e.g. a cached-token refresh).
        const existing = prev.mcp.pendingLogins[ev.server]
        const done: McpPendingLogin = {
          server: ev.server,
          status: ev.ok ? 'ok' : 'failed',
          url: existing?.url,
          redirectUri: existing?.redirectUri,
          opened: existing?.opened,
          error: ev.ok ? undefined : ev.error || 'authorization failed',
          scopes: Array.isArray(ev.scopes) ? ev.scopes : undefined,
          tokenExpiresAt: ev.expiresAt ?? undefined,
          updatedAt: Date.now(),
        }
        const toastMsg = ev.ok
          ? `MCP ${ev.server}: authorized`
          : `MCP ${ev.server}: authorization failed${ev.error ? ` — ${ev.error}` : ''}`
        queueMicrotask(() => useHarness.getState().showToast(toastMsg, ev.ok ? 'ok' : 'danger'))
        // A successful login clears any needs-auth flag on the row so the
        // table is right even before the next mcp_status snapshot.
        const servers = ev.ok
          ? prev.mcp.servers.map((r) =>
              r.server === ev.server
                ? { ...r, needsAuth: false, tokenExpiresAt: ev.expiresAt ?? r.tokenExpiresAt }
                : r,
            )
          : prev.mcp.servers
        return {
          ...prev,
          mcp: {
            ...prev.mcp,
            servers,
            pendingLogins: { ...prev.mcp.pendingLogins, [ev.server]: done },
          },
        }
      }
      if (ev.type === 'mcp_elicitation') {
        if (!ev.requestId) return prev
        const rec: McpElicitationRecord = {
          requestId: ev.requestId,
          server: ev.server,
          message: ev.message ?? '',
          mode: ev.mode === 'url' ? 'url' : 'form',
          requestedSchema: ev.requestedSchema,
          url: ev.url,
          timeoutS: typeof ev.timeoutS === 'number' && ev.timeoutS > 0 ? ev.timeoutS : 300,
          receivedAt: Date.now(),
        }
        return {
          ...prev,
          mcp: {
            ...prev.mcp,
            // FIFO: concurrent elicitations queue behind the current head.
            elicitations: [
              ...prev.mcp.elicitations.filter((e) => e.requestId !== rec.requestId),
              rec,
            ],
          },
        }
      }
      if (ev.type === 'appshot_hotkey') {
        return { ...prev, appshotHotkeyLabel: ev.label }
      }
      if (ev.type === 'appshot_captured') {
        if (!ev.ok || !ev.appshot) {
          const why = ev.error || 'could not capture the window'
          queueMicrotask(() => useHarness.getState().showToast(`Appshot failed: ${why}`, 'warn'))
          return prev
        }
        const att = appshotToAttachment(nextId('att'), { appshot: ev.appshot, image: ev.image })
        const toast = appshotToast({ appshot: ev.appshot, image: ev.image })
        queueMicrotask(() => useHarness.getState().showToast(toast, 'ok'))
        return {
          ...prev,
          pendingAttachments: addAppshotAttachment(prev.pendingAttachments, att),
          composerFocusNonce: prev.composerFocusNonce + 1,
        }
      }
      if (ev.type === 'plugin_command_result') {
        let message = ev.message || ''
        if (!message && Array.isArray(ev.plugins)) {
          message = ev.plugins.length === 0
            ? 'no plugins installed'
            : ev.plugins
                .map((p) => `${p.name}@${p.version ?? '?'} (${p.skills ?? 0} skills, ${p.commands ?? 0} commands, ${p.servers ?? 0} servers)`)
                .join(' · ')
        }
        const msg = `plugin — ${message || (ev.ok ? 'ok' : 'failed')}`
        const tone = ev.ok ? 'info' as const : 'warn' as const
        queueMicrotask(() => useHarness.getState().showToast(msg, tone))
        return prev
      }
      // A turn that raised past the bridge's own handler sends turn_failed
      // and no turn_complete, so it is shown as an error that also ends
      // the turn.
      if (ev.type === 'error' || ev.type === 'turn_failed') {
        const message = ev.type === 'turn_failed' ? `turn failed: ${ev.message}` : ev.message
        const target = ev.sessionId
        // A provider that cannot be built is reported twice: as the
        // session's error from initialize, then as turn_failed from the
        // turn queue. One failure, so one log entry.
        const logged = ev.type === 'turn_failed' && !!target && sessionErrors.get(target) === ev.message
        if (target && ev.type === 'error') sessionErrors.set(target, ev.message)
        else if (target) sessionErrors.delete(target)
        const notice = {
          logs: logged ? prev.logs : [...prev.logs.slice(-200), { level: 'error' as const, message, at: receivedAt(ev) }],
          toast: {
            id: nextId('toast'),
            message,
            tone: 'warn' as const,
            at: Date.now(),
          },
        }
        // Only an error that names its session ends a live turn, and only
        // that session's: a sub-agent failing in the background used to
        // cut off the reply streaming on screen. Without a session it is
        // a notice (a delivery that failed, a bridge that crashed).
        if (!target) return { ...prev, ...notice }
        if (target === prev.activeSessionId) {
          return { ...prev, ...notice, ...endTurnWithError(sliceFromState(prev), message) }
        }
        const archived = prev.sessionArchive[target]
        if (!archived) return { ...prev, ...notice }
        return {
          ...prev,
          ...notice,
          sessionArchive: { ...prev.sessionArchive, [target]: { ...archived, ...endTurnWithError(archived, message) } },
        }
      }
      if (ev.type === 'memory_retrieved' || ev.type === 'memory_updated') {
        return {
          ...prev,
          memories: { ...prev.memories, [ev.memory.id]: ev.memory },
        }
      }
      if (ev.type === 'memory_edit_failed') {
        // The inspector toasts success once the command is sent; this
        // replaces that toast when the bridge refused the edit.
        const what = {
          memory_update: 'save',
          memory_delete: 'archive',
          memory_restore: 'restore',
          memory_merge: 'merge',
        }[ev.action] ?? 'change'
        return {
          ...prev,
          toast: { id: nextId('toast'), message: `Couldn't ${what} that memory: ${ev.error}`, tone: 'warn', at: Date.now() },
        }
      }
      if (ev.type === 'memories_snapshot') {
        if (!Array.isArray(ev.memories)) return prev
        const memories = { ...prev.memories }
        for (const m of ev.memories) if (m?.id) memories[m.id] = m
        return { ...prev, memories }
      }
      // A scheduled job's session the app deleted: the bridge kept its
      // files when another process owns the tick and runs the job on them.
      if (ev.type === 'session_deleted') {
        const subagents = pendingJobDeletes.get(ev.deletedSessionId)
        if (subagents === undefined) return prev
        pendingJobDeletes.delete(ev.deletedSessionId)
        const message = ev.filesKept
          ? 'Hidden from the app. The scheduled job keeps its session.'
          : deletedToast(subagents)
        queueMicrotask(() => useHarness.getState().showToast(message, 'info'))
        return prev
      }
      // The bridge did not act on an edit, rerun or delete: put back the
      // chat the command cut, so it shows what the agent still has. An
      // edit's new text goes back into the composer. When it refused
      // because a turn is running, the turn the cut took off screen comes
      // back too: the stop button had gone and the turn's deltas had no
      // message to land on. Not over a turn that started since.
      if (ev.type === 'rewind_refused') {
        const sid = ev.sessionId
        const cut = sid ? pendingRewinds.get(sid) : undefined
        if (!sid || !cut || cut.requestId !== ev.requestId) return prev
        pendingRewinds.delete(sid)
        const restore = (messages: Message[]): Message[] => {
          const kept = messages.filter((m) => m.id !== cut.edited?.id)
          return [...kept.slice(0, cut.at), ...cut.removed, ...kept.slice(cut.at)]
        }
        const turn = (slice: TurnOnScreen) => (ev.turnRunning && !slice.isStreaming ? cut.turn : {})
        queueMicrotask(() => schedulePersistSession(sid))
        if (sid === prev.activeSessionId) {
          return {
            ...prev,
            ...turn(prev),
            messages: restore(prev.messages),
            inputDraft: cut.edited ? restoreIntoDraft(prev.inputDraft, cut.edited.text) : prev.inputDraft,
          }
        }
        const archived = prev.sessionArchive[sid]
        if (!archived) return prev
        return {
          ...prev,
          sessionArchive: {
            ...prev.sessionArchive,
            [sid]: { ...archived, ...turn(archived), messages: restore(archived.messages) },
          },
        }
      }
      // The bridge did not deliver a message typed for a session (a Slack
      // session's did not reach the gateway, a sub-agent had nothing saved
      // to resume, a scheduled job's session runs in the background
      // scheduler): take back out the bubble, or the pending follow-up, it
      // was shown as, and return its text and attachments to the composer,
      // as a refused edit does.
      if (ev.type === 'send_refused') {
        const sid = ev.sessionId
        if (!sid || !ev.clientId) return prev
        const active = sid === prev.activeSessionId
        const list = prev.pendingFollowups[sid] ?? []
        const pending = list.find((p) => p.clientId === ev.clientId)
        const messages = active ? prev.messages : (prev.sessionArchive[sid]?.messages ?? [])
        const bubble = messages.find((m) => m.id === ev.clientId && m.role === 'user')
        if (!pending && !bubble) return prev
        const text =
          pending?.content ??
          bubble!.parts.filter((p) => p.type === 'text').map((p) => p.text ?? '').join('\n\n')
        const next: HarnessState & HarnessActions = { ...prev }
        if (pending) {
          next.pendingFollowups = { ...prev.pendingFollowups, [sid]: list.filter((p) => p !== pending) }
        }
        if (bubble) {
          const kept = messages.filter((m) => m !== bubble)
          if (active) next.messages = kept
          else next.sessionArchive = { ...prev.sessionArchive, [sid]: { ...prev.sessionArchive[sid], messages: kept } }
          queueMicrotask(() => schedulePersistSession(sid))
        }
        if (active) {
          next.inputDraft = restoreIntoDraft(prev.inputDraft, text)
          const attached = pending?.composerAttachments ?? (bubble && refusableAttachments.get(bubble))
          if (attached?.length) {
            next.pendingAttachments = [...attached, ...prev.pendingAttachments]
          }
        }
        return next
      }
      // Bridge-driven pin toggle (in case future tool surfaces toggle
      // pins without a renderer round-trip). Idempotent with the
      // optimistic update in toggleEntryPin().
      if ((ev as any).type === 'entry_pin_changed') {
        const ordinal = (ev as any).messageOrdinal as number
        const at = (ev as any).at as number | undefined
        const pinned = Boolean((ev as any).pinned)
        if (typeof at !== 'number' && (typeof ordinal !== 'number' || ordinal < 0)) return prev
        // The session the pin is in, which need not be the one on screen
        // (an agent in the background pins through summarize_context).
        const sid: string = (ev as any).sessionId || prev.activeSessionId
        const active = sid === prev.activeSessionId
        const archived = active ? undefined : prev.sessionArchive[sid]
        const messages = active ? prev.messages : archived?.messages
        if (!messages) return prev
        // Counted as messageOrdinalById counts them.
        const userAssistant = messages.filter((m) => m.role === 'user' || m.role === 'assistant')
        let targetId: string | undefined
        if (typeof at === 'number') {
          // An agent's pin names the entry by its stamp. An anchor resolves
          // to the first entry stamped at or after its message, so the
          // entry belongs to the last message stamped at or before it.
          let holder: Message | undefined
          for (const m of userAssistant) {
            if (m.createdAt <= at && (!holder || m.createdAt >= holder.createdAt)) holder = m
          }
          targetId = holder?.id
        } else {
          targetId = userAssistant[ordinal]?.id
        }
        if (!targetId) return prev
        const marked = messages.map((m) => (m.id === targetId ? { ...m, pinned } : m))
        if (active) return { ...prev, messages: marked }
        return {
          ...prev,
          sessionArchive: { ...prev.sessionArchive, [sid]: { ...archived!, messages: marked } },
        }
      }
      if (ev.type === 'skill_retrieved' || ev.type === 'skill_loaded' || ev.type === 'skill_pruned') {
        const previous = prev.skills[ev.skill.id]
        const nextStatus =
          ev.type === 'skill_loaded'
            ? 'loaded'
            : ev.type === 'skill_pruned'
              ? 'pruned'
              : previous?.status === 'loaded' || previous?.status === 'pruned'
                ? previous.status
                : 'suggested'
        return {
          ...prev,
          skills: {
            ...prev.skills,
            [ev.skill.id]: { ...previous, ...ev.skill, status: nextStatus },
          },
        }
      }
      if (ev.type === 'skill_updated') {
        const previous = prev.skills[ev.skill.id]
        return {
          ...prev,
          skills: {
            ...prev.skills,
            [ev.skill.id]: {
              ...previous,
              ...ev.skill,
              status: previous?.status ?? ev.skill.status ?? 'available',
            },
          },
        }
      }
      if (ev.type === 'tool_catalog_entry') {
        return {
          ...prev,
          toolCatalog: { ...prev.toolCatalog, [ev.tool.name]: ev.tool },
        }
      }
      if (ev.type === 'file_matches') {
        return {
          ...prev,
          fileMatches: ev.matches,
          fileQuery: ev.query,
        }
      }
      if (ev.type === 'session_renamed') {
        // Auto-rename from the bridge (Haiku post-first-turn) or any
        // future programmatic rename. Apply directly to the session
        // snapshot. Skip if the user already manually renamed away
        // from the default — we detect this by checking the current
        // title is one of the defaults the auto-rename targets. Keeps
        // an in-flight Haiku call from clobbering a fresh manual
        // rename if both land close together.
        const targetId = ev.sessionId!
        const newTitle = (ev.title || '').trim()
        if (!targetId || !newTitle) return prev
        const DEFAULT_TITLES = new Set(['New session', 'Current session'])
        const auto = ev.source !== 'operator'
        return {
          ...prev,
          sessions: prev.sessions.map((s) => {
            if (s.id !== targetId) return s
            // For automatic renames, only apply if the current title
            // still looks default. Operator-source renames (future)
            // always win.
            if (auto && !DEFAULT_TITLES.has(s.title) && !s.title.startsWith('session-')) {
              return s
            }
            return { ...s, title: newTitle, updatedAt: Date.now() }
          }),
        }
      }
      if (ev.type === 'session_spawned') {
        // A sub-agent just came up as its own session. Create a session
        // snapshot, attach it to the parent's childSessionIds, and seed
        // the archive with an empty slice so child events have somewhere
        // to land.
        const newSessionId = ev.sessionId!
        const existing = prev.sessions.find((s) => s.id === newSessionId)
        if (existing) {
          // Resume path: the session already exists from its first spawn.
          // We DON'T create a duplicate; instead refresh status flags so
          // the sidebar's running indicator + the new wokenBy marker
          // pick up the re-engagement.
          if (ev.resumed) {
            const newWokenBy: SessionSnapshot['wokenBy'] =
              ev.wokenBy === 'operator' ? 'rewoken-operator' : 'rewoken-agent'
            return {
              ...prev,
              sessions: prev.sessions.map((s) =>
                s.id === newSessionId
                  ? {
                      ...s,
                      completed: false,
                      success: undefined,
                      completedAt: undefined,
                      wokenBy: newWokenBy,
                      updatedAt: Date.now(),
                    }
                  : s,
              ),
            }
          }
          return prev
        }
        const childModel = ev.model || prev.model
        const childReasoning = normalizeReasoningFor(
          childModel,
          ev.reasoningLevel,
          prev.availableModels,
        )
        const snapshot: SessionSnapshot = {
          id: newSessionId,
          title: ev.title || 'Sub-agent',
          workspace: ev.workspace || prev.sessions[0]?.workspace || '~/',
          model: childModel,
          reasoningLevel: childReasoning,
          createdAt: ev.createdAt || receivedAt(ev),
          updatedAt: Date.now(),
          messageCount: 0,
          totalInputTokens: 0,
          totalOutputTokens: 0,
          cacheReadTokens: 0,
          parentSessionId: ev.parentSessionId,
          task: ev.task,
          agentType: ev.agentType,
          kanbanTaskId: ev.kanbanTaskId,
          taskId: ev.taskId,
          coordinationStrategy: normalizeCoordinationStrategy(
            ev.coordinationStrategy || prev.coordinationStrategy,
          ),
          completed: false,
          // Provenance: resume events carry an explicit wokenBy ("agent"
          // or "operator"); brand-new spawns are always agent-initiated
          // (parent created them); root sessions with no parent are
          // operator-initiated. The sidebar surfaces this as a chip.
          wokenBy: ev.resumed
            ? (ev.wokenBy === 'operator' ? 'rewoken-operator' : 'rewoken-agent')
            : ev.parentSessionId
              ? 'agent'
              : 'operator',
        }
        // If the new session happens to be attached to the currently
        // active session, initialize its slice in the archive so events
        // routed to it stream in. Otherwise also archive it.
        const freshSlice = emptySlice(
          snapshot.model,
          childReasoning,
          prev.availableModels,
          snapshot.coordinationStrategy,
        )
        // Seed the slice with an initial user message from `task` so the
        // conversation pane is non-empty the moment you click into a
        // child session. Also stash the system prompt on the slice so
        // the conversation header can render it. Without this, judge /
        // calibrator child panes look empty until the runner's
        // text_delta events catch up.
        if (ev.task && ev.task.trim()) {
          const userMsgId = `${newSessionId}-seed-user`
          freshSlice.messages = [
            {
              id: userMsgId,
              role: 'user',
              parts: [{ type: 'text', text: ev.task }],
              createdAt: ev.createdAt || receivedAt(ev),
            },
          ]
        }
        if (ev.systemPrompt && ev.systemPrompt.trim()) {
          freshSlice.systemPrompt = ev.systemPrompt
        }
        const archive = {
          ...prev.sessionArchive,
          [newSessionId]: freshSlice,
        }
        // Patch parent's childSessionIds list.
        const updatedSessions = prev.sessions.map((s) =>
          s.id === ev.parentSessionId
            ? {
                ...s,
                childSessionIds: [
                  ...(s.childSessionIds ?? []),
                  newSessionId,
                ],
                updatedAt: Date.now(),
              }
            : s,
        )
        // Insert the new snapshot just below its parent if we can find it.
        const parentIdx = updatedSessions.findIndex(
          (s) => s.id === ev.parentSessionId,
        )
        if (parentIdx >= 0) {
          updatedSessions.splice(parentIdx + 1, 0, snapshot)
        } else {
          updatedSessions.unshift(snapshot)
        }
        return {
          ...prev,
          sessionArchive: archive,
          sessions: updatedSessions,
        }
      }
      if (ev.type === 'session_branched') {
        // Bridge has cloned every file on disk (transcript, sidecars,
        // project dir) and hands back the id remap. Mirror it in the
        // in-memory snapshot graph AND seed an archive slice for every
        // clone from the renderer's own state, so the fork opens with
        // its full tool timeline / artifacts / sub-agent cards instead
        // of a text-only synthesis from the transcript. App.tsx's
        // post-event effect then persists the slices + index and
        // switches to the new session — the reducer stays pure.
        const remap = (ev.idRemap || {}) as Record<string, string>
        const now = Date.now()
        const cutoff =
          typeof ev.messageCreatedAt === 'number' && ev.messageCreatedAt > 0
            ? ev.messageCreatedAt
            : null
        const recordsUntil =
          typeof ev.compactionRecordsUntil === 'number' ? ev.compactionRecordsUntil : null
        const cloned: SessionSnapshot[] = []
        const nextArchive = { ...prev.sessionArchive }
        for (const [oldId, newId] of Object.entries(remap)) {
          if (typeof oldId !== 'string' || typeof newId !== 'string') continue
          const orig = prev.sessions.find((s) => s.id === oldId)
          if (!orig) continue
          const isParent = oldId === ev.originalSessionId
          const remappedParent = orig.parentSessionId
            ? remap[orig.parentSessionId] ?? orig.parentSessionId
            : undefined
          const source = sliceForSession(prev, oldId)
          const seeded = source
            ? forkSliceForBranch(
                source,
                remap,
                isParent ? cutoff : null,
                isParent ? recordsUntil : null,
                isParent && Array.isArray(ev.kanbanCards) ? ev.kanbanCards : null,
              )
            : undefined
          if (seeded) nextArchive[newId] = seeded
          const childIds = prev.sessions
            .filter((s) => s.parentSessionId === oldId && typeof remap[s.id] === 'string')
            .map((s) => remap[s.id])
          cloned.push({
            ...orig,
            id: newId,
            title: isParent ? ev.newName : orig.title,
            parentSessionId: isParent ? undefined : remappedParent,
            childSessionIds: childIds.length > 0 ? childIds : undefined,
            messageCount: seeded ? seeded.messages.length : orig.messageCount,
            createdAt: now,
            updatedAt: now,
            harnessSessionId: undefined,
            // A clone has spent nothing; see forkSliceForBranch.
            totalInputTokens: 0,
            totalOutputTokens: 0,
            cacheReadTokens: 0,
            totalCost: 0,
          })
        }
        if (cloned.length === 0) return prev
        return {
          ...prev,
          sessions: [...prev.sessions, ...cloned],
          sessionArchive: nextArchive,
          toast: {
            id: nextId('toast'),
            message: `Forked to "${ev.newName}"`,
            tone: 'ok',
            at: now,
          },
        }
      }
      if (ev.type === 'session_completed') {
        const artifactPath = (ev as any).artifactPath as string | undefined
        const createdFiles = ((ev as any).createdFiles as string[] | undefined) ?? []
        const sub = prev.subagents[ev.sessionId!]
        // If the completed session has an artifact, add to parent's artifacts
        let nextArtifacts = prev.artifacts
        const addCompletedArtifact = (path: string, operation: string) => {
          if (!path || !sub || nextArtifacts.some((a) => a.path === path)) return
          const filename = path.split('/').pop() ?? path
          const ext = filename.includes('.') ? filename.split('.').pop()?.toLowerCase() ?? '' : ''
          nextArtifacts = [
            ...nextArtifacts,
            {
              id: `${ev.sessionId!}:${path}`,
              path,
              filename,
              creator: ev.sessionId!,
              creatorLabel: sub.label ?? 'Subagent',
              createdAt: Date.now(),
              fileType: ext,
              operation,
            },
          ]
        }
        if (artifactPath) {
          addCompletedArtifact(artifactPath, 'subagent_artifact')
        }
        for (const path of createdFiles) {
          addCompletedArtifact(path, path === artifactPath ? 'subagent_artifact' : 'write')
        }
        // Also scan the child's archived slice for write_file calls
        const childSlice = prev.sessionArchive[ev.sessionId!]
        if (childSlice && sub) {
          for (const changeSet of childSlice.fileChanges) {
            nextArtifacts = upsertArtifactsFromChangeSet(
              nextArtifacts,
              changeSet,
              ev.sessionId!,
              sub.label ?? 'Subagent',
            )
          }
          const childTcs = Object.values(childSlice.toolCalls)
          for (const tc of childTcs) {
            if (FILE_WRITE_TOOLS.has(tc.name) && !tc.isError && tc.arguments) {
              const args = tc.arguments as Record<string, unknown>
              const fp = String(args.path ?? args.file_path ?? args.file ?? '')
              if (fp && !nextArtifacts.some((a) => a.path === fp)) {
                const fn = fp.split('/').pop() ?? fp
                const ext2 = fn.includes('.') ? fn.split('.').pop()?.toLowerCase() ?? '' : ''
                nextArtifacts = [
                  ...nextArtifacts,
                  {
                    id: tc.id,
                    path: fp,
                    filename: fn,
                    creator: ev.sessionId!,
                    creatorLabel: sub.label ?? 'Subagent',
                    createdAt: Date.now(),
                    fileType: ext2,
                    operation: 'write',
                  },
                ]
              }
            }
          }
        }
        // A general sub-agent acts on the screen with its parent's computer
        // tools, so its frames open the parent's entry. When it finishes and
        // the parent is between turns, nothing is left on the screen.
        const parentId = sessionTreeIndex(prev.sessions).byId.get(ev.sessionId!)?.parentSessionId
        const parentStreaming = parentId === prev.activeSessionId
          ? prev.isStreaming
          : !!(parentId && prev.sessionArchive[parentId]?.isStreaming)
        return {
          ...prev,
          artifacts: nextArtifacts,
          sessions: prev.sessions.map((s) =>
            s.id === ev.sessionId
              ? {
                  ...s,
                  completed: true,
                  completedAt: Date.now(),
                  success: ev.success,
                  totalInputTokens: ev.inputTokens ?? s.totalInputTokens,
                  totalOutputTokens: ev.outputTokens ?? s.totalOutputTokens,
                }
              : s,
          ),
          ...endDirectComputerUse(prev, [ev.sessionId, parentStreaming ? undefined : parentId]),
        }
      }
      // ─── Computer-use events ──────────────────────────────────
      if (ev.type === 'computer_session_start') {
        const sessionId = ev.sessionId!
        releaseFrame(prev.computerSessions[sessionId]?.latestFrame)
        const next: ComputerSessionState = {
          sessionId,
          parentSessionId: ev.parentSessionId,
          goal: ev.goal,
          targetApp: ev.targetApp,
          status: 'running',
          history: [],
          frameCount: 0,
        }
        return {
          ...prev,
          computerSessions: { ...prev.computerSessions, [sessionId]: next },
          computerActive: true,
        }
      }
      if (ev.type === 'screenshot_frame') {
        const sessionId = ev.sessionId!
        const existing: ComputerSessionState =
          prev.computerSessions[sessionId] ?? {
            sessionId,
            goal: '',
            status: 'running',
            history: [],
            frameCount: 0,
            // No computer_session_start: the session's own agent is on the screen.
            direct: true,
          }
        // The agent's own use resumes in a later turn; a run that ended stays ended.
        const status = existing.direct ? 'running' : existing.status
        const frame = frameFromEvent(ev)
        const isActiveSession = sessionId === prev.activeSessionId
        if (isActiveSession) {
          releaseFrame(existing.latestFrame)
          retainFrame(frame)
          return {
            ...prev,
            toolCalls: attachFrameToLatestTool(prev.toolCalls, prev.toolCallOrder, frame),
            computerSessions: {
              ...prev.computerSessions,
              [sessionId]: {
                ...existing,
                status,
                frameCount: existing.frameCount + 1,
                latestFrame: frame,
              },
            },
          }
        }
        // Non-active session: also poke the archived slice so when the
        // user switches to it later, the frames are visible inline.
        const archivedSlice = prev.sessionArchive[sessionId]
        const nextArchive = archivedSlice
          ? {
              ...prev.sessionArchive,
              [sessionId]: {
                ...archivedSlice,
                toolCalls: attachFrameToLatestTool(
                  archivedSlice.toolCalls,
                  archivedSlice.toolCallOrder,
                  frame,
                ),
              },
            }
          : prev.sessionArchive
        releaseFrame(existing.latestFrame)
        retainFrame(frame)
        return {
          ...prev,
          sessionArchive: nextArchive,
          computerSessions: {
            ...prev.computerSessions,
            [sessionId]: {
              ...existing,
              status,
              frameCount: existing.frameCount + 1,
              latestFrame: frame,
            },
          },
        }
      }
      if (ev.type === 'action_planned') {
        const sessionId = ev.sessionId!
        const existing = prev.computerSessions[sessionId]
        if (!existing) return prev
        return {
          ...prev,
          computerSessions: {
            ...prev.computerSessions,
            [sessionId]: {
              ...existing,
              status: existing.direct ? 'running' : existing.status,
              plannedAction: {
                action: ev.action,
                description: ev.description,
                x: ev.x,
                y: ev.y,
                w: ev.w,
                h: ev.h,
                plannedAt: Date.now(),
              },
            },
          },
        }
      }
      if (ev.type === 'action_executed') {
        const sessionId = ev.sessionId!
        const existing = prev.computerSessions[sessionId]
        if (!existing) return prev
        return {
          ...prev,
          computerSessions: {
            ...prev.computerSessions,
            [sessionId]: {
              ...existing,
              status: existing.direct ? 'running' : existing.status,
              plannedAction: undefined,
              history: [
                ...existing.history,
                {
                  action: ev.action,
                  success: ev.success,
                  durationMs: ev.durationMs,
                  at: Date.now(),
                },
              ].slice(-50),
            },
          },
        }
      }
      if (ev.type === 'computer_session_end') {
        const sessionId = ev.sessionId!
        const existing = prev.computerSessions[sessionId]
        if (!existing) return prev
        const next = {
          ...existing,
          // `stuck`: the run ended without finishing (a jev run blocked or
          // waiting for confirmation), which is not a failure.
          status:
            ev.outcome === 'done'
              ? ('done' as const)
              : ev.outcome === 'cancelled'
                ? ('cancelled' as const)
                : ev.outcome === 'stuck'
                  ? ('stopped' as const)
                  : ('failed' as const),
          summary: ev.summary,
        }
        const updatedMap = { ...prev.computerSessions, [sessionId]: next }
        return {
          ...prev,
          computerSessions: updatedMap,
          computerActive: computerRunActive(updatedMap),
        }
      }
      if (ev.type === 'emergency_stop') {
        // Flip every running session to cancelled. The bridge will
        // then emit computer_session_end events as the sub-agents
        // actually unwind.
        const nextMap: Record<string, ComputerSessionState> = {}
        for (const [id, s] of Object.entries(prev.computerSessions)) {
          nextMap[id] =
            s.status === 'running' ? { ...s, status: 'cancelled' } : s
        }
        return {
          ...prev,
          computerSessions: nextMap,
          computerActive: false,
          toast: {
            id: nextId('toast'),
            message: `Emergency stop (${ev.stopped ?? 0} tasks)`,
            tone: 'warn',
            at: Date.now(),
          },
        }
      }
      if (ev.type === 'emergency_stop_report') {
        // The Slack gateway and the scheduler daemon stop their own work:
        // say which processes confirmed it, and which did not.
        return {
          ...prev,
          toast: {
            id: nextId('toast'),
            message: ev.message,
            tone: ev.processes.every((p) => p.confirmed) ? 'info' : 'warn',
            at: Date.now(),
          },
        }
      }
      if (ev.type === 'permission_request') {
        return {
          ...prev,
          permissionQueue: [
            {
              requestId: ev.requestId,
              sessionId: ev.sessionId,
              level: ev.level,
              prompt: ev.prompt,
              reason: ev.reason,
              details: ev.details,
            },
            ...prev.permissionQueue.filter((p) => p.requestId !== ev.requestId),
          ],
        }
      }
      if (ev.type === 'skill_candidate') {
        return {
          ...prev,
          skillCandidateQueue: [
            {
              candidateId: ev.candidateId,
              sessionId: ev.sessionId,
              name: ev.name ?? '(unnamed)',
              description: ev.description ?? '',
              skillType: ev.skillType ?? 'build',
              bodyPreview: ev.bodyPreview ?? '',
              triggers: ev.triggers ?? [],
              tags: ev.tags ?? [],
              guardVerdict: ev.guardVerdict ?? 'safe',
              guardSummary: ev.guardSummary ?? '',
              draftedAt: ev.draftedAt ?? Date.now(),
              sourceTurnId: ev.sourceTurnId,
              existingSkill: ev.existingSkill,
            },
            ...prev.skillCandidateQueue.filter(
              (c) => c.candidateId !== ev.candidateId,
            ),
          ],
        }
      }
      if (ev.type === 'skill_drafter_pass') {
        const finishedAt = ev.ranAt ?? Date.now()
        // Pair with the started event by runId. If no matching
        // started entry exists (started event lost, renderer launched
        // mid-run), fall back to the most recent in-flight run for
        // the same session so the activity feed still pairs them.
        const runs = prev.drafterRuns ?? []
        const targetRunId = ev.runId
        let updated = runs
        if (targetRunId) {
          const idx = runs.findIndex((r) => r.runId === targetRunId)
          if (idx >= 0) {
            updated = [...runs]
            updated[idx] = {
              ...updated[idx],
              finishedAt,
              decision: ev.decision,
              rationale: ev.rationale,
              candidateName: ev.name,
              candidateId: ev.candidateId,
            }
          }
        }
        if (updated === runs) {
          // Fallback: oldest-in-flight for this session.
          const sessionId = (ev as any).sessionId as string | undefined
          const idx = runs.findIndex(
            (r) => r.finishedAt === undefined && r.sessionId === sessionId,
          )
          if (idx >= 0) {
            updated = [...runs]
            updated[idx] = {
              ...updated[idx],
              finishedAt,
              decision: ev.decision,
              rationale: ev.rationale,
              candidateName: ev.name,
              candidateId: ev.candidateId,
            }
          }
        }
        return {
          ...prev,
          drafterRuns: updated,
          drafterActivity: {
            ...prev.drafterActivity,
            lastDecision: ev.decision,
            lastRationale: ev.rationale,
            lastModel: ev.model,
            lastRanAt: finishedAt,
            lastCandidateName: ev.name,
            lastCandidateId: ev.candidateId,
          },
        }
      }
      if (ev.type === 'skill_drafter_run_linked') {
        const runs = prev.drafterRuns ?? []
        const idx = runs.findIndex((r) => r.runId === ev.runId)
        if (idx < 0) return prev
        const updated = [...runs]
        updated[idx] = {
          ...updated[idx],
          subagentSessionId: ev.subagentSessionId,
        }
        return { ...prev, drafterRuns: updated }
      }
      if (ev.type === 'skill_drafter_started') {
        const sessionId = (ev as any).sessionId as string | undefined
        const newRun = {
          runId: ev.runId,
          sessionId: sessionId ?? '',
          startedAt: ev.startedAt ?? Date.now(),
          trigger: ev.trigger,
          guidance: ev.guidance ?? '',
          loadedSkills: ev.loadedSkills ?? [],
          allSkillsCount: ev.allSkillsCount ?? 0,
          conversationCharCount: ev.conversationCharCount ?? 0,
          model: ev.model ?? '',
        }
        // Cap at 25 so the rolling list doesn't grow unbounded across
        // a long session.
        const runs = [newRun, ...(prev.drafterRuns ?? [])].slice(0, 25)
        return {
          ...prev,
          drafterRuns: runs,
        }
      }
      if (ev.type === 'cadence_state') {
        return {
          ...prev,
          drafterActivity: {
            ...prev.drafterActivity,
            turnsSinceLastReview: ev.turnsSinceLastReview,
            turnsUntilTrip: ev.turnsUntilTrip,
            lastTrippedAt: ev.lastTrippedAt ?? prev.drafterActivity.lastTrippedAt,
          },
        }
      }
      if (ev.type === 'skill_candidate_resolved') {
        // H1: bridge emits ok=false when promote/discard refused
        // (name collision, invalid name, guard-dangerous after edit,
        // candidate not_found, …). Show a warn toast and leave the
        // candidate in the queue so the operator can edit + retry.
        const succeeded = ev.ok !== false
        if (!succeeded) {
          const reason = ev.reason || 'unknown reason'
          return {
            ...prev,
            toast: {
              id: nextId('toast'),
              message:
                ev.action === 'promote'
                  ? `Promote failed: ${reason}`
                  : `Discard failed: ${reason}`,
              tone: 'warn',
              at: Date.now(),
            },
          }
        }
        const pathFrag = ev.skillPath
          ? ` → ${ev.skillPath.split('/').slice(-2).join('/')}`
          : ''
        // Clean the dismissed set on resolve so it doesn't grow
        // unbounded over a long session.
        let nextDismissed = prev.dismissedSkillCandidates
        if (nextDismissed.has(ev.candidateId)) {
          nextDismissed = new Set(nextDismissed)
          nextDismissed.delete(ev.candidateId)
        }
        // Capture the resolved record from queue or disk-cache BEFORE
        // we filter it out — needed for the optimistic skillPromoted
        // push so the "learned" tab shows the promote without waiting
        // on a refreshPromotedSkills round-trip.
        const resolvedRecord =
          prev.skillCandidateQueue.find((c) => c.candidateId === ev.candidateId) ||
          (prev.skillCandidatesCache ?? []).find(
            (c) => c.candidateId === ev.candidateId,
          ) ||
          null
        // Drop the candidate from the on-disk pending cache so it
        // doesn't reappear from a stale snapshot. Previously only the
        // live queue was filtered — candidates loaded via
        // refreshSkillCandidates would stay visible after promote.
        let nextCandidatesCache = prev.skillCandidatesCache
        if (
          nextCandidatesCache &&
          nextCandidatesCache.some((c) => c.candidateId === ev.candidateId)
        ) {
          nextCandidatesCache = nextCandidatesCache.filter(
            (c) => c.candidateId !== ev.candidateId,
          )
        }
        // Optimistic in-memory push to the "learned" tab. The IPC
        // refresh on tab focus re-reads the events log and supersedes
        // this entry — but the live push covers the gap so the tab is
        // useful immediately after a promote.
        let nextPromotedCache = prev.skillPromotedCache
        if (ev.action === 'promote' && resolvedRecord) {
          // sourceSessionId: pulled from the candidate's own record
          // (the live queue carries sessionId; the on-disk cache
          // carries sourceSessionId). Lets the activity panel's
          // session-scoped filter keep the just-promoted skill visible
          // until the IPC refresh supersedes this optimistic entry.
          const candAsAny = resolvedRecord as {
            sessionId?: string
            sourceSessionId?: string
            body?: string
          }
          const optimistic: import('@shared/events').SkillPromotedRecord = {
            candidateId: ev.candidateId,
            name: resolvedRecord.name,
            description: resolvedRecord.description,
            triggers: resolvedRecord.triggers ?? [],
            tags: resolvedRecord.tags ?? [],
            promotedAt: Date.now(),
            skillPath: ev.skillPath ?? undefined,
            body: candAsAny.body ?? resolvedRecord.bodyPreview,
            bodyPreview: resolvedRecord.bodyPreview,
            actor: 'operator',
            sourceSessionId:
              candAsAny.sourceSessionId ?? candAsAny.sessionId,
          }
          const base = (nextPromotedCache ?? []).filter(
            (p) =>
              p.candidateId !== ev.candidateId && p.name !== resolvedRecord.name,
          )
          nextPromotedCache = [optimistic, ...base].slice(0, 100)
        }
        return {
          ...prev,
          dismissedSkillCandidates: nextDismissed,
          skillCandidateQueue: prev.skillCandidateQueue.filter(
            (c) => c.candidateId !== ev.candidateId,
          ),
          skillCandidatesCache: nextCandidatesCache,
          skillPromotedCache: nextPromotedCache,
          toast: {
            id: nextId('toast'),
            message:
              ev.action === 'promote'
                ? `Promoted skill${pathFrag}`
                : `Discarded skill candidate`,
            tone: ev.action === 'promote' ? 'ok' : 'info',
            at: Date.now(),
          },
        }
      }
      if (ev.type === 'subagent_event') {
        // Ignored at the session level for now; future: render in subagent
        // detail modal.
        return prev
      }
      if (ev.type === 'message_stop') return prev

      // Operator follow-ups sent mid-turn. The pending bubbles live
      // outside the session slice (keyed by session), so settle them
      // here; the placement of the message itself is a slice concern and
      // goes through the routing below with the bubbles attached.
      let followupPatch: Partial<HarnessState> | null = null
      let routed: BridgeEvent = ev
      if (
        ev.type === 'followup_queued' ||
        ev.type === 'followup_withdrawn' ||
        ev.type === 'followup_withdraw_failed' ||
        ev.type === 'followups_promoted' ||
        ev.type === 'inbox_injected'
      ) {
        const fsid = ev.sessionId || prev.activeSessionId
        const list = prev.pendingFollowups[fsid] ?? []
        if (ev.type === 'followup_queued') {
          if (!ev.clientId || !list.some((p) => p.clientId === ev.clientId)) return prev
          return {
            ...prev,
            pendingFollowups: {
              ...prev.pendingFollowups,
              [fsid]: list.map((p) =>
                p.clientId === ev.clientId
                  ? { ...p, force: ev.force, afterTurn: !!ev.afterTurn && !ev.force }
                  : p,
              ),
            },
          }
        }
        if (ev.type === 'followup_withdrawn') {
          const had = list.find((p) => p.clientId === ev.clientId)
          const restore = ev.restore && fsid === prev.activeSessionId
          return {
            ...prev,
            pendingFollowups: {
              ...prev.pendingFollowups,
              [fsid]: list.filter((p) => p.clientId !== ev.clientId),
            },
            inputDraft: restore
              ? restoreIntoDraft(prev.inputDraft, had?.content ?? ev.content)
              : prev.inputDraft,
            pendingAttachments:
              restore && had?.composerAttachments?.length
                ? [...had.composerAttachments, ...prev.pendingAttachments]
                : prev.pendingAttachments,
          }
        }
        if (ev.type === 'followup_withdraw_failed') {
          // The agent read it before the take-back arrived; its injection
          // event places it in the transcript. Just stop "taking back…".
          return {
            ...prev,
            pendingFollowups: {
              ...prev.pendingFollowups,
              [fsid]: list.map((p) =>
                p.clientId === ev.clientId ? { ...p, withdrawing: false } : p,
              ),
            },
          }
        }
        const landed = new Set(
          ev.items.map((i) => i.clientId).filter((c): c is string => !!c),
        )
        if (landed.size > 0) {
          const attached = list.filter((p) => landed.has(p.clientId))
          routed = { ...ev, pending: attached }
          followupPatch = {
            pendingFollowups: {
              ...prev.pendingFollowups,
              [fsid]: list.filter((p) => !landed.has(p.clientId)),
            },
          }
        }
      }

      // A model or mode the app showed for a session at once, which the
      // bridge or the gateway refused: show what the session had before.
      // The refusal goes on to the session's chat below.
      if (ev.type === 'system_event' && ev.sessionId) {
        prev = undoRefusedChange(prev, ev.sessionId, ev.subtype, ev.details)
        answerAutopilot(ev.sessionId, ev.subtype, ev.message, ev.details)
        answerKanbanCard(ev.sessionId, ev.subtype, ev.message, ev.details)
      }

      // Session-scoped events: route to the right slice.
      const sessionId = (ev as any).sessionId as string | undefined
      const isActive = !sessionId || sessionId === prev.activeSessionId

      if (isActive) {
        const nextSlice = foldEvent(sliceFromState(prev), routed)
        // Update the session snapshot's summary numbers when usage lands.
        let sessions = prev.sessions
        if (ev.type === 'usage' || ev.type === 'usage_snapshot') {
          sessions = prev.sessions.map((s) =>
            s.id === prev.activeSessionId
              ? {
                  ...s,
                  updatedAt: Date.now(),
                  totalInputTokens: nextSlice.usage.totalInputTokens,
                  totalOutputTokens: nextSlice.usage.totalOutputTokens,
                  cacheReadTokens: nextSlice.usage.totalCacheReadTokens,
                  totalCost: nextSlice.usage.totalCost,
                  messageCount: nextSlice.messages.length,
                }
              : s,
          )
        } else if (ev.type === 'turn_complete') {
          sessions = prev.sessions.map((s) =>
            s.id === prev.activeSessionId
              ? {
                  ...s,
                  updatedAt: Date.now(),
                  messageCount: nextSlice.messages.length,
                }
              : s,
          )
        }
        // The agent is off the screen once its turn ends.
        const computerPatch =
          ev.type === 'turn_complete' && !nextSlice.isStreaming
            ? endDirectComputerUse(prev, [prev.activeSessionId])
            : null
        return { ...prev, ...nextSlice, sessions, ...followupPatch, ...computerPatch }
      }

      // Non-active: update or create the archived slice, and also
      // bump the session row's messageCount / updatedAt so the
      // sidebar list reflects background sub-agent activity AND so
      // targeted persistence has accurate metadata for the row.
      // Without this the swarm panel rows stayed at "empty" and were
      // dropped from persistence entirely.
      const sessionSnapshot = sessionTreeIndex(prev.sessions).byId.get(sessionId!)
      const existingArchive =
        prev.sessionArchive[sessionId!] ??
        emptySlice(
          sessionSnapshot?.model || prev.model,
          sessionSnapshot?.reasoningLevel || prev.reasoningLevel,
          prev.availableModels,
          normalizeCoordinationStrategy(
            sessionSnapshot?.coordinationStrategy || prev.coordinationStrategy,
          ),
        )
      const updated = foldEvent(existingArchive, routed)
      // Only replace the row when a number it shows actually moved. Most
      // background events are thinking/tool deltas that change none of
      // these; replacing the ~1.5k-row `sessions` array for each of them
      // (just to bump updatedAt) invalidated the sidebar tree, every
      // row's memo and the cost roll-ups on every sub-agent token.
      // No row at all (events that beat their session's registration):
      // there is nothing to update, and mapping ~1.5k rows per event to
      // find that out stalled the window for seconds under a busy stream.
      const rowChanged =
        !!sessionSnapshot &&
        (sessionSnapshot.messageCount !== updated.messages.length ||
        sessionSnapshot.totalInputTokens !== updated.usage.totalInputTokens ||
        sessionSnapshot.totalOutputTokens !== updated.usage.totalOutputTokens ||
        sessionSnapshot.cacheReadTokens !== updated.usage.totalCacheReadTokens ||
        sessionSnapshot.totalCost !== updated.usage.totalCost)
      const updatedSessions = rowChanged
        ? prev.sessions.map((s) =>
            s.id === sessionId
              ? {
                  ...s,
                  messageCount: updated.messages.length,
                  updatedAt: Date.now(),
                  totalInputTokens: updated.usage.totalInputTokens,
                  totalOutputTokens: updated.usage.totalOutputTokens,
                  cacheReadTokens: updated.usage.totalCacheReadTokens,
                  totalCost: updated.usage.totalCost,
                }
              : s,
          )
        : prev.sessions
      const computerPatch =
        ev.type === 'turn_complete' && !updated.isStreaming
          ? endDirectComputerUse(prev, [sessionId])
          : null
      return {
        ...prev,
        sessions: updatedSessions,
        sessionArchive: { ...prev.sessionArchive, [sessionId!]: updated },
        ...followupPatch,
        ...computerPatch,
      }
    })
  },

  setInputDraft(v) {
    set({ inputDraft: v })
  },

  async sendMessage(content, opts) {
    const state = useHarness.getState()
    const keepComposer = !!opts?.keepComposer
    if (!content.trim() && (keepComposer || state.pendingAttachments.length === 0)) return
    const id = nextId('msg')
    const sessionId = state.activeSessionId
    const afterTurn = !!opts?.afterTurn
    const force = !!opts?.force && !afterTurn
    // The agent is mid-turn: this is a follow-up for that turn, not a new
    // turn. Hold it as a pending bubble until the bridge says where it
    // landed (see inbox_injected / followups_promoted).
    const followup = state.isStreaming
    const parts: MessagePart[] = []
    if (content.trim()) parts.push({ type: 'text', text: content })
    const attachments = keepComposer ? [] : state.pendingAttachments
    const messageAttachments =
      attachments.length > 0
        ? attachments.map((a) => ({
            id: a.id,
            type: a.type,
            // Video composer-tray previews are blob: URLs (cheap,
            // ephemeral). For the persisted message we swap in a
            // data: URL built from the same base64 we're about to
            // send, so the preview survives session reload — blob:
            // URLs are document-scoped and would 404 after restart.
            // Images already use data: URLs at attach time.
            previewUrl:
              a.type === 'video'
                ? `data:${a.mimeType};base64,${a.dataBase64}`
                : a.previewUrl,
            name: a.filename,
            mimeType: a.mimeType,
            sizeBytes: a.sizeBytes,
            // The text stays out of the persisted message: it is in the
            // transcript, and a long page would bloat every session save.
            ...(a.appshot ? { appshot: appshotSummary(a.appshot) } : {}),
          }))
        : undefined
    if (followup) {
      set((prev) => ({
        pendingFollowups: {
          ...prev.pendingFollowups,
          [sessionId]: [
            ...(prev.pendingFollowups[sessionId] ?? []),
            {
              clientId: id,
              content,
              attachments: messageAttachments,
              composerAttachments: attachments.length > 0 ? attachments : undefined,
              force,
              afterTurn,
              createdAt: Date.now(),
            },
          ],
        },
        ...(keepComposer ? {} : { inputDraft: '', pendingAttachments: [] }),
      }))
    } else {
      const bubble = {
        id,
        role: 'user',
        parts,
        createdAt: Date.now(),
        attachments: messageAttachments,
      } as Message
      if (messageAttachments && sendMayBeRefused(state.sessions, sessionId)) {
        // With the previews the bubble shows: a video's blob: URL is freed below.
        refusableAttachments.set(
          bubble,
          attachments.map((a, i) => ({ ...a, previewUrl: messageAttachments[i].previewUrl })),
        )
      }
      set((prev) => ({
        messages: [...prev.messages, bubble],
        ...(keepComposer ? {} : { inputDraft: '', pendingAttachments: [] }),
      }))
      // The bridge logs the reply but not this message: a window that dies
      // during the turn would lose it.
      schedulePersistSession(sessionId)
    }
    // Free the blob: URLs that backed the composer tray previews —
    // the sent-message attachment now references a fresh data: URL
    // and nothing else points at the blob. Without this, every video
    // attach leaks ~20MB until the page unloads.
    for (const a of attachments) {
      if (a.type === 'video' && a.previewUrl.startsWith('blob:')) {
        try { URL.revokeObjectURL(a.previewUrl) } catch { /* noop */ }
      }
    }
    const api = (window as any).harness
    const cmd: any = {
      type: 'send_message',
      sessionId,
      content,
      // Always include the model so the bridge uses the correct
      // provider — especially important for resumed sessions where
      // the bridge may have been restarted since the session was last
      // active and doesn't remember the model choice.
      model: state.model,
      reasoningLevel: state.reasoningLevel,
      coordinationStrategy: state.coordinationStrategy,
      // Lets the bridge's follow-up events name this message, whichever
      // way it ends up being delivered.
      clientId: id,
    }
    if (followup) {
      cmd.followup = true
      cmd.force = force
      cmd.afterTurn = afterTurn
    }
    // What it has spent, as with switch_session: a bridge restarted since
    // restores the session on this message.
    if (state.usage?.totalCost) cmd.totalCost = state.usage.totalCost
    const activeSnapshot = state.sessions.find((s) => s.id === sessionId)
    // A sub-agent's pane names its parent: a gateway sub-agent's first run
    // has saved nothing the bridge could read it from.
    if (activeSnapshot?.parentSessionId) cmd.parentSessionId = activeSnapshot.parentSessionId
    if (activeSnapshot?.parentSessionId && state.messages.length > 0) {
      const contextSummary = extractConversationSummary(state.messages, state.toolCalls)
      if (contextSummary) {
        cmd.contextSummary = contextSummary
      }
    }
    if (attachments.length > 0) {
      cmd.attachments = attachments.map((a) => ({
        type: a.type,
        mimeType: a.mimeType,
        dataBase64: a.dataBase64,
        ...(a.filename ? { filename: a.filename } : {}),
        ...(a.sizeBytes ? { sizeBytes: a.sizeBytes } : {}),
        ...(a.appshot ? { appshot: a.appshot } : {}),
      }))
    }
    if (api) {
      await api.sendCommand(cmd)
    } else {
      ;(window as any).__harnessDemo?.send(content)
    }
  },

  async injectFollowupNow(sessionId, clientId) {
    set((prev) => ({
      pendingFollowups: {
        ...prev.pendingFollowups,
        [sessionId]: (prev.pendingFollowups[sessionId] ?? []).map((p) =>
          p.clientId === clientId ? { ...p, force: true } : p,
        ),
      },
    }))
    const api = (window as any).harness
    if (api)
      await api.sendCommand({ type: 'followup_control', sessionId, clientId, action: 'inject' })
  },

  async withdrawFollowup(sessionId, clientId) {
    // Not optimistic: the bridge's inbox decides whether the agent read
    // it first. followup_withdrawn hands the text back;
    // followup_withdraw_failed (or the injection event) means it went in.
    set((prev) => ({
      pendingFollowups: {
        ...prev.pendingFollowups,
        [sessionId]: (prev.pendingFollowups[sessionId] ?? []).map((p) =>
          p.clientId === clientId ? { ...p, withdrawing: true } : p,
        ),
      },
    }))
    const api = (window as any).harness
    if (api)
      await api.sendCommand({
        type: 'followup_control',
        sessionId,
        clientId,
        action: 'withdraw',
        restore: true,
      })
  },

  async withdrawAllFollowups(sessionId) {
    const pending = useHarness.getState().pendingFollowups[sessionId] ?? []
    // Newest first: each restored text is prepended to the draft, so the
    // composer ends up reading in the order they were typed.
    for (const p of [...pending].reverse()) {
      // Cut-ins are already interrupting for their message; leave them.
      if (!p.withdrawing && !p.force) await useHarness.getState().withdrawFollowup(sessionId, p.clientId)
    }
  },

  async stopSubagents() {
    const api = (window as any).harness
    if (api)
      await api.sendCommand({
        type: 'force_cancel',
        sessionId: useHarness.getState().activeSessionId,
        scope: 'subagents',
      })
  },

  async operatorTalk(sessionId, content, force = false) {
    const text = (content ?? '').trim()
    if (!sessionId || !text) return
    const api = (window as any).harness
    if (!api) return
    // A sub-agent names its parent (see send_message).
    const parentSessionId = get().sessions.find((s) => s.id === sessionId)?.parentSessionId
    await api.sendCommand({
      type: 'operator_talk',
      sessionId,
      content: text,
      force: !!force,
      ...(parentSessionId ? { parentSessionId } : {}),
    })
  },

  async addOperatorKanbanCard(payload) {
    const api = (window as any).harness
    if (!api?.sendCommand) return
    const title = (payload.title ?? '').trim()
    if (!payload.sessionId || !title) return
    await api.sendCommand({
      type: 'kanban_operator_create',
      sessionId: payload.sessionId,
      title,
      body: payload.body?.trim() || undefined,
      assignee: payload.assignee?.trim() || undefined,
      priority: payload.priority,
      parents: payload.parents?.length ? payload.parents : undefined,
      children: payload.children?.length ? payload.children : undefined,
    })
  },

  async setKanbanAutopilot(sessionId, enabled) {
    if (!sessionId) return
    // Optimistic update so the toggle responds even if the bridge
    // swallows the IPC (silent no-ops used to leave the UI stuck out
    // of sync after a bridge restart — UI said ON, bridge said OFF,
    // clicking sent ON→OFF which matched the bridge's OFF → same-value
    // short-circuit emitted no event → toggle never moved). The bridge
    // now always emits a reconcile event, so any divergence between
    // optimism and bridge truth corrects within one IPC round-trip.
    // A refusal (`control_command_skipped`, with this request id) takes
    // the change back.
    const current = useHarness.getState()
    const before =
      sessionId === current.activeSessionId
        ? current.autoDispatchEnabled
        : current.sessionArchive?.[sessionId]?.autoDispatchEnabled
    const requestId = before === undefined ? undefined : showChange(autopilotChanges, sessionId, before)
    set((prev) => {
      if (sessionId === prev.activeSessionId) {
        return { autoDispatchEnabled: enabled }
      }
      const archived = prev.sessionArchive?.[sessionId]
      if (!archived) return {}
      return {
        sessionArchive: {
          ...prev.sessionArchive,
          [sessionId]: { ...archived, autoDispatchEnabled: enabled },
        },
      }
    })
    const api = (window as any).harness
    if (!api?.sendCommand) return
    await api.sendCommand({
      type: 'kanban_autopilot',
      sessionId,
      enabled,
      requestId,
    })
  },

  async cancelKanbanCard(sessionId, cardId) {
    await askKanbanCard('kanban_operator_cancel', sessionId, cardId)
  },

  async unblockKanbanCard(sessionId, cardId) {
    await askKanbanCard('kanban_operator_unblock', sessionId, cardId)
  },

  async forceDispatchKanbanCard(sessionId, cardId) {
    await askKanbanCard('kanban_operator_force_dispatch', sessionId, cardId)
  },

  async reassignKanbanCard(sessionId, cardId, assignee) {
    await askKanbanCard('kanban_operator_reassign', sessionId, cardId, {
      assignee: (assignee ?? '').trim() || undefined,
    })
  },

  async cancelTurn() {
    // Mark the turn's in-flight state as cancelled so spinners stop and
    // tool chips show error. Background sub-agents are NOT touched: they
    // outlive the turn that spawned them, and stopping a reply shouldn't
    // kill research running beside it (stopSubagents does that). We do
    // NOT flip `isStreaming` to false so the cancel button stays visible
    // as a recovery path. The real `turn_complete` from the bridge
    // handles that.
    set((prev) => {
      // Stop any spinning tool calls
      const nextToolCalls = { ...prev.toolCalls }
      for (const [id, tc] of Object.entries(prev.toolCalls)) {
        if (tc.status === 'running') {
          nextToolCalls[id] = {
            ...tc,
            status: 'error',
            result: 'Cancelled',
            isError: true,
            durationMs: tc.durationMs ?? Math.round(Date.now() - tc.startedAt),
          }
        }
      }
      return {
        ...prev,
        toolCalls: nextToolCalls,
      }
    })
    const api = (window as any).harness
    const { activeSessionId, currentTurnId } = useHarness.getState()
    if (api)
      await api.sendCommand({
        type: 'force_cancel',
        sessionId: activeSessionId,
        scope: 'turn',
        ...(currentTurnId ? { turnId: currentTurnId } : {}),
      })
  },

  async setModel(model, reasoningLevel) {
    const current = useHarness.getState()
    const nextReasoning = normalizeReasoningFor(
      model,
      reasoningLevel ?? (model === current.model ? current.reasoningLevel : undefined),
      current.availableModels,
    )
    const requestId = showChange(modelChanges, current.activeSessionId, {
      model: current.model,
      reasoningLevel: current.reasoningLevel,
    })
    set((prev) => ({
      model,
      reasoningLevel: nextReasoning,
      usage: { ...prev.usage, contextWindow: contextWindowFor(model) },
      sessions: prev.sessions.map((s) =>
        s.id === prev.activeSessionId
          ? { ...s, model, reasoningLevel: nextReasoning }
          : s,
      ),
    }))
    const api = (window as any).harness
    if (api)
      await api.sendCommand({
        type: 'set_model',
        sessionId: useHarness.getState().activeSessionId,
        model,
        reasoningLevel: nextReasoning,
        coordinationStrategy: useHarness.getState().coordinationStrategy,
        requestId,
      })
  },

  async setReasoningLevel(reasoningLevel) {
    const state = useHarness.getState()
    await state.setModel(state.model, reasoningLevel)
  },

  async setCoordinationStrategy(strategy) {
    const normalized = normalizeCoordinationStrategy(strategy)
    const current = useHarness.getState()
    const requestId = showChange(modeChanges, current.activeSessionId, current.coordinationStrategy)
    set((prev) => ({
      coordinationStrategy: normalized,
      sessions: prev.sessions.map((s) =>
        s.id === prev.activeSessionId
          ? { ...s, coordinationStrategy: normalized, updatedAt: Date.now() }
          : s,
      ),
    }))
    const api = (window as any).harness
    if (api) {
      await api.sendCommand({
        type: 'set_coordination_strategy',
        sessionId: current.activeSessionId,
        coordinationStrategy: normalized,
        model: current.model,
        reasoningLevel: current.reasoningLevel,
        requestId,
      })
    }
  },

  openSubagent(id) {
    set({ activeSubagentId: id })
  },

  toggleCommandPalette(open, query) {
    set((prev) => ({ commandPaletteOpen: open ?? !prev.commandPaletteOpen, commandPaletteQuery: query ?? null }))
  },

  toggleMissionDashboard(open, tab) {
    set((prev) => ({
      missionDashboardOpen: open ?? !prev.missionDashboardOpen,
      missionDashboardTab: tab ?? prev.missionDashboardTab,
    }))
  },

  openDashboardTask(taskId) {
    set({
      missionDashboardOpen: true,
      missionDashboardTab: 'tasks',
      missionDashboardFocusTaskId: taskId,
    })
  },

  clearDashboardTaskFocus() {
    set({ missionDashboardFocusTaskId: null })
  },

  toggleMetricsDashboard(open) {
    set((prev) => ({ metricsDashboardOpen: open ?? !prev.metricsDashboardOpen }))
  },

  toggleArtifactsBrowser(open, focusPath) {
    set((prev) => {
      const next = open ?? !prev.artifactsBrowserOpen
      return {
        artifactsBrowserOpen: next,
        // Only carry a focus path INTO an open; clear it on close so
        // reopening from the title bar doesn't jump to a stale selection.
        artifactsBrowserFocusPath: next ? focusPath ?? prev.artifactsBrowserFocusPath : null,
      }
    })
  },

  toggleMorningRoom(open) {
    set((prev) => ({ morningRoomOpen: open ?? !prev.morningRoomOpen }))
  },

  openRecallDrawer(query) {
    set({ recallDrawer: { open: true, query: query ?? '' } })
  },
  closeRecallDrawer() {
    set((prev) => ({ recallDrawer: { ...prev.recallDrawer, open: false } }))
  },

  toggleModelPicker(open) {
    set((prev) => ({ modelPickerOpen: open ?? !prev.modelPickerOpen }))
  },
  toggleSlackSetup(open) {
    set((prev) => ({ slackSetupOpen: open ?? !prev.slackSetupOpen }))
  },

  setFocusedPanel(p) {
    set({ focusedPanel: p })
  },

  async requestDemoBurst() {
    const api = (window as any).harness
    if (api) await api.requestDemoBurst()
  },

  async newSession(model, reasoningLevel, runtime) {
    // The suffix keeps two sessions started in one millisecond (Morning
    // Room's run-all) apart: the clock alone gave both one id.
    const newSessionId = `session-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`
    const state = useHarness.getState()
    const chosenModel = model || state.model
    const chosenReasoning = normalizeReasoningFor(
      chosenModel,
      reasoningLevel ?? (model ? undefined : state.reasoningLevel),
      state.availableModels,
    )
    const chosenStrategy = normalizeCoordinationStrategy(state.coordinationStrategy)
    const chosenRuntime: import('@shared/events').SessionRuntime = runtime ?? 'native'
    // A switch still loading from disk must not land on top of the new session.
    switchSeq++
    switchLoadingId = null

    set((prev) => {
      // Archive the current slice unless it's empty (nothing to save).
      const currentSlice = sliceFromState(prev)
      const hasContent =
        currentSlice.messages.length > 0 || currentSlice.isStreaming
      const archive = hasContent
        ? { ...prev.sessionArchive, [prev.activeSessionId]: currentSlice }
        : prev.sessionArchive

      const freshSlice = emptySlice(
        chosenModel,
        chosenReasoning,
        prev.availableModels,
        chosenStrategy,
        chosenRuntime,
      )
      const existingPanes = prev.sessionPanes.length > 0
        ? prev.sessionPanes
        : [{ id: 'pane-main', sessionId: prev.activeSessionId, createdAt: Date.now() }]
      const activePaneId = prev.activePaneId || existingPanes[0]?.id || 'pane-main'
      const sessionPanes = existingPanes.map((pane) =>
        pane.id === activePaneId ? { ...pane, sessionId: newSessionId } : pane,
      )
      return {
        ...prev,
        ...freshSlice,
        activeSessionId: newSessionId,
        sessionArchive: archive,
        sessionPanes,
        activePaneId,
        sessions: [
          {
            id: newSessionId,
            title: 'New session',
            workspace: prev.sessions[0]?.workspace ?? '~/',
            model: chosenModel,
            reasoningLevel: chosenReasoning,
            coordinationStrategy: chosenStrategy,
            runtime: chosenRuntime,
            createdAt: Date.now(),
            updatedAt: Date.now(),
            messageCount: 0,
            totalInputTokens: 0,
            totalOutputTokens: 0,
            cacheReadTokens: 0,
          },
          ...prev.sessions.filter((s) => s.id !== prev.activeSessionId || hasContent),
        ],
        toast: {
          id: nextId('toast'),
          message:
            chosenRuntime !== 'native'
              ? `New ${
                  chosenRuntime === 'claude_code'
                    ? 'Claude Code'
                    : chosenRuntime === 'codex_app_server'
                      ? 'Codex'
                      : chosenRuntime
                } session`
              : `New session (${chosenStrategy} · ${chosenModel.replace('claude-', '')})`,
          tone: 'info',
          at: Date.now(),
        },
      }
    })

    const api = (window as any).harness
    if (api)
      await api.sendCommand({
        type: 'new_session',
        sessionId: newSessionId,
        model: chosenModel,
        reasoningLevel: chosenReasoning,
        coordinationStrategy: chosenStrategy,
        runtime: chosenRuntime,
      })
    else (window as any).__harnessDemo?.stop?.()
  },

  async switchSession(sessionId) {
    const prev = useHarness.getState()
    // Taken before the early return: a click on the session already on
    // screen still cancels a slower switch away from it.
    const seq = ++switchSeq
    switchLoadingId = null
    if (sessionId === prev.activeSessionId) return
    // Gateway-mirrored sessions (Slack DMs) advance independently on
    // disk via the daemon process. The renderer's cached slice in
    // sessionArchive is a snapshot from whenever the user last
    // opened the session — by the next click it can be many turns
    // stale (operator kept chatting in Slack while looking at the
    // desktop). So by default we re-synthesize gateway sessions from
    // the live transcript on disk.
    //
    // EXCEPTION: when an in-flight turn is streaming into THIS app —
    // i.e. the operator continued the session in the desktop and is
    // watching the stream live — the cached archive slice is the
    // FRESHEST source. Background events keep folding into
    // sessionArchive[id] while the session isn't active (see the
    // non-active branch in handleEvent), so the partial stream is
    // intact there. Disk, by contrast, is STALE mid-turn: the
    // transcript only persists at turn boundaries. Re-synthesizing
    // from disk in that case throws away the in-progress stream buffer
    // the operator was watching and reverts to the last saved state.
    // So: keep the cached slice whenever it's mid-stream; only fall
    // back to the disk re-synthesis when there's no live stream to
    // lose. (isStreaming is set at turn_start and cleared only at the
    // matching turn_complete, so it reliably flags an active turn.)
    const targetMeta = prev.sessions.find((s) => s.id === sessionId)
    const isGateway = targetMeta?.agentType === 'gateway-slack'
    const cachedSlice = prev.sessionArchive[sessionId]
    const cachedIsStreaming = !!cachedSlice?.isStreaming
    let archivedSlice =
      isGateway && !cachedIsStreaming ? undefined : cachedSlice
    if (!archivedSlice) {
      // Try to load from disk.
      switchLoadingId = sessionId
      const loaded = await prev.loadPersistedSessionIntoArchive(sessionId)
      // A newer switch started while this one loaded: it wins.
      if (seq !== switchSeq) return
      switchLoadingId = null
      if (loaded) {
        archivedSlice = useHarness.getState().sessionArchive[sessionId]
      }
    }
    if (!archivedSlice) {
      prev.showToast('Session not found', 'warn')
      return
    }
    const targetSnapshot = prev.sessions.find((s) => s.id === sessionId)
    // The session's own events say which runtime and thread it is on; its
    // saved fields can be stale (harnessFromEvents).
    const harness = harnessFromEvents(archivedSlice.systemEvents)
    const runtime = harness.runtime ?? targetSnapshot?.runtime ?? archivedSlice.runtime ?? 'native'
    archivedSlice = {
      ...archivedSlice,
      runtime,
      harnessSessionId:
        harness.harnessSessionId ?? archivedSlice.harnessSessionId ?? targetSnapshot?.harnessSessionId,
      harnessModel: archivedSlice.harnessModel ?? harness.harnessModel,
      reasoningLevel: normalizeReasoningFor(
        archivedSlice.model,
        archivedSlice.reasoningLevel || targetSnapshot?.reasoningLevel,
        prev.availableModels,
      ),
      coordinationStrategy: normalizeCoordinationStrategy(
        archivedSlice.coordinationStrategy || targetSnapshot?.coordinationStrategy,
      ),
    }
    set((p) => {
      // Archive the current slice before swapping in the target.
      const currentSlice = sliceFromState(p)
      const newArchive = { ...p.sessionArchive, [p.activeSessionId]: currentSlice }
      // Remove the target from archive since it's now the active one.
      delete newArchive[sessionId]
      const existingPanes = p.sessionPanes.length > 0
        ? p.sessionPanes
        : [{ id: 'pane-main', sessionId: p.activeSessionId, createdAt: Date.now() }]
      // A session already open in a pane becomes active there; putting it
      // in the active pane too showed it twice.
      const shownIn = existingPanes.find((pane) => pane.sessionId === sessionId)
      const activePaneId = shownIn?.id ?? (p.activePaneId || existingPanes[0]?.id || 'pane-main')
      const sessionPanes = shownIn
        ? existingPanes
        : existingPanes.map((pane) =>
            pane.id === activePaneId ? { ...pane, sessionId } : pane,
          )
      // MRU update: the session we're leaving moves to slot 0; the
      // session we're entering drops out (it's the active one now).
      // Cap at 20 — the switcher only renders ~10, the extra buffer
      // covers churn from background spawns the operator never
      // actually visited.
      const filteredMRU = p.sessionMRU.filter(
        (id) => id !== sessionId && id !== p.activeSessionId,
      )
      const nextMRU = [p.activeSessionId, ...filteredMRU].slice(0, 20)
      return {
        ...p,
        ...archivedSlice,
        activeSessionId: sessionId,
        sessionArchive: newArchive,
        // The row says the same runtime as the slice, so the index saves it.
        sessions: p.sessions.map((row) =>
          row.id === sessionId && row.runtime !== runtime ? { ...row, runtime } : row,
        ),
        sessionMRU: nextMRU,
        sessionPanes,
        activePaneId,
        // The composer's draft and attachments stay as they are, as one:
        // clearing only the attachments lost a pasted screenshot while its
        // caption stayed.
      }
    })
    // Route through showToast so it gets the standard 2.6s auto-dismiss
    // timer instead of sticking around until the user clicks it.
    useHarness.getState().showToast('Switched to session', 'info')

    // Tell the bridge which model this session was using so it creates
    // (or reconfigures) the _BridgeSession with the right provider.
    // Without this the bridge defaults to claude-sonnet-5-5 for every
    // resumed session, even if the user had picked gpt-5.4 before.
    const restoredModel = useHarness.getState().model
    const restoredReasoning = useHarness.getState().reasoningLevel
    const restoredStrategy = useHarness.getState().coordinationStrategy
    const sessionSnapshot = useHarness
      .getState()
      .sessions.find((s) => s.id === sessionId)
    const modelForBridge = sessionSnapshot?.model || restoredModel
    const reasoningForBridge = normalizeReasoningFor(
      modelForBridge,
      sessionSnapshot?.reasoningLevel || restoredReasoning,
      useHarness.getState().availableModels,
    )
    const strategyForBridge = normalizeCoordinationStrategy(
      sessionSnapshot?.coordinationStrategy || restoredStrategy,
    )
    // From the slice just made active, repaired above; the row's copy
    // could be stale.
    const runtimeForBridge: import('@shared/events').SessionRuntime =
      archivedSlice?.runtime ?? sessionSnapshot?.runtime ?? 'native'
    const harnessSessionIdForBridge =
      archivedSlice?.harnessSessionId ?? sessionSnapshot?.harnessSessionId
    // Forward the persisted autopilot flag so the bridge can re-arm
    // its dispatcher loop after a restart. Without this, a kanban
    // session whose slice had autopilot=true comes back to a bridge
    // whose in-memory _BridgeSession defaults to false; cards in
    // `ready` sit idle until the operator clicks the toggle (which
    // also has its own silent-no-op pathology we just fixed). Only
    // sent for kanban-strategy sessions — the bridge ignores the
    // field on other strategies, but the renderer can avoid the
    // round-trip noise.
    const autoDispatchForBridge =
      strategyForBridge === 'kanban'
        ? (archivedSlice?.autoDispatchEnabled ?? false)
        : undefined

    const api = (window as any).harness
    if (api) {
      await api.sendCommand({
        type: 'switch_session',
        sessionId,
        model: modelForBridge,
        reasoningLevel: reasoningForBridge,
        coordinationStrategy: strategyForBridge,
        runtime: runtimeForBridge,
        harnessSessionId: harnessSessionIdForBridge,
        ...(autoDispatchForBridge !== undefined
          ? { autoDispatchEnabled: autoDispatchForBridge }
          : {}),
        // What it has spent, for a bridge that restores a transcript saved
        // before it kept its own total (seed_usage_totals).
        ...(archivedSlice?.usage?.totalCost
          ? { totalCost: archivedSlice.usage.totalCost }
          : {}),
        ...(sessionSnapshot?.parentSessionId
          ? { parentSessionId: sessionSnapshot.parentSessionId }
          : {}),
      })
      // The switch above is a silent no-op when the bridge already has
      // this session active (a renderer reload), so ask outright which
      // of its sub-agents are running; the reply settles stale records.
      requestSubagentSnapshot(sessionId)
    }
  },

  async openSessionPane(sessionId, mode = 'replace') {
    const state = useHarness.getState()
    const snapshot = state.sessions.find((session) => session.id === sessionId)
    if (!snapshot) {
      state.showToast('Session not found', 'warn')
      return
    }

    if (mode === 'replace') {
      await state.switchSession(sessionId)
      return
    }

    if (sessionId !== state.activeSessionId && !state.sessionArchive[sessionId]) {
      await state.loadPersistedSessionIntoArchive(sessionId)
    }

    let alreadyOpen = false
    set((prev) => {
      const existing = prev.sessionPanes.find((pane) => pane.sessionId === sessionId)
      if (existing) {
        alreadyOpen = true
        return { activePaneId: existing.id }
      }
      const id = nextId('pane')
      return {
        sessionPanes: [
          ...prev.sessionPanes,
          { id, sessionId, createdAt: Date.now() },
        ],
        activePaneId: id,
      }
    })
    useHarness.getState().showToast(alreadyOpen ? 'Already open in a pane' : 'Opened split pane', 'info')
  },

  async closeSessionPane(paneId) {
    const state = useHarness.getState()
    const panes = state.sessionPanes.length > 0
      ? state.sessionPanes
      : [{ id: 'pane-main', sessionId: state.activeSessionId, createdAt: Date.now() }]
    if (panes.length <= 1) {
      state.showToast('Keep at least one session pane open', 'warn')
      return
    }
    const closing = panes.find((pane) => pane.id === paneId)
    if (!closing) return
    // A switch to this pane's session still loading from disk would land
    // after the close and bring the closed session back.
    if (switchLoadingId === closing.sessionId) {
      switchSeq++
      switchLoadingId = null
    }
    const remaining = panes.filter((pane) => pane.id !== paneId)
    const nextActivePaneId =
      state.activePaneId === paneId
        ? remaining[remaining.length - 1]?.id
        : state.activePaneId
    set({
      sessionPanes: remaining,
      activePaneId: nextActivePaneId || remaining[0].id,
    })
    if (closing.sessionId === state.activeSessionId) {
      const replacement = remaining.find((pane) => pane.id === nextActivePaneId) ?? remaining[0]
      if (replacement) {
        await useHarness.getState().switchSession(replacement.sessionId)
      }
    }
  },

  setActiveSessionPane(paneId) {
    set((prev) => {
      if (!prev.sessionPanes.some((pane) => pane.id === paneId)) return {}
      return { activePaneId: paneId }
    })
  },

  async attachImage(file) {
    try {
      const sourceMime = (file as any).type || 'image/png'
      // Anthropic caps image base64 at 5 MiB. Aim for <= 3.5 MiB raw so
      // base64 (~33% inflation) stays well under the limit. Downscale +
      // re-encode as JPEG only when the original is over budget — small
      // images keep their native format/quality.
      const RAW_TARGET = 3_500_000
      let bytes: Uint8Array = new Uint8Array(await file.arrayBuffer())
      let mimeType = sourceMime
      if (bytes.length > RAW_TARGET && sourceMime.startsWith('image/')) {
        const downscaled = await downscaleImageForLLM(file, RAW_TARGET)
        if (downscaled) {
          bytes = downscaled.bytes
          mimeType = downscaled.mimeType
        }
      }
      let binary = ''
      for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i])
      const dataBase64 = btoa(binary)
      const previewUrl = `data:${mimeType};base64,${dataBase64}`
      set((prev) => ({
        pendingAttachments: [
          ...prev.pendingAttachments,
          {
            id: nextId('att'),
            type: 'image',
            mimeType,
            dataBase64,
            previewUrl,
          },
        ],
      }))
    } catch (err) {
      useHarness.getState().showToast('Failed to read image', 'warn')
    }
  },

  async attachVideo(file) {
    // Gemini inline-content cap. Bigger files would need the Files API
    // upload path (client.files.upload + poll until ACTIVE) which the
    // bridge doesn't expose yet; keep the limit at 20MB and surface a
    // clear toast for anything larger.
    const INLINE_VIDEO_LIMIT = 20 * 1024 * 1024
    const state = useHarness.getState()
    const activeSession = state.sessions.find((s) => s.id === state.activeSessionId)
    const modelId = activeSession?.model || state.model
    const modelMeta = state.availableModels.find((m) => m.id === modelId)
    const family = modelMeta?.family ?? (
      modelId.startsWith('gemini-') ? 'google' : ''
    )
    if (family !== 'google') {
      state.showToast(
        'Video attachments require a Gemini model. Switch the active session\'s model to attach video.',
        'warn',
      )
      return
    }
    if (file.size > INLINE_VIDEO_LIMIT) {
      const mb = (file.size / (1024 * 1024)).toFixed(1)
      state.showToast(
        `Video is ${mb}MB; Gemini's inline cap is 20MB. Clip it or upload via the analyze_video tool for now.`,
        'warn',
      )
      return
    }
    try {
      const mimeType = file.type || 'video/mp4'
      const bytes = new Uint8Array(await file.arrayBuffer())
      // Byte-by-byte string concat on a 20MB buffer pegs the main
      // thread for ~1-2s. Convert in 32KB chunks via fromCharCode.apply
      // — same shape btoa wants, ~10× faster, no UI freeze.
      const CHUNK = 0x8000
      const chunks: string[] = []
      for (let i = 0; i < bytes.length; i += CHUNK) {
        chunks.push(
          String.fromCharCode.apply(
            null,
            bytes.subarray(i, i + CHUNK) as unknown as number[],
          ),
        )
      }
      const dataBase64 = btoa(chunks.join(''))
      // Blob URL for the <video> preview in the composer tray — cheap
      // for playback. The sent message gets a `data:` URL instead so
      // it survives session reload (blob: URLs are document-scoped and
      // would 404 after restart).
      const previewUrl = URL.createObjectURL(file)
      set((prev) => ({
        pendingAttachments: [
          ...prev.pendingAttachments,
          {
            id: nextId('att'),
            type: 'video',
            mimeType,
            dataBase64,
            previewUrl,
            filename: file.name || '',
            sizeBytes: file.size,
          },
        ],
      }))
    } catch (_err) {
      useHarness.getState().showToast('Failed to read video', 'warn')
    }
  },

  removeAttachment(id) {
    set((prev) => {
      // Revoke any blob: URL we minted (currently only video previews).
      // Data: URLs don't need revoking.
      const dropped = prev.pendingAttachments.find((a) => a.id === id)
      if (dropped && dropped.previewUrl.startsWith('blob:')) {
        try { URL.revokeObjectURL(dropped.previewUrl) } catch { /* noop */ }
      }
      return {
        pendingAttachments: prev.pendingAttachments.filter((a) => a.id !== id),
      }
    })
  },

  async captureAppshot(source) {
    const api = (window as any).harness
    if (!api) {
      useHarness.getState().showToast('Appshots need the live app', 'warn')
      return
    }
    // No toast on start: the capture takes about a second, and the result
    // toast follows. A "capturing" toast first would flash and vanish.
    await api.sendCommand({
      type: 'appshot_capture',
      requestId: nextId('appshot'),
      source,
    })
  },

  focusComposer() {
    set((prev) => ({ composerFocusNonce: prev.composerFocusNonce + 1 }))
  },

  async editUserMessage(messageId, content) {
    const trimmed = content.trim()
    if (!trimmed) return
    const api = (window as any).harness
    const state = useHarness.getState()
    const sessionId = state.activeSessionId
    if (!api || !sessionId) return
    const ordinal = messageOrdinalById(state.messages, messageId)
    if (ordinal < 0) return
    const anchor = state.messages.find((m) => m.id === messageId)
    const requestId = nextId('rewind')
    // Local truncate: drop everything from the edited message onward and
    // re-insert a new user message with the new content. Streaming
    // response will append a fresh assistant turn. The edited message keeps
    // its images and videos; the bridge keeps them in the agent's copy.
    set((prev) => {
      const idx = prev.messages.findIndex((m) => m.id === messageId)
      if (idx < 0) return {}
      const before = prev.messages.slice(0, idx)
      const newId = nextId('msg')
      pendingRewinds.set(sessionId, {
        requestId, at: idx, removed: prev.messages.slice(idx), edited: { id: newId, text: trimmed },
        turn: turnOnScreen(prev),
      })
      const newMessage: Message = {
        id: newId,
        role: 'user',
        parts: [{ type: 'text', text: trimmed }],
        createdAt: Date.now(),
        ...(anchor?.attachments?.length ? { attachments: anchor.attachments } : {}),
      }
      return {
        messages: [...before, newMessage],
        currentStreamingMessageId: null,
        currentTurnId: null,
        thinking: '',
        isStreaming: false,
      }
    })
    await api.sendCommand({
      type: 'edit_user_message',
      sessionId,
      messageOrdinal: ordinal,
      messageCreatedAt: anchor?.createdAt,
      messageFingerprint: messageFingerprint(state.messages, messageId),
      requestId,
      content: trimmed,
      previousContent: anchor?.parts.filter((p) => p.type === 'text').map((p) => p.text ?? '').join(''),
    })
  },

  async rerunUserMessage(messageId) {
    const api = (window as any).harness
    const state = useHarness.getState()
    const sessionId = state.activeSessionId
    if (!api || !sessionId) return
    const ordinal = messageOrdinalById(state.messages, messageId)
    if (ordinal < 0) return
    const target = state.messages.find((m) => m.id === messageId)
    if (!target || target.role !== 'user') return
    const requestId = nextId('rewind')
    // Drop the user message + everything after locally; the bridge
    // will re-add the user message via a fresh turn so it reappears
    // in stream order.
    set((prev) => {
      const idx = prev.messages.findIndex((m) => m.id === messageId)
      if (idx < 0) return {}
      pendingRewinds.set(sessionId, {
        requestId, at: idx, removed: prev.messages.slice(idx), turn: turnOnScreen(prev),
      })
      return {
        messages: prev.messages.slice(0, idx),
        currentStreamingMessageId: null,
        currentTurnId: null,
        thinking: '',
        isStreaming: false,
      }
    })
    await api.sendCommand({
      type: 'rerun_user_message',
      sessionId,
      messageOrdinal: ordinal,
      messageCreatedAt: target.createdAt,
      messageFingerprint: messageFingerprint(state.messages, messageId),
      requestId,
    })
  },

  async deleteMessagesFrom(messageId) {
    const api = (window as any).harness
    const state = useHarness.getState()
    const sessionId = state.activeSessionId
    if (!api || !sessionId) return
    const ordinal = messageOrdinalById(state.messages, messageId)
    if (ordinal < 0) return
    const anchor = state.messages.find((m) => m.id === messageId)
    const requestId = nextId('rewind')
    set((prev) => {
      const idx = prev.messages.findIndex((m) => m.id === messageId)
      if (idx < 0) return {}
      pendingRewinds.set(sessionId, {
        requestId, at: idx, removed: prev.messages.slice(idx), turn: turnOnScreen(prev),
      })
      return {
        messages: prev.messages.slice(0, idx),
        currentStreamingMessageId: null,
        currentTurnId: null,
        thinking: '',
        isStreaming: false,
      }
    })
    await api.sendCommand({
      type: 'delete_messages_from',
      sessionId,
      messageOrdinal: ordinal,
      messageCreatedAt: anchor?.createdAt,
      messageFingerprint: messageFingerprint(state.messages, messageId),
      requestId,
    })
  },

  async toggleEntryPin(messageId, pinned) {
    const api = (window as any).harness
    const state = useHarness.getState()
    const sessionId = state.activeSessionId
    if (!api || !sessionId) return
    const ordinal = messageOrdinalById(state.messages, messageId)
    if (ordinal < 0) return
    const anchor = state.messages.find((m) => m.id === messageId)
    // Optimistic update — bridge confirms via entry_pin_changed event.
    set((prev) => ({
      messages: prev.messages.map((m) =>
        m.id === messageId ? { ...m, pinned } : m,
      ),
    }))
    await api.sendCommand({
      type: 'toggle_entry_pin',
      sessionId,
      messageOrdinal: ordinal,
      messageCreatedAt: anchor?.createdAt,
      messageFingerprint: messageFingerprint(state.messages, messageId),
      pinned,
    })
  },

  async branchSessionFrom(messageId, newName, opts) {
    const api = (window as any).harness
    const state = useHarness.getState()
    const sessionId = opts?.sessionId ?? state.activeSessionId
    if (!api || !sessionId) return
    const snapshot = state.sessions.find((s) => s.id === sessionId)
    const runtime =
      (sessionId === state.activeSessionId ? state.runtime : snapshot?.runtime) ?? 'native'
    if (runtime !== 'native') {
      // Harness runtimes keep their transcript inside the external CLI
      // (~/.claude/projects, ~/.codex/sessions); there is nothing on our
      // side to clone, so a fork would open empty.
      state.showToast(
        'Forking is only available for native sessions (not Claude Code / Codex harness sessions)',
        'warn',
      )
      return
    }
    // The reducer seeds the fork's UI slice from the source slice, so
    // make sure it is in memory for a non-active source.
    if (sessionId !== state.activeSessionId && !state.sessionArchive[sessionId]) {
      await state.loadPersistedSessionIntoArchive(sessionId)
    }
    const fresh = useHarness.getState()
    const slice = sliceForSession(fresh, sessionId)
    let ordinal = -1
    let messageCreatedAt: number | undefined
    let fingerprint: MessageFingerprint | undefined
    if (messageId) {
      if (!slice) return
      ordinal = messageOrdinalById(slice.messages, messageId)
      if (ordinal < 0) return
      messageCreatedAt = slice.messages.find((m) => m.id === messageId)?.createdAt
      fingerprint = messageFingerprint(slice.messages, messageId)
    }
    // Walk every descendant of the source in the in-memory snapshot
    // graph so the bridge can clone every subagent alongside the parent
    // (the bridge doesn't track parent-child links itself). For a
    // branch-before-message, only children that existed at that point
    // belong to the fork's timeline.
    const byId = new Map(fresh.sessions.map((s) => [s.id, s]))
    const childIds = collectDescendantSessionIds(fresh.sessions, sessionId).filter((id) => {
      if (messageCreatedAt == null) return true
      const child = byId.get(id)
      return !child || child.createdAt < messageCreatedAt
    })
    fresh.showToast('Forking session…', 'info')
    await api.sendCommand({
      type: 'branch_session',
      sessionId,
      messageOrdinal: ordinal,
      messageCreatedAt,
      messageFingerprint: fingerprint,
      newName,
      childSessionIds: childIds,
      cloneProject: true,
    })
  },

  async requestFileMatches(query) {
    const api = (window as any).harness
    if (!api) return
    await api.sendCommand({
      type: 'list_files',
      sessionId: useHarness.getState().activeSessionId,
      query,
      limit: 40,
    })
  },

  async hydrateFromDisk() {
    const api = (window as any).harness
    if (!api?.sessionList) return
    const res = await api.sessionList()
    if (!res?.ok || !Array.isArray(res.sessions) || res.sessions.length === 0) return
    set((prev) => {
      // Build a unified sessions list (persisted + current), de-duped by id.
      // Critically: restore parentSessionId / completed / childSessionIds
      // etc. so the "swarm" panel can reconstruct the subagent tree
      // after an app restart. Previously we dropped everything except
      // the basic display metadata, which made the post-restart swarm
      // panel permanently empty and un-clickable.
      const persistedSnapshots: SessionSnapshot[] = res.sessions.map((s: any) => ({
        id: s.id,
        title: s.title || 'Session',
        workspace: s.workspace || prev.sessions[0]?.workspace || '~/',
        model: s.model || 'claude-sonnet-5-5',
        reasoningLevel: normalizeReasoningFor(
          s.model || 'claude-sonnet-5-5',
          s.reasoningLevel,
          prev.availableModels,
        ),
        coordinationStrategy: normalizeCoordinationStrategy(s.coordinationStrategy),
        createdAt: s.createdAt,
        updatedAt: s.updatedAt,
        messageCount: s.messageCount ?? 0,
        totalInputTokens: s.totalInputTokens ?? 0,
        totalOutputTokens: s.totalOutputTokens ?? 0,
        cacheReadTokens: s.cacheReadTokens ?? 0,
        totalCost: typeof s.totalCost === 'number' ? s.totalCost : undefined,
        parentSessionId: s.parentSessionId,
        childSessionIds: s.childSessionIds,
        task: s.task,
        agentType: s.agentType,
        completed: s.completed,
        completedAt: s.completedAt,
        success: s.success,
        runtime: s.runtime,
        harnessSessionId: s.harnessSessionId,
      }))
      const persistedById = new Map(persistedSnapshots.map((s) => [s.id, s]))
      const existingIds = new Set(prev.sessions.map((s) => s.id))
      // For desktop-owned sessions the RENDERER is source-of-truth —
      // overwriting from disk would clobber in-flight state. For
      // gateway-mirrored sessions the DAEMON is source-of-truth, so
      // we refresh disk-authoritative fields in place. Without this,
      // the sidebar permanently shows the messageCount captured at
      // first observation and never reflects new Slack turns.
      const isGatewayMirrored = (s: SessionSnapshot | undefined) =>
        s?.agentType === 'gateway-slack'
      const mergedExisting: SessionSnapshot[] = prev.sessions.map((existing) => {
        const fresh = persistedById.get(existing.id)
        if (!fresh) return existing
        if (!isGatewayMirrored(fresh) && !isGatewayMirrored(existing)) {
          return existing
        }
        return {
          ...existing,
          title: fresh.title || existing.title,
          updatedAt: fresh.updatedAt || existing.updatedAt,
          messageCount: fresh.messageCount ?? existing.messageCount,
          totalInputTokens:
            fresh.totalInputTokens ?? existing.totalInputTokens,
          totalOutputTokens:
            fresh.totalOutputTokens ?? existing.totalOutputTokens,
          cacheReadTokens:
            fresh.cacheReadTokens ?? existing.cacheReadTokens,
          task: fresh.task ?? existing.task,
          agentType: fresh.agentType || existing.agentType,
          completed: fresh.completed ?? existing.completed,
          completedAt: fresh.completedAt ?? existing.completedAt,
        }
      })
      // A sub-agent saved before its parent's conversation was reset
      // (Slack's /reset, new_session) belongs to the conversation set
      // aside, not to the one now under the parent's id: main marks it,
      // and it is hidden here (the one on screen once it is left). Its
      // files stay.
      const setAside = new Set<string>(
        res.sessions.filter((s: any) => s.beforeParentReset).map((s: any) => s.id),
      )
      const merged: SessionSnapshot[] = mergedExisting.filter(
        (s) => !setAside.has(s.id) || s.id === prev.activeSessionId,
      )
      for (const s of persistedSnapshots) {
        if (!existingIds.has(s.id) && !setAside.has(s.id)) merged.push(s)
      }
      // Sort by updatedAt desc, but keep the active session at the top.
      const active = merged.find((s) => s.id === prev.activeSessionId)
      const rest = merged
        .filter((s) => s.id !== prev.activeSessionId)
        .sort((a, b) => b.updatedAt - a.updatedAt)
      return {
        ...prev,
        sessions: active ? [active, ...rest] : rest,
      }
    })

    // Sessions persisted before totalCost round-tripped hydrate with no
    // spend, which zeroes them out of the title bar's cost roll-up.
    // Backfill the ACTIVE session's descendants from their slice files
    // (bounded — a session tree is small); loading the archive also
    // repairs the snapshot row, so the next index write is permanent.
    {
      const state = useHarness.getState()
      const pending = state.sessions
        .filter(
          (row) =>
            row.parentSessionId === state.activeSessionId &&
            row.totalCost == null &&
            !state.sessionArchive[row.id],
        )
        .slice(0, 16)
      for (const row of pending) {
        void state.loadPersistedSessionIntoArchive(row.id)
      }
    }
  },

  async persistSession(sessionId) {
    const state = useHarness.getState()
    const api = (window as any).harness
    if (!api?.sessionSave) return
    const session = state.sessions.find((s) => s.id === sessionId)
    if (!session) return
    const slice = sliceForSession(state, sessionId)
    if (!slice || !hasPersistableSessionState(session, slice)) return
    // Its history on disk could not be read, so this slice holds only what
    // streamed since: saving it would replace that history.
    if (unreadableSessions.has(sessionId)) return
    const startedAt = performance.now()
    let res: { ok: boolean; error?: string; previews?: Record<string, string> } | undefined
    try {
      res = await api.sessionSave(persistedPayloadFromSession(session, slice))
    } catch (err) {
      res = { ok: false, error: String(err) }
    }
    const durationMs = performance.now() - startedAt
    if (!res?.ok) {
      const error = res?.error ?? 'session save failed'
      // Every caller goes on without the save, so say it here: three turns
      // of a chat once went unsaved with no sign of it (2026-12-28). Once
      // per run of failures, and it stays up until it is clicked.
      if (!unsavedSessions.has(sessionId)) {
        unsavedSessions.add(sessionId)
        const message = `“${session.title}” could not be saved: ${error.slice(0, 160)}`
        set({ toast: { id: nextId('toast'), message, tone: 'danger', at: Date.now() } })
      }
      throw new Error(error)
    }
    unsavedSessions.delete(sessionId)
    if (res.previews && Object.keys(res.previews).length > 0) {
      showStoredPreviews(sessionId, res.previews)
    }
    if (durationMs > 100) {
      console.debug(
        `[persistence] renderer save request for ${sessionId} took ${Math.round(durationMs)}ms`,
      )
    }
  },

  async persistSessionIndex() {
    const state = useHarness.getState()
    const api = (window as any).harness
    if (!api?.sessionIndexSave) return
    const rows = state.sessions
      .map((session) => {
        const slice = sliceForSession(state, session.id)
        if (!hasPersistableSessionState(session, slice)) return null
        return persistedMetaFromSession(session, slice)
      })
      .filter((row): row is PersistedSessionMetaPayload => row !== null)
    const startedAt = performance.now()
    // Every turn saved all ~3,600 rows (20 MB of sub-agent tasks, mostly)
    // through main; send only the rows that changed since the last save.
    const sent = indexRowsSent
    indexRowsSent = null // until this save lands
    let res: { ok: boolean; error?: string; missing?: string[] } | undefined
    if (sent && api.sessionIndexPatch) {
      const changed = rows.filter((row) => !sameIndexRow(sent.get(row.id), row))
      res = await api.sessionIndexPatch({ rows: changed, keep: rows.map((row) => row.id) })
      // Main no longer holds a row this save meant to keep: send them all.
      if (res?.ok && res.missing?.length) res = await api.sessionIndexSave(rows)
    } else {
      res = await api.sessionIndexSave(rows)
    }
    const durationMs = performance.now() - startedAt
    if (!res?.ok) {
      throw new Error(res?.error ?? 'session index save failed')
    }
    indexRowsSent = new Map(rows.map((row) => [row.id, row]))
    if (durationMs > 100) {
      console.debug(
        `[persistence] renderer index save request took ${Math.round(durationMs)}ms`,
      )
    }
  },

  async persistActiveSession() {
    await useHarness.getState().persistSession(useHarness.getState().activeSessionId)
  },

  async persistAllSessions() {
    const state = useHarness.getState()
    for (const session of state.sessions) {
      await useHarness.getState().persistSession(session.id)
    }
    await useHarness.getState().persistSessionIndex()
  },

  loadPersistedSessionIntoArchive(sessionId: string) {
    const running = sessionLoads.get(sessionId)
    if (running) return running
    const load = readSessionIntoArchive(sessionId)
    const done = () => sessionLoads.delete(sessionId)
    load.then(done, done)
    sessionLoads.set(sessionId, load)
    return load
  },

  toggleSettings(open) {
    set((prev) => ({ settingsOpen: open ?? !prev.settingsOpen }))
  },

  async hydrateSettings() {
    const api = (window as any).harness
    if (!api?.settingsGet) return
    const res = await api.settingsGet()
    if (res?.ok && res.settings) {
      set({ settings: res.settings as DesktopSettings })
    }
  },

  async setAppearanceTheme(theme) {
    const prev = useHarness.getState().settings
    if (prev.appearance?.theme === theme) return
    set({
      settings: { ...prev, appearance: { ...prev.appearance, theme } },
    })
    const api = (window as any).harness
    if (api?.settingsUpdate) {
      // The main process answers by flipping nativeTheme.themeSource;
      // the renderer repaints through its prefers-color-scheme listener
      // (lib/theme.ts), so nothing here touches the DOM.
      const res = await api.settingsUpdate({ appearance: { theme } })
      if (!res?.ok) {
        set({ settings: prev })
        useHarness.getState().showToast('Failed to save appearance', 'warn')
      } else if (res.settings) {
        set({ settings: res.settings as DesktopSettings })
      }
      return
    }
    // Plain browser (demo / design review): no main process, so the
    // preference is kept locally and applied directly.
    applyBrowserPreference(theme)
  },

  async setIslandEnabled(enabled) {
    const prev = useHarness.getState().settings
    if ((prev.island?.enabled ?? true) === enabled) return
    const island = { enabled, notchWidth: prev.island?.notchWidth ?? null }
    set({ settings: { ...prev, island } })
    const api = (window as any).harness
    if (!api?.settingsUpdate) return
    // Main opens or closes the island window as the setting lands.
    const res = await api.settingsUpdate({ island })
    if (!res?.ok) {
      set({ settings: prev })
      useHarness.getState().showToast('Failed to save the island setting', 'warn')
    } else if (res.settings) {
      set({ settings: res.settings as DesktopSettings })
    }
  },

  async setPermissionTier(tier) {
    // Optimistic update in the store so the UI reflects the change
    // instantly; the IPC handler writes to disk and pushes down to the
    // bridge. If the write fails we fall back to the old value.
    const prev = useHarness.getState().settings
    set({
      settings: {
        ...prev,
        permissions: { ...prev.permissions, autoApprove: tier },
      },
    })
    const api = (window as any).harness
    if (api?.settingsUpdate) {
      const res = await api.settingsUpdate({
        permissions: { autoApprove: tier },
      })
      if (!res?.ok) {
        set({ settings: prev })
        // The owner said no in the confirm dialog: nothing failed.
        if (!res?.cancelled) useHarness.getState().showToast('Failed to save settings', 'warn')
      } else if (res.settings) {
        set({ settings: res.settings as DesktopSettings })
      }
    }
  },

  async escalateSessionPolicy(tier, sessionId) {
    // Scoped to a specific session — does NOT touch global settings.
    // We accept an explicit sessionId so the permission prompt can
    // escalate the session that *triggered* the prompt, which may
    // differ from the desktop's active session (e.g. a Slack thread
    // emitting a permission_request while the user is looking at a
    // local session). Without this the escalation hit the wrong
    // session and the next tool call in the Slack thread still
    // prompted.
    const api = (window as any).harness
    if (!api) return
    const targetSession =
      sessionId || useHarness.getState().activeSessionId
    await api.sendCommand({
      type: 'set_permission_policy',
      sessionId: targetSession,
      autoApprove: tier,
    })
  },

  async switchToParent() {
    const state = useHarness.getState()
    const active = state.sessions.find((s) => s.id === state.activeSessionId)
    if (!active?.parentSessionId) return
    await state.switchSession(active.parentSessionId)
  },

  renameSession(sessionId, title) {
    set((prev) => ({
      sessions: prev.sessions.map((s) =>
        s.id === sessionId ? { ...s, title } : s,
      ),
    }))
    // Persist immediately so the new title survives app restart.
    setTimeout(() => {
      const state = useHarness.getState()
      state.persistSession(sessionId).catch(() => {})
      state.persistSessionIndex().catch(() => {})
    }, 100)
  },

  async deleteSession(sessionId) {
    let state = useHarness.getState()
    // Cascade through every subagent / nested-subagent session of the
    // target so the user doesn't end up with orphaned transcripts on
    // disk after a parent is removed.
    const descendants = collectDescendantSessionIds(state.sessions, sessionId)
    const idsToDelete = new Set<string>([sessionId, ...descendants])
    // Deleting the session on screen (or the parent of the sub-agent on
    // screen): move the view off it first, to the session the user would
    // go back to, or to a fresh one when nothing is left.
    if (idsToDelete.has(state.activeSessionId)) {
      const fallback = deleteFallbackSession(state, sessionId, idsToDelete)
      if (fallback) await state.switchSession(fallback)
      if (idsToDelete.has(useHarness.getState().activeSessionId)) {
        await useHarness.getState().newSession()
      }
      state = useHarness.getState()
      if (idsToDelete.has(state.activeSessionId)) {
        state.showToast("Couldn't move off this session, so it was not deleted", 'warn')
        return
      }
    }
    // A Slack session's thread runs in the gateway, which saves its files:
    // the app only stops showing it and its sub-agents, and every file
    // stays. Deleting it here removed the gateway's transcript.
    const inSlack = isInSlackThread(state.sessions, sessionId)
    // A scheduled job's session keeps its files while another process owns
    // the scheduler's tick: only the bridge knows, and says so.
    const inJob = isInScheduledJob(state.sessions, sessionId)

    // Remove from store: sessions list, archive, any panes pointing at
    // a removed id. Frame caches get released for each archived slice.
    set((prev) => {
      const nextArchive = { ...prev.sessionArchive }
      for (const id of idsToDelete) {
        releaseSliceFrames(nextArchive[id])
        delete nextArchive[id]
      }
      const nextPanes = prev.sessionPanes.filter(
        (pane) => !idsToDelete.has(pane.sessionId),
      )
      const activePaneStillThere = nextPanes.some((p) => p.id === prev.activePaneId)
      return {
        ...prev,
        sessions: prev.sessions.filter((s) => !idsToDelete.has(s.id)),
        sessionArchive: nextArchive,
        sessionPanes: nextPanes,
        activePaneId: activePaneStillThere
          ? prev.activePaneId
          : (nextPanes[0]?.id ?? prev.activePaneId),
      }
    })

    const api = (window as any).harness
    if (inSlack) {
      const res = await api?.sessionHide?.(sessionId).catch(() => null)
      await useHarness.getState().persistSessionIndex().catch(() => {})
      if (res?.ok) {
        state.showToast('Hidden from the app. The conversation stays in Slack.', 'info')
      } else {
        state.showToast("Couldn't hide this session; it shows again on the next refresh", 'warn')
      }
      return
    }

    // Remove from disk: renderer-side metadata file (`{id}.json`) +
    // bridge-side transcript file (`{id}.transcript.json`) +
    // bridge in-memory `_BridgeState.sessions` entries.
    const allIds = [sessionId, ...descendants]
    if (api?.sessionDelete) {
      await Promise.all(allIds.map((id) => api.sessionDelete(id).catch(() => {})))
    }
    let answered = false
    if (api?.sendCommand) {
      if (inJob) pendingJobDeletes.set(sessionId, descendants.length)
      const sent = await api
        .sendCommand({
          type: 'delete_session',
          sessionId,
          cascadeSessionIds: descendants,
        })
        .then((res: { ok?: boolean } | undefined) => res?.ok !== false)
        .catch(() => false)
      answered = inJob && sent
      if (!answered) pendingJobDeletes.delete(sessionId)
    }
    await useHarness.getState().persistSessionIndex().catch(() => {})

    // The bridge's answer shows the toast (`session_deleted`).
    if (answered) return
    state.showToast(deletedToast(descendants.length), 'info')
  },

  async downloadSession(sessionId) {
    // The main process writes the file: it reads the raw transcript and the
    // full tool outputs from disk, which the app does not hold, and streams
    // the result so a large session cannot hit a string limit. It builds from
    // the saved session, so save the live state first.
    const state = useHarness.getState()
    const api = (window as any).harness
    if (!api?.sessionDownload) {
      state.showToast('Download is not available in this build', 'warn')
      return
    }
    if (!state.sessions.some((s) => s.id === sessionId)) {
      state.showToast('Session not found', 'warn')
      return
    }
    try {
      await state.persistSession(sessionId)
    } catch {
      // Export what is already on disk.
    }
    const res = await api.sessionDownload(sessionId)
    if (res?.cancelled) return
    if (res?.ok) state.showToast('Session downloaded', 'ok')
    else state.showToast(`Download failed: ${res?.error ?? 'unknown'}`, 'warn')
  },

  async setComputerEnabled(enabled) {
    // Optimistic: flip the toggle in the store, persist via settings
    // IPC, and let main.ts forward the flag down to the bridge.
    const prevSettings = useHarness.getState().settings
    const nextComputer = {
      ...prevSettings.computer,
      enabled,
      // First time they turn it on, queue the wizard.
      wizardState:
        enabled && prevSettings.computer.wizardState === 'never'
          ? ('never' as const)
          : prevSettings.computer.wizardState,
    }
    set({
      settings: { ...prevSettings, computer: nextComputer },
      computerWizardOpen: enabled && prevSettings.computer.wizardState === 'never',
    })
    const api = (window as any).harness
    if (api?.settingsUpdate) {
      const res = await api.settingsUpdate({
        computer: { enabled, wizardState: nextComputer.wizardState },
      })
      if (!res?.ok) {
        // Roll back on failure.
        set({ settings: prevSettings, computerWizardOpen: false })
        useHarness.getState().showToast('Failed to toggle computer control', 'warn')
      }
    }
  },

  openComputerWizard(open) {
    set((prev) => ({ computerWizardOpen: open ?? !prev.computerWizardOpen }))
  },

  async getSkillRollup(skillName) {
    const api = (window as any).harness
    if (!api?.skillRollup) return null
    try {
      const res = await api.skillRollup(skillName)
      if (!res?.ok || !res.rollup) return null
      set((prev) => ({
        skillRollups: { ...prev.skillRollups, [skillName]: res.rollup },
      }))
      return res.rollup
    } catch {
      return null
    }
  },

  async refreshSkillCandidates() {
    const api = (window as any).harness
    if (!api?.skillListCandidates) return
    try {
      const res = await api.skillListCandidates()
      if (res?.ok) {
        set({ skillCandidatesCache: res.candidates ?? [] })
      }
    } catch {
      // best-effort; the live event stream is authoritative.
    }
  },

  async refreshRejectedSkills(limit) {
    const api = (window as any).harness
    if (!api?.skillListRejected) return
    try {
      const res = await api.skillListRejected(limit)
      if (res?.ok) {
        set({ skillRejectedCache: res.rejected ?? [] })
      }
    } catch {
      // best-effort
    }
  },

  async refreshPromotedSkills(limit) {
    const api = (window as any).harness
    if (!api?.skillListPromoted) return
    try {
      const res = await api.skillListPromoted(limit)
      if (res?.ok) {
        set({ skillPromotedCache: res.promoted ?? [] })
      }
    } catch {
      // best-effort; the optimistic push from skill_candidate_resolved
      // still covers the just-promoted entry until the next refresh.
    }
  },

  async readSkillFile(skillName) {
    const api = (window as any).harness
    if (!api?.skillReadFile) return null
    try {
      const res = await api.skillReadFile(skillName)
      if (!res?.ok) return null
      return res.body ?? null
    } catch {
      return null
    }
  },

  async saveSkillFile(skillName, body) {
    const api = (window as any).harness
    if (!api?.skillSave) return false
    try {
      const res = await api.skillSave(skillName, body)
      if (!res?.ok) {
        useHarness
          .getState()
          .showToast(`Save failed: ${res?.error ?? 'unknown'}`, 'warn')
        return false
      }
      useHarness.getState().showToast(`Saved ${skillName}/SKILL.md`, 'ok')
      return true
    } catch (err: any) {
      useHarness
        .getState()
        .showToast(`Save failed: ${err?.message ?? err}`, 'warn')
      return false
    }
  },

  async openSkillFile(skillName) {
    const api = (window as any).harness
    if (!api?.skillOpen) return
    try {
      const res = await api.skillOpen(skillName)
      if (!res?.ok) {
        useHarness
          .getState()
          .showToast(`Open failed: ${res?.error ?? 'unknown'}`, 'warn')
      }
    } catch (err: any) {
      useHarness
        .getState()
        .showToast(`Open failed: ${err?.message ?? err}`, 'warn')
    }
  },

  async emergencyStopComputer(reason) {
    const api = (window as any).harness
    if (!api) return
    // Optimistic: mark sessions cancelled immediately so the UI
    // reflects the stop even before the bridge acks.
    set((prev) => {
      const nextMap: Record<string, ComputerSessionState> = {}
      for (const [id, s] of Object.entries(prev.computerSessions)) {
        nextMap[id] =
          s.status === 'running' ? { ...s, status: 'cancelled' } : s
      }
      return {
        ...prev,
        computerSessions: nextMap,
        computerActive: false,
        toast: {
          id: nextId('toast'),
          message: 'Emergency stop fired',
          tone: 'warn',
          at: Date.now(),
        },
      }
    })
    await api.sendCommand({
      type: 'computer.emergency_stop',
      reason: reason || 'user',
    })
  },

  dismissSkillToast(candidateId) {
    // Add to the dismissed set so the toast hides this candidate.
    // The candidate stays in skillCandidateQueue so the
    // SkillCandidatesPanel (pending tab) still shows it — this is just
    // a "get the bottom-right popup out of my way" action.
    const state = useHarness.getState()
    if (state.dismissedSkillCandidates.has(candidateId)) return
    const next = new Set(state.dismissedSkillCandidates)
    next.add(candidateId)
    useHarness.setState({ dismissedSkillCandidates: next })
  },

  async resolveSkillCandidate(candidateId, action, edits, overwrite) {
    // H1 / M16: do NOT optimistically remove. The bridge does sync fs
    // I/O on a thread (see freyja_bridge.py + gateway/run.py) and
    // responds with `skill_candidate_resolved { ok }`. If we removed
    // the candidate before the round-trip, a failed promote
    // (name collision, invalid name, guard-dangerous-after-edit)
    // would silently lose the candidate and surface a fake
    // "Promoted" toast. Keep the card visible until the resolved
    // event lands; the reducer removes it on success and shows a
    // warn toast on failure.
    const state = useHarness.getState()
    const cand = state.skillCandidateQueue.find(
      (c) => c.candidateId === candidateId,
    )
    const api = (window as any).harness
    if (!api) return
    try {
      await api.sendCommand({
        type: 'skill_candidate_resolve',
        sessionId: cand?.sessionId,
        candidateId,
        action,
        edits,
        overwrite: overwrite ?? false,
      })
    } catch (err) {
      // Send itself failed (IPC dead). Toast a warn so the operator
      // doesn't think the button silently no-op'd. Candidate stays
      // queued; another click after IPC recovers will succeed.
      // No rethrow: the toast is the answer, and the four buttons that
      // call this dropped the promise, so a rethrow was an unhandled
      // rejection in the console every time.
      console.warn('skill_candidate_resolve send failed', err)
      set((prev) => ({
        toast: {
          id: nextId('toast'),
          message: `Failed to send ${action} for skill candidate`,
          tone: 'warn',
          at: Date.now(),
        },
      }))
    }
  },

  async answerPermission(requestId, approved) {
    const state = useHarness.getState()
    const req = state.permissionQueue.find((p) => p.requestId === requestId)
    set((prev) => ({
      permissionQueue: prev.permissionQueue.filter((p) => p.requestId !== requestId),
    }))
    const api = (window as any).harness
    if (api) {
      await api.sendCommand({
        type: 'permission_response',
        sessionId: req?.sessionId ?? state.activeSessionId,
        requestId,
        approved,
      })
    }
  },

  async listTools() {
    const api = (window as any).harness
    if (api) await api.sendCommand({ type: 'list_tools' })
  },

  sendMcpCommand(action, opts = {}) {
    const surface = opts.surface ?? 'conversation'
    const requestId = `${surface === 'panel' ? 'panel' : 'ui'}-${Date.now().toString(36)}-${Math.random()
      .toString(36)
      .slice(2, 7)}`
    const api = (window as any).harness
    if (!api?.sendCommand) {
      useHarness.getState().showToast('no bridge', 'warn')
      return requestId
    }
    const cmd: BridgeCommand = {
      type: 'mcp_command',
      action,
      requestId,
      ...(opts.server ? { server: opts.server } : {}),
      ...(opts.args && opts.args.length ? { args: opts.args } : {}),
      ...(opts.tool ? { tool: opts.tool } : {}),
      ...(opts.arguments ? { arguments: opts.arguments } : {}),
    }
    void api.sendCommand(cmd)
    return requestId
  },

  async answerMcpElicitation(requestId, action, content) {
    set((prev) => ({
      mcp: {
        ...prev.mcp,
        elicitations: prev.mcp.elicitations.filter((e) => e.requestId !== requestId),
      },
    }))
    const api = (window as any).harness
    if (!api?.sendCommand) return
    const cmd: BridgeCommand = {
      type: 'mcp_elicitation_response',
      requestId,
      action,
      ...(action === 'accept' && content ? { content } : {}),
    }
    await api.sendCommand(cmd)
  },

  dismissMcpLogin(server) {
    set((prev) => {
      if (!prev.mcp.pendingLogins[server]) return prev
      const { [server]: _drop, ...rest } = prev.mcp.pendingLogins
      return { mcp: { ...prev.mcp, pendingLogins: rest } }
    })
  },

  clearMcpResult(requestId) {
    set((prev) => {
      if (!prev.mcp.lastResults[requestId]) return prev
      const { [requestId]: _drop, ...rest } = prev.mcp.lastResults
      return { mcp: { ...prev.mcp, lastResults: rest } }
    })
  },

  async updateMemory(id, patch) {
    const api = (window as any).harness
    if (!api) return
    const sessionId = useHarness.getState().activeSessionId
    await api.sendCommand({
      type: 'memory_update',
      sessionId,
      id,
      ...patch,
    })
  },

  async deleteMemory(id, note) {
    const api = (window as any).harness
    if (!api) return
    const sessionId = useHarness.getState().activeSessionId
    await api.sendCommand({
      type: 'memory_delete',
      sessionId,
      id,
      note,
    })
    // The bridge runs commands in order, so this list comes after the
    // change and also picks up edits another process made.
    await get().listMemories()
  },

  async restoreMemory(id, note) {
    const api = (window as any).harness
    if (!api) return
    const sessionId = useHarness.getState().activeSessionId
    await api.sendCommand({
      type: 'memory_restore',
      sessionId,
      id,
      note,
    })
    await get().listMemories()
  },

  async listMemories() {
    const api = (window as any).harness
    if (!api?.sendCommand) return
    const sessionId = useHarness.getState().activeSessionId
    await Promise.resolve(
      api.sendCommand({ type: 'list_memories', ...(sessionId ? { sessionId } : {}) }),
    ).catch(() => {})
  },

  async mergeMemories(ids, text, opts) {
    const api = (window as any).harness
    if (!api) return
    const sessionId = useHarness.getState().activeSessionId
    await api.sendCommand({
      type: 'memory_merge',
      sessionId,
      ids,
      text,
      ...(opts ?? {}),
    })
  },

  toggleDebug(open) {
    set((prev) => ({ debugOpen: open ?? !prev.debugOpen }))
  },

  updateJudgeRules(rules) {
    const state = get()
    if (!state.activeSessionId) return
    const api = (window as any).harness
    if (!api) return
    api.sendCommand({
      type: 'goal_control',
      sessionId: goalSessionId(state),
      action: 'set_rules',
      rules,
    })
  },

  recalibrateJudge() {
    const state = get()
    if (!state.activeSessionId) return
    const api = (window as any).harness
    if (!api) return
    api.sendCommand({
      type: 'goal_control',
      sessionId: goalSessionId(state),
      action: 'recalibrate_judge',
    })
  },

  acceptCalibratorProposal() {
    const state = get()
    if (!state.activeSessionId) return
    const api = (window as any).harness
    if (!api) return
    api.sendCommand({
      type: 'goal_control',
      sessionId: goalSessionId(state),
      action: 'accept_calibration',
    })
  },

  dismissCalibratorProposal() {
    const state = get()
    if (!state.activeSessionId) return
    const api = (window as any).harness
    if (!api) return
    api.sendCommand({
      type: 'goal_control',
      sessionId: goalSessionId(state),
      action: 'dismiss_calibration',
    })
  },

  toggleSidebar(collapsed) {
    set((prev) => {
      const next = collapsed ?? !prev.sidebarCollapsed
      try {
        localStorage.setItem('ah.sidebarCollapsed', next ? '1' : '0')
      } catch {}
      return { sidebarCollapsed: next, focusMode: false, preFocusPanelState: null }
    })
  },

  toggleActivityPanel(collapsed) {
    set((prev) => {
      const next = collapsed ?? !prev.activityPanelCollapsed
      try {
        localStorage.setItem('ah.activityPanelCollapsed', next ? '1' : '0')
      } catch {}
      return { activityPanelCollapsed: next, focusMode: false, preFocusPanelState: null }
    })
  },

  setActivityPanelWidth(width) {
    // Clamp: the activity panel has to stay wide enough for the
    // context meter + tool-call rows to render without wrapping
    // everything into useless 1-char columns, and narrow enough that
    // the conversation area still has room on a 13" MBP.
    const clamped = Math.max(260, Math.min(900, Math.round(width)))
    set({ activityPanelWidth: clamped })
    try {
      localStorage.setItem('ah.activityPanelWidth', String(clamped))
    } catch {}
  },

  setSidebarWidth(width) {
    // Lower bound: workspace header (label + "+ new" + collapse) still
    // fits without clipping. Upper bound: leaves room for the
    // conversation column on common laptop widths.
    const clamped = Math.max(220, Math.min(640, Math.round(width)))
    set({ sidebarWidth: clamped })
    try {
      localStorage.setItem('ah.sidebarWidth', String(clamped))
    } catch {}
  },

  focusToolCall(id) {
    set((prev) => ({
      focusedToolCallId: id,
      focusedToolCallSerial: prev.focusedToolCallSerial + 1,
      focusedPanel: 'conversation',
    }))
  },

  toggleFocusMode(focus) {
    // Focus mode hides both side panels completely and remembers the
    // previous panel state so leaving focus mode restores the workspace.
    set((prev) => {
      const entering = focus ?? !prev.focusMode
      if (!entering) {
        const restored = prev.preFocusPanelState ?? {
          sidebarCollapsed: false,
          activityPanelCollapsed: false,
        }
        try {
          localStorage.setItem('ah.sidebarCollapsed', restored.sidebarCollapsed ? '1' : '0')
          localStorage.setItem(
            'ah.activityPanelCollapsed',
            restored.activityPanelCollapsed ? '1' : '0',
          )
        } catch {}
        return {
          focusMode: false,
          preFocusPanelState: null,
          sidebarCollapsed: restored.sidebarCollapsed,
          activityPanelCollapsed: restored.activityPanelCollapsed,
        }
      }
      try {
        localStorage.setItem('ah.sidebarCollapsed', '1')
        localStorage.setItem('ah.activityPanelCollapsed', '1')
      } catch {}
      return {
        focusMode: true,
        preFocusPanelState: {
          sidebarCollapsed: prev.sidebarCollapsed,
          activityPanelCollapsed: prev.activityPanelCollapsed,
        },
        sidebarCollapsed: true,
        activityPanelCollapsed: true,
      }
    })
  },

  showToast(message, tone = 'info') {
    const id = nextId('toast')
    set({ toast: { id, message, tone, at: Date.now() } })
    setTimeout(() => {
      if (useHarness.getState().toast?.id === id) {
        useHarness.setState({ toast: null })
      }
    }, 2600)
  },

  clearToast() {
    set({ toast: null })
  },

  runSlashCommand(name, args) {
    const state = useHarness.getState()
    const show = (m: string, t: 'info' | 'ok' | 'warn' | 'danger' = 'info') =>
      state.showToast(m, t)

    switch (name) {
      case '/help':
      case '/docs':
        state.toggleCommandPalette(true)
        return true
      case '/dashboard':
      case '/mission':
        state.toggleMissionDashboard(true, 'overview')
        return true
      case '/profiles':
      case '/agents':
        state.toggleMissionDashboard(true, 'profiles')
        return true
      case '/telemetry':
      case '/metrics':
        state.toggleMissionDashboard(true, 'telemetry')
        return true
      case '/clear':
      case '/new':
      case '/reset':
        state.newSession()
        return true
      case '/usage': {
        const u = state.usage
        const msg = `context ${u.totalInputTokens} · output ${u.totalOutputTokens} · cache ${u.totalCacheReadTokens} · $${u.totalCost.toFixed(4)}`
        show(msg)
        return true
      }
      case '/model': {
        const next = (args ?? '').trim()
        if (!next) {
          show(`current model: ${state.model}`, 'info')
        } else {
          state.setModel(next)
          show(`model → ${next}`, 'ok')
        }
        return true
      }
      case '/session':
      case '/sessions':
        state.setFocusedPanel('sidebar')
        show(`${state.sessions.length} session(s)`, 'info')
        return true
      case '/artifacts':
      case '/files':
        state.toggleArtifactsBrowser(true)
        return true
      case '/skills':
        state.setFocusedPanel('sidebar')
        show(`${Object.keys(state.skills).length} skill(s) loaded`, 'info')
        return true
      case '/learn-this': {
        const api = (window as any).harness
        if (!api?.sendCommand) {
          show('skill learning unavailable', 'warn')
          return true
        }
        const sid = state.activeSessionId
        if (!sid) {
          show('no active session', 'warn')
          return true
        }
        const guidance = (args ?? '').trim()
        api
          .sendCommand({
            type: 'skill_learn_this',
            sessionId: sid,
            guidance: guidance || undefined,
          })
          .then((r: { ok: boolean; error?: string }) => {
            if (r?.ok) {
              const tail = guidance
                ? ` (guidance: ${guidance.length > 60 ? guidance.slice(0, 60) + '…' : guidance})`
                : ''
              show(`drafter spawned — candidate will appear when ready${tail}`, 'ok')
            } else {
              show(`/learn-this failed: ${r?.error ?? 'unknown'}`, 'danger')
            }
          })
          .catch((err: unknown) => {
            show(`/learn-this errored: ${String(err)}`, 'danger')
          })
        return true
      }
      case '/subagents': {
        state.toggleMissionDashboard(true, 'overview')
        return true
      }
      case '/schedule':
      case '/schedules':
      case '/jobs':
      case '/cron': {
        // Lazy import keeps the harness store free of a hard dep on
        // scheduler-store (which has its own IPC binding lifecycle).
        import('./scheduler-store')
          .then(({ useSchedulerStore }) => useSchedulerStore.getState().openDashboard())
          .catch(() => show('scheduler unavailable', 'warn'))
        return true
      }
      case '/tools':
        state.listTools()
        show('loading tool catalog…', 'info')
        return true
      case '/compact':
      case '/compaction': {
        const api = (window as any).harness
        if (!api) {
          show('no bridge', 'warn')
          return true
        }
        api
          .sendCommand({
            type: 'compact',
            sessionId: state.activeSessionId,
            model: state.model,
            reasoningLevel: state.reasoningLevel,
          })
          .then((res: { ok: boolean; error?: string } | undefined) => {
            if (res && !res.ok) show(res.error || 'compaction request failed', 'warn')
          })
          .catch(() => show('compaction request failed', 'warn'))
        show('compaction requested', 'info')
        return true
      }
      case '/repair': {
        const api = (window as any).harness
        if (!api) {
          show('no bridge', 'warn')
          return true
        }
        if (!state.activeSessionId) {
          show('no session to repair', 'warn')
          return true
        }
        const mode = (args ?? '').trim().toLowerCase()
        if (mode && mode !== 'images') {
          show('usage: /repair [images]', 'info')
          return true
        }
        api
          .sendCommand({
            type: 'repair_session',
            sessionId: state.activeSessionId,
            model: state.model,
            reasoningLevel: state.reasoningLevel,
            dropImages: mode === 'images',
          })
          .then((res: { ok: boolean; error?: string } | undefined) => {
            if (res && !res.ok) show(res.error || 'repair request failed', 'warn')
          })
          .catch(() => show('repair request failed', 'warn'))
        show('repair requested', 'info')
        return true
      }
      case '/goal': {
        const api = (window as any).harness
        if (!api) {
          show('no bridge', 'warn')
          return true
        }
        const raw = (args ?? '').trim()
        const [verb, ...rest] = raw.split(/\s+/)
        const lower = (verb || '').toLowerCase()
        const action =
          lower === 'pause' ||
          lower === 'resume' ||
          lower === 'clear' ||
          lower === 'stop' ||
          lower === 'done' ||
          lower === 'status'
            ? lower
            : raw
              ? 'set'
              : 'status'
        const goal = action === 'set' ? raw : rest.join(' ')
        api.sendCommand({
          type: 'goal_control',
          sessionId: state.activeSessionId,
          action,
          goal,
          reason: goal || undefined,
          model: state.model,
          reasoningLevel: state.reasoningLevel,
          coordinationStrategy: state.coordinationStrategy,
        })
        // The bridge refuses a goal for a Slack session, and says so.
        if (isInSlackThread(state.sessions, state.activeSessionId)) return true
        if (action === 'set') show('goal loop armed', 'ok')
        else show(`goal ${action}`, 'info')
        return true
      }
      case '/autopilot': {
        // /autopilot on|off — toggle kanban auto-dispatch for the
        // active session. Bridge ignores the request when the session
        // isn't in kanban mode, so it's safe to call from anywhere.
        const api = (window as any).harness
        if (!api) {
          show('no bridge', 'warn')
          return true
        }
        const raw = (args ?? '').trim().toLowerCase()
        const enabled = raw === '' ? true : raw === 'on' || raw === 'enable' || raw === 'true'
        api.sendCommand({
          type: 'kanban_autopilot',
          sessionId: state.activeSessionId,
          enabled,
        })
        // A Slack session's gateway may keep autopilot off; the toast
        // waits for its answer (answerAutopilot).
        if (isInSlackThread(state.sessions, state.activeSessionId)) {
          autopilotAsked.add(state.activeSessionId)
          return true
        }
        show(`autopilot ${enabled ? 'on' : 'off'}`, 'info')
        return true
      }
      case '/memory':
        state.setFocusedPanel('sidebar')
        show(`${Object.values(state.memories).filter((m) => !m.archived).length} memory item(s) loaded`, 'info')
        return true
      case '/export': {
        // Persist whatever's in the current store to disk first so the
        // exported file reflects the live session (the bridge also
        // autosaves periodically but we want a fresh snapshot). Then
        // ask the main process to show a save dialog and write the
        // JSON + a companion .trace.txt that's easy to grep/read.
        const api = (window as any).harness
        if (!api?.sessionExport) {
          show('export unavailable in this build', 'warn')
          return true
        }
        ;(async () => {
          try {
            await state.persistActiveSession()
          } catch {}
          const sid = useHarness.getState().activeSessionId
          const res = await api.sessionExport(sid)
          if (res?.cancelled) return
          if (res?.ok && res.jsonPath) {
            show(`exported → ${res.jsonPath}`, 'info')
          } else {
            show(`export failed: ${res?.error ?? 'unknown'}`, 'warn')
          }
        })()
        return true
      }
      case '/debug':
        state.toggleDebug()
        return true
      case '/settings':
      case '/permissions':
        state.toggleSettings(true)
        return true
      case '/burst': {
        const api = (window as any).harness
        if (api) {
          state.requestDemoBurst()
        } else {
          ;(window as any).__harnessDemo?.burst()
        }
        return true
      }
      case '/diagnose': {
        const api = (window as any).harness
        if (!api) {
          show('no bridge', 'warn')
          return true
        }
        api.sendCommand({ type: 'diagnose' })
        show(
          'diagnose requested -- check ~/.freyja/bridge-diagnose.txt',
          'info',
        )
        return true
      }
      case '/mcp': {
        // Grammar: /mcp <status|enable|disable|reload|login|logout|reauth|
        //   add|remove|test|tools|catalog> [server] [args…]
        // See parseMcpSlash for the per-subcommand positional rules.
        const api = (window as any).harness
        if (!api?.sendCommand) {
          show('no bridge', 'warn')
          return true
        }
        const parsed = parseMcpSlash(args)
        if (!parsed.ok) {
          show(parsed.usage, 'info')
          return true
        }
        state.sendMcpCommand(parsed.action, {
          server: parsed.server,
          args: parsed.args,
          tool: parsed.tool,
          arguments: parsed.arguments,
          surface: 'conversation',
        })
        return true
      }
      case '/plugin':
      case '/plugins': {
        const api = (window as any).harness
        if (!api?.sendCommand) {
          show('no bridge', 'warn')
          return true
        }
        const parts = (args ?? '').trim().split(/\s+/).filter(Boolean)
        const action = (parts[0] || 'list') as 'list' | 'install' | 'remove'
        if (!['list', 'install', 'remove'].includes(action)) {
          show('usage: /plugin [list|install <src>|remove <name>]', 'info')
          return true
        }
        if (action !== 'list' && !parts[1]) {
          show(`usage: /plugin ${action} <${action === 'install' ? 'path-or-git-url' : 'name'}>`, 'info')
          return true
        }
        api.sendCommand({
          type: 'plugin_command',
          action,
          source: action === 'install' ? parts[1] : undefined,
          name: action === 'remove' ? parts[1] : undefined,
          requestId: `ui-${Date.now()}`,
        })
        return true
      }
      case '/restart-bridge':
      case '/restart': {
        // Kill + respawn the Python bridge subprocess. Use this
        // after editing anything under bridge/ or engine/ --
        // Python doesn't hot-reload, so the running process
        // otherwise keeps the old code in memory. The UI and
        // on-disk session state are preserved; only the in-memory
        // bridge state resets.
        const api = (window as any).harness
        if (!api?.restartBridge) {
          show('restart not available in this build', 'warn')
          return true
        }
        show('restarting bridge…', 'info')
        ;(async () => {
          const res = await api.restartBridge()
          if (res?.ok) {
            show('bridge restarted', 'ok')
          } else {
            show(`restart failed: ${res?.error ?? 'unknown'}`, 'warn')
          }
        })()
        return true
      }
      case '/computer':
      case '/screen': {
        const goal = (args ?? '').trim()
        if (!goal) {
          show('usage: /computer <goal>', 'info')
          return true
        }
        if (!state.settings.computer.enabled) {
          show('computer control is disabled — enable it in Settings', 'warn')
          state.toggleSettings(true)
          return true
        }
        // Synthesize a user message asking the parent agent to run
        // computer_use with the provided goal. This is intentionally
        // a normal chat turn (not a direct tool injection) so the
        // parent transcript tells the full story of what happened.
        state.sendMessage(
          `Use the \`computer_use\` tool with goal: "${goal}". Watch mode is on.`,
        )
        show('computer sub-agent queued', 'ok')
        return true
      }
      default:
        return false
    }
  },
})))
