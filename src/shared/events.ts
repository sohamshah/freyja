// Shared event types between main, preload, renderer, and the Python bridge.
// Keep this file dependency-free.

export type BridgeMode = 'live' | 'demo' | 'error'

export type CoordinationStrategy = 'bus' | 'kanban' | 'goal'

export type SkillConfidence = 'unvalidated' | 'experimental' | 'verified' | 'deprecated'

export type SubagentState = 'pending' | 'running' | 'done' | 'failed' | 'cancelled'

export interface Skill {
  id: string
  name: string
  skillType: 'build' | 'guard' | 'reference' | 'workflow' | 'tool'
  description: string
  triggers: string[]
  tags: string[]
  confidence: SkillConfidence
  retrievalCount: number
  successSignals: number
  failureSignals: number
  loadCount?: number
  scope?: 'project' | 'user' | 'compat' | 'plugin'
  status?: 'available' | 'suggested' | 'loaded' | 'pruned'
  path?: string
  /** Lifetime value score from the skill-learning loop. The Sidebar
   *  SkillRow paints a green/neutral/warn badge from this. Populated
   *  on-demand via the `skill:rollup` IPC after a skill_loaded event
   *  fires; otherwise undefined. */
  vScore?: number
  vHeadline?: string
  vCounts?: Record<string, number>
}

export interface MemoryRevision {
  ts: number
  session_id?: string
  actor?: string
  action: string
  note?: string
  prev_text?: string
  prev_kind?: string
  prev_scope?: string
}

export interface MemoryRecord {
  id: string
  scope: 'user' | 'project' | 'session' | 'subagent'
  kind: string
  text: string
  summary: string
  tags: string[]
  source?: string
  path?: string
  confidence?: string
  createdAt?: number
  updatedAt?: number
  /** Session id of whoever first recorded the memory. */
  createdBySession?: string
  /** Actor label of the original recorder (e.g. "parent", "user",
   *  "record_user_preference"). */
  createdByActor?: string
  /** Per-revision audit trail. Append-only — every edit, archive,
   *  restore, or merge_into/merge_from event is captured here. */
  revisions?: MemoryRevision[]
  /** Memory ids this entry replaces (for merged canonicals). */
  supersedes?: string[]
  /** If this memory has itself been replaced, the new id. */
  supersededBy?: string
  /** Soft-delete flag. Archived items are hidden from agent context
   *  and from the default sidebar listing. */
  archived?: boolean
}

export interface SubagentRecord {
  id: string
  label: string
  mode: 'foreground' | 'background'
  state: SubagentState
  task: string
  agentType?: string
  startedAt: number
  elapsedMs: number
  /** Input the prompt cache did not cover. */
  tokensIn: number
  tokensOut: number
  /** Input read from, and written to, the prompt cache. Together with
   *  `tokensIn` this is everything the sub-agent read. */
  tokensCacheRead?: number
  tokensCacheWrite?: number
  toolsCalled: number
  parentId?: string
  result?: string
  artifactPath?: string
  createdFiles?: string[]
  coordinationStrategy?: CoordinationStrategy
  kanbanTaskId?: string
  taskId?: string
}

export interface BusMessageRecord {
  index: number
  topic: 'findings' | 'errors' | 'progress' | 'read'
  senderId: string
  senderLabel: string
  content: string
  timestamp: number
  /** Populated only on read events (topic === 'read') — the exact indices
   *  returned by that read_findings call. Lets the bus flow view's
   *  timeline draw an arc from the read row to each source finding chip
   *  instead of inferring from since_index. */
  messageIndices?: number[]
}

export interface ArtifactRecord {
  id: string
  path: string
  filename: string
  /** 'parent' or a subagent id */
  creator: string
  creatorLabel: string
  createdAt: number
  fileType: string
  /** 'write' | 'edit' | 'create' | 'update' | 'delete' | 'subagent_artifact' */
  operation: string
  changeSetId?: string
  toolCallId?: string
  additions?: number
  deletions?: number
  binary?: boolean
  diffTruncated?: boolean
}

export type FileChangeOperation = 'create' | 'update' | 'delete' | 'rename'

export interface FileChangeRecord {
  path: string
  filename: string
  fileType: string
  operation: FileChangeOperation
  oldPath?: string
  additions: number
  deletions: number
  beforeHash?: string | null
  afterHash?: string | null
  beforeSize?: number
  afterSize?: number
  beforeLineCount?: number | null
  afterLineCount?: number | null
  binary?: boolean
  tooLarge?: boolean
  diff?: string | null
  diffTruncated?: boolean
}

export interface FileChangeSet {
  id: string
  toolCallId: string
  toolName: string
  source: 'tool' | 'bash'
  cwd?: string
  createdAt: number
  summary: string
  files: FileChangeRecord[]
  totals: {
    files: number
    additions: number
    deletions: number
  }
  truncated?: boolean
}

export interface ToolCallRecord {
  id: string
  name: string
  /** The tool that actually ran when `name` is a wrapper such as
   *  `call_tool`. Once set, `arguments` are that tool's own arguments,
   *  not the wrapper's. */
  invokes?: string
  /** What the model sent to the wrapper (`{tool_name, arguments}` for
   *  `call_tool`), kept when `arguments` is replaced by the inner tool's.
   *  Exports pair it with `name`, so a call reads as the model made it. */
  wrapperArguments?: Record<string, unknown>
  arguments?: Record<string, unknown>
  partialJson?: string
  status: 'running' | 'success' | 'error'
  result?: string
  isError?: boolean
  durationMs?: number
  startedAt: number
  /** Group ID — tool calls from the same model response share this.
   *  Used to detect parallel execution and render as lanes. */
  groupId?: string
  /** Screenshot frame captured during this tool's execution. Populated
   *  when a `screenshot_frame` event arrives while this tool is the
   *  currently-running one on its session. Lets the conversation
   *  render a thumbnail inline at the point of the call.
   *
   *  The bytes live in the media store under `sha256`. `pngBase64` is only
   *  for an image main could not store: `frameId` then names its bytes in
   *  the renderer's cache. */
  frame?: {
    frameId?: string
    sha256?: string
    pngBase64?: string
    mimeType: string
    width: number
    height: number
    takenAt: number
    reason?: string
    byteSize?: number
  }
  /** Images returned by non-screenshot tools, such as image generation.
   *  Stored the same way as screenshot frames, but rendered as creative
   *  output instead of captured screen state. */
  resultImages?: Array<{
    frameId?: string
    sha256?: string
    pngBase64?: string
    mimeType: string
    width: number
    height: number
    takenAt: number
    reason?: string
    byteSize?: number
    label?: string
  }>
  fileChangeSet?: FileChangeSet
}

export interface MessagePart {
  type: 'text' | 'thinking' | 'tool_call' | 'tool_result' | 'subagent' | 'system'
  text?: string
  toolCallId?: string
  subagentId?: string
  systemSubtype?: string
  /** Stable id of the originating system event when `type === 'system'`.
   *  Lets the inline renderer look up the full event payload (e.g. the
   *  judge's verdict details) without duplicating data into the part. */
  eventId?: string
  /** Full text output of a compaction's summary call, embedded directly on
   *  the part (not just referenced by `eventId`) so the expandable inline
   *  compaction box survives both the rolling 100-entry `systemEvents`
   *  buffer AND a quit/rebuild/reopen — the message stream is what gets
   *  persisted and reconstructed, so the durable copy lives here. */
  systemSummaryText?: string
  /** For `systemSubtype === 'mcp_result' | 'mcp_error'`: the /mcp
   *  subcommand (status, tools, catalog, …) that produced this block. */
  mcpAction?: string
  /** For `type === 'thinking'`: when the first and the latest delta of this
   *  block arrived (epoch ms). The renderer shows "thought for 12s" from
   *  them. Absent on transcripts rebuilt from disk. */
  startedAt?: number
  endedAt?: number
}

/** A capture of one window: its image plus the text the app exposes through
 *  accessibility, including text scrolled out of view. The bridge builds it
 *  (`bridge/appshot.py`); the renderer holds it in the composer until the
 *  operator sends. */
export interface AppshotMeta {
  app: string
  bundleId: string
  windowTitle: string
  windowId: number
  pid: number
  /** ISO-8601 UTC. */
  capturedAt: string
  /** Reader-mode text, raw. The bridge escapes it when it builds the
   *  `<appshot>` block for the model. */
  text: string
  textStatus: 'ok' | 'partial' | 'unavailable'
  /** Why the text is partial or missing. */
  textReason?: string
  truncated: boolean
  chars: number
  imageStatus: 'ok' | 'unavailable'
  imageReason?: string
  ms: { image?: number; text?: number; total: number }
}

/** What a sent message keeps of an appshot. The text itself stays in the
 *  transcript, so the persisted message carries a summary only. */
export type AppshotSummary = Pick<
  AppshotMeta,
  | 'app'
  | 'bundleId'
  | 'windowTitle'
  | 'capturedAt'
  | 'textStatus'
  | 'chars'
  | 'truncated'
  | 'imageStatus'
>

export interface MessageAttachmentRef {
  id: string
  /** `video` is currently Gemini-only; the bridge drops it with a
   *  transcript annotation if the active session isn't on a google
   *  family model. `appshot` is a text-only appshot (the image part of
   *  the capture failed); `previewUrl` is empty then. */
  type: 'image' | 'video' | 'appshot'
  /** A URL that <img> or <video> can show: a data: URL when just sent, the
   *  media store's address (src/shared/media.ts) once the session is saved.
   *  Empty when there is nothing to show. */
  previewUrl: string
  name?: string
  mimeType?: string
  sizeBytes?: number
  /** Set when the attachment is an appshot (image or text-only). */
  appshot?: AppshotSummary
}

export type InboxKind = 'spawn' | 'talk' | 'followup' | 'memo'

/** Structured payload on a sub-agent memo (inbox kind `'memo'`). */
export interface MemoMeta {
  subagentId: string
  label: string
  agentType: string
  state: 'done' | 'failed' | 'cancelled' | string
  elapsedMs: number
  toolsCalled?: number
  artifactPath?: string | null
  stillRunning?: number
}

/** What a stop stops. Background sub-agents outlive the turn that
 *  spawned them, so stopping the turn leaves them running. */
export type CancelScope = 'turn' | 'subagents' | 'all'

/** An operator message sent while the agent was working, waiting to be
 *  slid into the running turn. Lives outside the transcript until the
 *  bridge reports where it landed. */
export interface PendingFollowup {
  clientId: string
  content: string
  attachments?: MessageAttachmentRef[]
  /** The composer's own attachment payloads, so taking the message back
   *  restores them to the composer tray intact. */
  composerAttachments?: Array<{
    id: string
    type: 'image' | 'video' | 'appshot'
    mimeType: string
    dataBase64: string
    previewUrl: string
    filename?: string
    sizeBytes?: number
    appshot?: AppshotMeta
  }>
  /** Ctrl+Enter / "now" — the bridge is cutting the current step short. */
  force: boolean
  /** Tab / ⌥↵ — waits for the turn to end, then runs as its own turn. */
  afterTurn?: boolean
  /** A take-back is in flight; the bridge decides whether it made it
   *  before the agent read the message. */
  withdrawing?: boolean
  createdAt: number
}

/** One item the bridge slid into a running turn (see `inbox_injected`). */
export interface InjectedItem {
  messageId: string
  kind: 'talk' | 'followup' | 'memo'
  clientId?: string | null
  force?: boolean
  fromLabel?: string
  /** Text for follow-ups (shown as a user message); null otherwise. */
  content?: string | null
  attachmentCount?: number
}

export interface Message {
  id: string
  role: 'user' | 'assistant' | 'system'
  parts: MessagePart[]
  createdAt: number
  /** Set on user messages the operator sent while the agent was working
   *  and that were slid into the running turn (rather than starting one).
   *  `force`: they cut in (Ctrl+Enter). `midTurn`: it landed between two
   *  steps of a turn, not at the start of one. */
  followup?: { force: boolean; midTurn: boolean }
  /** Wall-clock ms at which the turn that produced this message finished.
   *  Set on `turn_complete`, so `completedAt - createdAt` is the turn's
   *  full duration (model + tools + sub-agents). Absent on user messages,
   *  on turns that never completed (app quit mid-stream), and on messages
   *  reconstructed from a bridge transcript, which carries no turn spans. */
  completedAt?: number
  /** Set when input slid into the turn between two steps (a follow-up, a
   *  memo): the reply was closed here and the turn went on in a later
   *  message, which carries the turn's real end. */
  continues?: boolean
  inputTokens?: number
  outputTokens?: number
  cacheReadTokens?: number
  cacheWriteTokens?: number
  attachments?: MessageAttachmentRef[]
  /** True when the user pinned this message so the compactor never folds
   *  it into a summary (F1). Toggled via the message context menu and
   *  broadcast back via the entry_pin_changed event. */
  pinned?: boolean
  /** Where the model call now streaming began in this message: the part
   *  count and the length of the last part's text at `stream_start`. A
   *  `stream_reset` (the engine retries a call that failed mid-stream)
   *  cuts the message back to it. Cleared when the turn completes. */
  attemptMark?: { parts: number; lastLen: number }
}

/** Sent with a command anchored on a message (edit, rerun, delete, pin,
 *  fork). When an old compaction summary does not say how far it reached,
 *  the bridge acts on the first entry it kept only if that entry is this
 *  message's own: a user message whose text holds `textHead` and
 *  `textTail`, or a reply whose first step makes `toolCallId` (or holds
 *  its text), landed before `nextUserCreatedAt`. */
export interface MessageFingerprint {
  role: 'user' | 'assistant'
  /** First tool call the reply shows. */
  toolCallId?: string
  /** First and last 100 characters of the text, whitespace collapsed. */
  textHead?: string
  textTail?: string
  /** `createdAt` of the next user message, if there is one. */
  nextUserCreatedAt?: number
}

/** Which execution runtime drives the session.
 *
 *   - 'native'            : Freyja's own loop calls the model provider directly.
 *   - 'claude_code'       : real `claude` CLI is the agent loop, driven via
 *                           its stream-json protocol; Freyja is the frame.
 *   - 'codex_app_server'  : real `codex` CLI is the agent loop, driven via
 *                           its app-server JSON-RPC protocol.
 *
 * Default is 'native' — only sessions created from the Harnesses picker
 * carry a non-native runtime. */
export type SessionRuntime = 'native' | 'claude_code' | 'codex_app_server'

/** UI/serializable spec for a harness runtime advertised by the bridge in
 *  the ready event's capabilities so the renderer can render the
 *  Harnesses section of the model picker without baking the list in.
 *  Mirrors the bridge's RuntimeSpec (bridge/runtimes/registry.py). */
export interface HarnessChoice {
  id: SessionRuntime
  label: string
  command: string
  description: string
  /** True when the binary is installed and authenticated (bridge probed). */
  available: boolean
  /** Human-readable reason when available=false ("claude CLI not in PATH",
   *  "not signed in — run claude login"). */
  unavailableReason?: string
}

export interface SessionSnapshot {
  id: string
  title: string
  workspace: string
  model: string
  reasoningLevel?: string
  coordinationStrategy?: CoordinationStrategy
  /** When non-'native', this session is driven by an external CLI harness
   *  rather than Freyja's own loop. */
  runtime?: SessionRuntime
  /** Opaque session id assigned by the harness on session/new, persisted
   *  so resume attempts (session/load) can target the right harness
   *  session. Cleared on harness session reset. */
  harnessSessionId?: string
  createdAt: number
  updatedAt: number
  messageCount: number
  totalInputTokens: number
  totalOutputTokens: number
  cacheReadTokens: number
  /** Cumulative USD spend for this session in isolation (not including
   *  any subagents). The renderer aggregates parent + descendants for
   *  display via `aggregateSessionCost`. */
  totalCost?: number
  /** Present on sessions spawned as sub-agents. */
  parentSessionId?: string
  /** Ids of sessions spawned from this one. */
  childSessionIds?: string[]
  /** Task prompt given to a sub-agent when spawned. */
  task?: string
  /** Agent type specialization (explore, code, verify, etc.) */
  agentType?: string
  /** Kanban card assigned to this sub-agent session in board mode. */
  kanbanTaskId?: string
  /** Task ledger item assigned to this sub-agent session in task mode. */
  taskId?: string
  /** Whether a sub-agent session has completed. */
  completed?: boolean
  completedAt?: number
  success?: boolean
  /** How this session came to exist:
   *   - 'operator'  : root session the operator opened
   *   - 'agent'     : sub-agent spawned by another agent
   *   - 'rewoken-agent'    : archived sub-agent re-woken via an agent talk()
   *   - 'rewoken-operator' : archived sub-agent re-woken via an operator talk()
   *  Set from the session_spawned event payload. */
  wokenBy?: 'operator' | 'agent' | 'rewoken-agent' | 'rewoken-operator'
}

export interface CommandAttachment {
  /** Both flow as base64. `video` is Gemini-only — the bridge silently
   *  drops it (with a transcript note) when the active session model
   *  isn't on the google family, so the renderer is expected to gate
   *  before sending. `appshot` is a text-only appshot: its image part
   *  failed, so `dataBase64` is empty and the text rides in `appshot`. */
  type: 'image' | 'video' | 'appshot'
  mimeType: string
  dataBase64: string
  /** Optional display metadata. Filename is used by the bridge for
   *  VideoBlock.filename so reruns can show the original name; size
   *  is for the renderer's pill UI only. */
  filename?: string
  sizeBytes?: number
  /** An appshot travels as an image attachment (or, when the image
   *  failed, as type 'appshot') with its text and metadata here. The
   *  bridge turns it into the image block plus an `<appshot>` text block. */
  appshot?: AppshotMeta
}

// ── Voice (Galdr) shared types ─────────────────────────────────────
// Shape shared by the bridge's python dataclass and the renderer —
// pinned in docs/GALDR-BUILD.md §2. One row per verb execution
// (including refusals and undos); persisted bridge-side to
// ~/.freyja/voice/receipts.jsonl.

export type Receipt = {
  id: string
  ts: number // epoch ms
  /** Best-known utterance text ("" if typed). */
  heard: string
  lane: 'floor' | 'brain' | 'mission' | 'undo'
  /** e.g. "spotify.play" */
  verb: string
  args: Record<string, unknown>
  ok: boolean
  /** One-line human outcome, e.g. "▶ Vienna — Billy Joel". */
  summary: string
  undoable: boolean
  undone?: boolean
  voiceSessionId?: string
}

export type VoiceConfig = {
  enabled: boolean
  model: string
  voice: string
  vadMode: 'semantic_vad' | 'server_vad'
  idleTimeoutSec: number
  /** Proactive spoken announcements: let Freyja speak up unprompted when a
   *  background mission finishes. OFF by default; gated by quietHours and
   *  never fires while a live voice session is open. */
  proactiveVoice: boolean
  /** No announcements while the local hour is in [start, end) — wrap-around
   *  aware (22..8 spans midnight). 24h local hours. */
  quietHours: { start: number; end: number }
  /** GPT-Live seats: the Responses model reasoning + tool calls go to. */
  liveBackend?: string
  available: { models: string[]; voices: string[]; backends?: string[] }
  /** Capability flags for the UI. */
  hasApiKey: boolean
  spotifySearch: boolean
}

// --- MCP v2 management contract (renderer <-> bridge) ---

export type McpCommandAction =
  | 'status'
  | 'enable'
  | 'disable'
  | 'reload'
  | 'login'
  | 'logout'
  | 'reauth'
  | 'add'
  | 'remove'
  | 'test'
  | 'tools'
  | 'catalog'
  | 'call'
  | 'approve'

/** One row of `mcp_status.servers` / `mcp_command_result.servers`. The
 *  bridge sends snake_case keys inside rows today (tool_count,
 *  last_error, …) while the contract is camelCase — readers must accept
 *  both, hence the index signature. */
export interface McpServerRow {
  server: string
  state: string
  enabled?: boolean
  transport?: string
  transportInUse?: string
  toolCount?: number
  reason?: string
  needsAuth?: boolean
  tokenExpiresAt?: number | string | null
  quarantined?: number
  lastError?: string
  restartCount?: number
  lastLatencyMs?: number | null
  schemaChars?: number
  since?: number | null
  [key: string]: unknown
}

/** JSON-Schema-ish object the bridge forwards from an MCP server's
 *  `elicitation/create` request. Only the flat-object subset is rendered
 *  (string / number / integer / boolean / enum properties). */
export interface McpElicitationSchema {
  type?: string
  title?: string
  description?: string
  properties?: Record<string, McpElicitationProperty>
  required?: string[]
  [key: string]: unknown
}

export interface McpElicitationProperty {
  type?: string | string[]
  title?: string
  description?: string
  enum?: Array<string | number>
  enumNames?: string[]
  default?: unknown
  format?: string
  minimum?: number
  maximum?: number
  minLength?: number
  maxLength?: number
  [key: string]: unknown
}

// --- Commands sent from renderer to main (and by main to the bridge) ---

export type BridgeCommand =
  | { type: 'hello'; sessionId: string; workspace: string; model: string }
  | {
      type: 'send_message'
      sessionId?: string
      content: string
      model?: string
      reasoningLevel?: string
      coordinationStrategy?: CoordinationStrategy
      attachments?: CommandAttachment[]
      /** Renderer id for the message, echoed back on the follow-up
       *  events so a pending bubble can be matched to where it landed. */
      clientId?: string
      /** Sent while a turn was running: the bridge slides it into that
       *  turn at its next step instead of queueing a new turn. */
      followup?: boolean
      /** Ctrl+Enter: cut the in-flight LLM call / tool batch short and
       *  inject now. */
      force?: boolean
      /** Tab / ⌥↵: leave the running turn alone; run this as its own turn
       *  once it ends. */
      afterTurn?: boolean
      /** A sub-agent pane's parent. A gateway sub-agent's first run has
       *  saved nothing the bridge could read it from. */
      parentSessionId?: string
      /** What the session has spent (its slice's totalCost), for a bridge
       *  that restores a transcript saved before it kept its own total. */
      totalCost?: number
    }
  | {
      type: 'followup_control'
      sessionId?: string
      clientId: string
      action: 'inject' | 'withdraw'
      restore?: boolean
    }
  | { type: 'cancel'; sessionId?: string; scope?: CancelScope; turnId?: string; gatewayOwned?: boolean }
  | {
      type: 'force_cancel'
      sessionId?: string
      scope?: CancelScope
      /** The turn the operator meant to stop. The bridge refuses a turn
       *  stop when a different turn is running by then (e.g. a memo wake
       *  turn started a moment before), instead of killing that one. */
      turnId?: string
      /** Set by the main process for a session it saw on the gateway's
       *  log: the bridge hands the stop to the gateway, which runs it. */
      gatewayOwned?: boolean
    }
  | { type: 'diagnose' }
  | { type: 'compact'; sessionId?: string; model?: string; reasoningLevel?: string; coordinationStrategy?: CoordinationStrategy }
  | {
      type: 'repair_session'
      sessionId: string
      model?: string
      reasoningLevel?: string
      /** `/repair images`: also strip every image from the model's history. */
      dropImages?: boolean
    }
  | {
      type: 'goal_control'
      sessionId?: string
      action: 'set' | 'status' | 'pause' | 'resume' | 'clear' | 'stop' | 'done'
      goal?: string
      reason?: string
      model?: string
      reasoningLevel?: string
      coordinationStrategy?: CoordinationStrategy
    }
  | {
      type: 'set_model'
      sessionId?: string
      model: string
      reasoningLevel?: string
      coordinationStrategy?: CoordinationStrategy
      /** Named by a refusal of this change (`model_change_refused`). */
      requestId?: string
    }
  | {
      type: 'set_coordination_strategy'
      sessionId: string
      coordinationStrategy: CoordinationStrategy
      model?: string
      reasoningLevel?: string
      /** Named by a refusal of this change (`coordination_strategy_refused`). */
      requestId?: string
    }
  | { type: 'list_skills'; sessionId?: string }
  /** Answered by `memories_snapshot`. */
  | { type: 'list_memories'; sessionId?: string }
  | { type: 'list_subagents'; sessionId?: string }
  | { type: 'list_tools'; sessionId?: string }
  | {
      type: 'mcp_command'
      action: McpCommandAction
      server?: string
      /** Remaining free tokens after `<action> [server]` — e.g. for
       *  `add <url> --name x --enable`, `catalog search <query…>`,
       *  `reauth <server> [scopes…]`. */
      args?: string[]
      tool?: string
      arguments?: Record<string, unknown>
      requestId?: string
    }
  | {
      type: 'mcp_elicitation_response'
      requestId: string
      action: 'accept' | 'decline' | 'cancel'
      content?: Record<string, unknown>
    }
  | {
      type: 'plugin_command'
      action: 'list' | 'install' | 'remove'
      source?: string
      name?: string
      requestId?: string
    }
  | {
      type: 'new_session'
      sessionId?: string
      model?: string
      reasoningLevel?: string
      coordinationStrategy?: CoordinationStrategy
      /** When set, drives this session through the named harness CLI
       *  instead of Freyja's native loop. */
      runtime?: SessionRuntime
    }
  | {
      type: 'switch_session'
      sessionId: string
      model?: string
      reasoningLevel?: string
      coordinationStrategy?: CoordinationStrategy
      runtime?: SessionRuntime
      /** Opaque harness session id from a prior incarnation of this
       *  Freyja session — passed back so the harness can attempt to
       *  resume its own internal session instead of starting fresh. */
      harnessSessionId?: string
      /** Persisted kanban autopilot state from the renderer's slice.
       *  Forwarded so the bridge can re-arm its dispatcher loop after
       *  a restart; without this, ``auto_dispatch_enabled`` defaults to
       *  False in memory even when the slice on disk says it was on. */
      autoDispatchEnabled?: boolean
      /** A sub-agent pane's parent (see send_message). */
      parentSessionId?: string
      /** What the session has spent (see send_message). */
      totalCost?: number
    }
  | { type: 'usage'; sessionId?: string }
  | { type: 'list_files'; sessionId?: string; query: string; limit?: number }
  | {
      type: 'permission_response'
      sessionId?: string
      requestId: string
      approved: boolean
      response?: string
    }
  | {
      type: 'set_permission_policy'
      sessionId?: string
      autoApprove: PermissionTier
    }
  | {
      /** Operator decided on a skill candidate. `action='promote'` writes
       *  the candidate to ~/.freyja/skills/<name>/SKILL.md. `action='discard'`
       *  moves it to the negative library. Routed to the bridge owning the
       *  candidate (the local subprocess for desktop sessions, or the daemon
       *  via the control channel for gateway sessions). */
      type: 'skill_candidate_resolve'
      sessionId?: string
      candidateId: string
      action: 'promote' | 'discard'
      edits?: {
        name?: string
        description?: string
        body?: string
      }
    }
  | {
      /** `/learn-this`: run the skill drafter on this conversation now,
       *  with optional operator guidance. */
      type: 'skill_learn_this'
      sessionId?: string
      guidance?: string
    }
  | { type: 'set_computer_enabled'; enabled: boolean; blocklist?: string[]; allowlist?: string[] }
  | { type: 'computer.emergency_stop'; reason?: string }
  /** Capture the frontmost window that is not Freyja's. The bridge answers
   *  with an `appshot_captured` event carrying the same requestId. */
  | {
      type: 'appshot_capture'
      requestId: string
      source: 'hotkey' | 'button' | 'palette'
      windowId?: number
    }
  | {
      // Edit a user message in place. Truncates the engine transcript to
      // BEFORE the message at `messageOrdinal` (0-indexed across user +
      // assistant message-bearing entries), then re-issues the turn with
      // the new content + attachments.
      type: 'edit_user_message'
      sessionId: string
      messageOrdinal: number
      /** Wall-clock ms (`Message.createdAt`) of the renderer message this
       *  command is anchored on. The bridge resolves the matching engine
       *  entry by timestamp — the only mapping that survives compaction
       *  and tool-heavy turns. `messageOrdinal` is the legacy fallback. */
      messageCreatedAt?: number
      messageFingerprint?: MessageFingerprint
      /** Echoed by `rewind_refused`. */
      requestId?: string
      content: string
      /** The message's text before the edit. The bridge keeps the
       *  message's images and videos, and replaces only this text in the
       *  text block it built around it. */
      previousContent?: string
      attachments?: CommandAttachment[]
    }
  | {
      // Re-run from a user message — drops every message at/after the
      // ordinal in the engine transcript and re-issues the user message
      // verbatim to start a fresh assistant response.
      type: 'rerun_user_message'
      sessionId: string
      messageOrdinal: number
      /** Wall-clock ms (`Message.createdAt`) of the renderer message this
       *  command is anchored on. The bridge resolves the matching engine
       *  entry by timestamp — the only mapping that survives compaction
       *  and tool-heavy turns. `messageOrdinal` is the legacy fallback. */
      messageCreatedAt?: number
      messageFingerprint?: MessageFingerprint
      /** Echoed by `rewind_refused`. */
      requestId?: string
    }
  | {
      // Delete the message at `messageOrdinal` and every message after
      // it. Truncate-and-stop: no follow-up turn is dispatched.
      type: 'delete_messages_from'
      sessionId: string
      messageOrdinal: number
      /** Wall-clock ms (`Message.createdAt`) of the renderer message this
       *  command is anchored on. The bridge resolves the matching engine
       *  entry by timestamp — the only mapping that survives compaction
       *  and tool-heavy turns. `messageOrdinal` is the legacy fallback. */
      messageCreatedAt?: number
      messageFingerprint?: MessageFingerprint
      /** Echoed by `rewind_refused`. */
      requestId?: string
    }
  | {
      // Deep-clone a session into a new one. Two anchors:
      //   · `messageCreatedAt` set → everything created BEFORE that
      //     renderer message (the classic "branch before message N").
      //   · neither `messageCreatedAt` nor a non-negative `messageOrdinal`
      //     → fork the whole session as it stands right now.
      // The bridge clones the engine transcript, every sidecar (goal,
      // inbox, sub-agent re-wake record, event mirror, task + kanban
      // journals) and — with `cloneProject` (default true) — the
      // session's project dir (artifacts, manifest, action ledger,
      // working memory) under the new id, rewriting ids throughout.
      // Workspace files on disk are NOT copied. The renderer persists
      // its own UI slice for the fork on `session_branched`.
      type: 'branch_session'
      sessionId: string
      /** Legacy anchor; -1 (or absent) means "whole session". */
      messageOrdinal: number
      messageCreatedAt?: number
      messageFingerprint?: MessageFingerprint
      newName?: string
      /** Descendant session ids to clone alongside the parent (the
       *  renderer sends only those that existed before the branch
       *  point). The bridge returns the id remap via `session_branched`. */
      childSessionIds?: string[]
      /** Copy the project output dir (artifacts etc.) under the new id.
       *  False shares the source's dir instead. Defaults to true. */
      cloneProject?: boolean
    }
  | {
      // Delete a session: drop it from the bridge's in-memory map,
      // cancel any pending task, and unlink its persisted transcript
      // from ~/.freyja/sessions. The renderer is responsible for the
      // cascade (passing every descendant id in `cascadeSessionIds`)
      // so the bridge can drop the whole subtree atomically.
      type: 'delete_session'
      sessionId: string
      cascadeSessionIds?: string[]
    }
  | {
      // Memory curation from the renderer. The bridge updates the
      // structured JSONL, appends a revision capturing actor/session,
      // and broadcasts a memory_updated event so the sidebar refreshes.
      type: 'memory_update'
      sessionId: string
      id: string
      text?: string
      kind?: string
      scope?: string
      tags?: string[]
      note?: string
    }
  | { type: 'memory_delete'; sessionId: string; id: string; note?: string }
  | {
      // Pin / unpin a transcript entry so the compactor never folds it
      // into a summary (F1 — see docs/COMPACTION-DECISION-DRAFT.md).
      // ``messageOrdinal`` matches the addressing scheme used by
      // edit_user_message / rerun_user_message / delete_messages_from
      // — 0-indexed across user+assistant message-bearing entries.
      type: 'toggle_entry_pin'
      sessionId: string
      messageOrdinal: number
      /** Wall-clock ms (`Message.createdAt`) of the renderer message this
       *  command is anchored on. The bridge resolves the matching engine
       *  entry by timestamp — the only mapping that survives compaction
       *  and tool-heavy turns. `messageOrdinal` is the legacy fallback. */
      messageCreatedAt?: number
      messageFingerprint?: MessageFingerprint
      pinned: boolean
    }
  | { type: 'memory_restore'; sessionId: string; id: string; note?: string }
  | {
      type: 'memory_merge'
      sessionId: string
      ids: string[]
      text: string
      kind?: string
      scope?: string
      tags?: string[]
      note?: string
    }
  | {
      /** Operator-initiated kanban card creation. Flows through the
       *  same `SessionKanbanBoard.create()` path agents use; the only
       *  difference is `actor="operator"` on the bridge side, which
       *  lands in the renderer's card view as `createdBy: "operator"`.
       *  Renderer drives this from the dashboard's board column's
       *  "+ Add task" form. */
      type: 'kanban_operator_create'
      sessionId: string
      title: string
      body?: string
      /** Optional agent profile (e.g. "explore", "code"). When omitted
       *  the card lands in `triage` and a specifier agent picks it up
       *  to figure out the right worker. */
      assignee?: string
      /** 0 = highest priority, 5 = lowest. Defaults to 2 (medium). */
      priority?: number
      /** Card ids this card depends on. Stored as parents on the
       *  board; status auto-flips to `triage` until they're done. */
      parents?: string[]
      /** Card ids that this card blocks. The bridge reparents them
       *  onto the newly created card via the board's `link` method. */
      children?: string[]
    }
  | { type: 'shutdown' }
  // ── Scheduler IPC ─────────────────────────────────────────────────
  | { type: 'scheduler.list_jobs'; id?: string; user_id?: string; surface?: string; status?: string; tag?: string; enabled?: boolean }
  | { type: 'scheduler.get_job'; id?: string; jobId: string }
  | { type: 'scheduler.get_runs'; id?: string; jobId: string; limit?: number }
  | { type: 'scheduler.recent_runs'; id?: string; limit?: number }
  | { type: 'scheduler.metrics'; id?: string }
  | {
      type: 'scheduler.create_job'
      id?: string
      payload: {
        name?: string
        prompt: string
        when?: string
        schedule?: Record<string, unknown>
        timezone?: string
        execution?: unknown
        sinks?: unknown[]
        tags?: string[]
        description?: string
        user_id?: string
        session_id?: string
      }
    }
  | { type: 'scheduler.pause_job'; id?: string; jobId: string }
  | { type: 'scheduler.resume_job'; id?: string; jobId: string }
  | { type: 'scheduler.remove_job'; id?: string; jobId: string }
  | { type: 'scheduler.run_job_now'; id?: string; jobId: string }
  | { type: 'scheduler.cancel_run'; id?: string; runId: string }
  | { type: 'scheduler.daemon_status'; id?: string }
  | { type: 'scheduler.daemon_install'; id?: string; reason?: string }
  | { type: 'scheduler.daemon_uninstall'; id?: string }
  | {
      type: 'scheduler.preview_next_fires'
      id?: string
      jobId?: string
      when?: string
      schedule?: Record<string, unknown>
      timezone?: string
      n?: number
    }
  // Offline working-memory backfill — summarize idle sessions whose
  // working_memory.json is missing/stale. Responds immediately
  // ({started:true}); progress + final report arrive as
  // wm_backfill_complete system events.
  | { type: 'wm.backfill'; id?: string; limit?: number; dryRun?: boolean }
  // ── Voice IPC (docs/GALDR-BUILD.md §2) ────────────────────────────
  | { type: 'voice_session_start' }
  /** GPT-Live seat (docs/GALDR-LIVE.md): the renderer's WebRTC offer. The
   *  bridge creates the session with the API key and answers with
   *  voice_live_answer — no ephemeral secret ever reaches the renderer. */
  | { type: 'voice_live_connect'; voiceSessionId: string; sdp: string }
  | {
      type: 'voice_session_end'
      voiceSessionId: string
      reason: string
      stats?: { seconds: number; inputTokens?: number; outputTokens?: number }
    }
  | {
      type: 'voice_tool_call'
      voiceSessionId: string
      callId: string
      name: string
      argumentsJson: string
      heard?: string
    }
  | {
      type: 'voice_transcript'
      voiceSessionId: string
      role: 'user' | 'assistant'
      text: string
      final: boolean
    }
  | {
      /** An operator comment on a slice of an artifact, routed to whichever
       *  session most recently touched that file. The bridge delivers it the
       *  same way `talk` does — live inbox + wake, cross-process hand-off, or
       *  an inbox sidecar for a session that isn't running — so a note left on
       *  a months-old artifact still reaches the agent that built it. */
      type: 'artifact_note'
      sessionId: string
      noteId: string
      artifactPath: string
      artifactFilename: string
      body: string
      anchor?: { startLine: number; endLine: number; quote: string } | null
    }
  | { type: 'voice_typed_command'; text: string }
  | { type: 'voice_receipts_list'; limit?: number }
  | { type: 'voice_undo'; receiptId: string }
  | { type: 'voice_get_config' }
  | {
      type: 'voice_set_config'
      patch: {
        enabled?: boolean
        model?: string
        voice?: string
        vadMode?: 'semantic_vad' | 'server_vad'
        idleTimeoutSec?: number
        proactiveVoice?: boolean
        quietHours?: { start?: number; end?: number }
        liveBackend?: string
      }
    }

// --- Events produced by the bridge and forwarded to the renderer ---

export interface ToolCatalogEntry {
  name: string
  summary: string
  description: string
  tier: string
}

/**
 * Every session-scoped event carries an optional `sessionId`. Global events
 * (ready, log, error, skill updates, tool catalog) leave it unset.
 */
type SessionId = { sessionId?: string }

/**
 * When main received the event from the bridge or the gateway log (ms). The
 * renderer applies events at its next animation frame, which a hidden window
 * can hold back for minutes: a reducer that stamps an event uses this.
 */
type Received = {
  receivedAt?: number
  /** The bridge's number for a session event, rising in the order it sent
   *  them. A saved session keeps the last one it holds (`lastEventSeq`). */
  _seq?: number
}

export type BridgeEvent = Received & (
  | ({ type: 'ready'; mode: BridgeMode; capabilities: Record<string, unknown> } & SessionId)
  // With a sessionId the error ends that session's live turn; without one
  // it is only a notice.
  | ({ type: 'error'; message: string; recoverable?: boolean } & SessionId)
  | { type: 'log'; level: 'info' | 'warn' | 'error' | 'debug'; message: string }
  | ({
      type: 'turn_start'
      turnId: string
      /** Where to show the reply (ms): just past the turn's user entry,
       *  which the bridge stamps when the turn starts. */
      at?: number
    } & SessionId)
  | ({ type: 'text_delta'; text: string } & SessionId)
  | ({ type: 'thinking_delta'; thinking: string } & SessionId)
  // A model call starts streaming / the engine retries one that failed
  // mid-stream: cut the message back to where that call began.
  | ({ type: 'stream_start' } & SessionId)
  | ({ type: 'stream_reset' } & SessionId)
  | ({ type: 'tool_use_start'; id: string; name: string } & SessionId)
  | ({ type: 'tool_input_delta'; id: string; partialJson: string } & SessionId)
  // `toolName` is the tool that runs. It differs from the `tool_use_start`
  // name when `call_tool` wraps the call: the bridge emits this event twice
  // for one id, first with the wrapper's args, then with the inner tool's
  // args and name. Older bridges omit it.
  | ({
      type: 'tool_input_end'
      id: string
      arguments: Record<string, unknown>
      toolName?: string
    } & SessionId)
  | ({
      type: 'tool_result'
      id: string
      preview: string
      isError: boolean
      durationMs: number
      images?: Array<{
        id?: string
        /** Main stores the bytes and leaves their hash (externalizeEventMedia);
         *  they stay inline only when it could not. */
        dataBase64?: string
        dataSha256?: string
        byteSize?: number
        mimeType: string
        width: number
        height: number
        label?: string
      }>
    } & SessionId)
  | ({ type: 'file_change_set'; changeSet: FileChangeSet } & SessionId)
  | { type: 'tool_catalog_entry'; tool: ToolCatalogEntry }
  | {
      type: 'mcp_status'
      /** v2 contract: full snapshot, one row per configured server. */
      servers?: McpServerRow[]
      /** v1 (still emitted by the bridge on every state transition): a
       *  single flat row. Readers treat a bare `server` as a one-row
       *  upsert. Keys may be snake_case or camelCase. */
      server?: string
      transport?: string
      state?: string
      reason?: string
      since?: number
      tool_count?: number
      restart_count?: number
      last_latency_ms?: number | null
      enabled?: boolean
      schema_chars?: number
      [key: string]: unknown
    }
  | {
      type: 'mcp_command_result'
      ok: boolean
      action?: string
      message?: string
      servers?: Array<Record<string, unknown>>
      /** Tabular payload for `tools` / `catalog` / `test` (row shape is
       *  action-specific; readers must be lenient). */
      rows?: Array<Record<string, unknown>>
      /** Free-form structured payload (e.g. a test report). */
      data?: unknown
      requestId?: string
    }
  | {
      type: 'mcp_oauth_url'
      server: string
      url: string
      redirectUri?: string
      expiresInS?: number
      /** True when the bridge already launched the system browser. */
      opened?: boolean
    }
  | {
      type: 'mcp_oauth_result'
      server: string
      ok: boolean
      error?: string
      expiresAt?: number | string | null
      scopes?: string[]
    }
  | {
      type: 'mcp_elicitation'
      requestId: string
      server: string
      message: string
      mode: 'form' | 'url'
      requestedSchema?: McpElicitationSchema
      url?: string
      timeoutS?: number
    }
  | {
      type: 'plugin_command_result'
      ok: boolean
      action?: string
      message?: string
      plugins?: Array<Record<string, unknown>>
      requestId?: string
    }
  | ({
      type: 'system_event'
      subtype: string
      message: string
      details?: Record<string, unknown>
    } & SessionId)
  | ({ type: 'subagent_spawn'; record: SubagentRecord } & SessionId)
  | ({ type: 'subagent_update'; id: string; patch: Partial<SubagentRecord> } & SessionId)
  | ({ type: 'subagent_done'; id: string; result: string; elapsedMs: number } & SessionId)
  | ({
      /** Reply to `list_subagents`: the session's sub-agents that are
       *  running in the bridge right now. Records the renderer still
       *  shows as running that aren't listed died with an earlier
       *  bridge (see `session_switched.details.runningSubagentIds`). */
      type: 'subagents_snapshot'
      runningIds: string[]
    } & SessionId)
  | ({ type: 'bus_message'; message: BusMessageRecord } & SessionId)
  | ({
      type: 'inbox_event'
      action: 'enqueued' | 'delivered' | 'dropped' | 'withdrawn'
      message: {
        id: string
        fromSession: string
        fromLabel: string
        fromRole: 'operator' | 'agent'
        content: string
        force: boolean
        replyTo: string | null
        timestamp: number
        deliveredAt: number | null
        /** Origin tag. `'spawn'` marks a synthetic event emitted at
         *  sub-agent spawn time so the comm graph can show parent → child
         *  intent (the task itself is delivered as the runner's initial
         *  user message, not via inbox push). `'followup'` is an operator
         *  message sent mid-turn (rendered as a user message, not a chip).
         *  `'memo'` is a background sub-agent reporting that it finished.
         *  `'talk'` (or absent) is regular talk() / operator_talk traffic. */
        kind?: InboxKind
        /** Memo payload: which sub-agent, how it ended. */
        meta?: MemoMeta
        attachmentCount?: number
        clientId?: string
      }
    } & SessionId)
  | ({
      type: 'followup_withdraw_failed'
      clientId: string
      /** Why it could not be taken back — normally "already delivered":
       *  the agent read it first, and it shows in the transcript. */
      reason: string
    } & SessionId)
  | ({
      type: 'followup_queued'
      messageId: string
      clientId?: string | null
      force: boolean
      afterTurn?: boolean
      /** The bridge cut the in-flight step short for it. */
      interrupting: boolean
      at: number
    } & SessionId)
  | ({
      type: 'followup_withdrawn'
      messageId: string
      clientId?: string | null
      content: string
      /** Hand the text back to the composer (the operator stopped the turn). */
      restore: boolean
    } & SessionId)
  | ({
      type: 'followups_promoted'
      at: number
      items: Array<{
        messageId?: string | null
        clientId?: string | null
        content: string
        attachmentCount?: number
        /** Where to show it: past the previous turn's last entry and
         *  before the new turn's user entry, which an anchor on it then
         *  resolves to. Older bridges sent none (`at` - n + j). */
        createdAt?: number
      }>
      /** Renderer-only: the matching pending bubbles, attached by the
       *  store before the slice reducer runs (for their attachments). */
      pending?: PendingFollowup[]
    } & SessionId)
  | ({
      type: 'inbox_injected'
      at: number
      /** Landed between two steps of a turn (vs. at its first step). */
      midTurn: boolean
      items: InjectedItem[]
      /** Renderer-only: see `followups_promoted.pending`. */
      pending?: PendingFollowup[]
    } & SessionId)
  | ({
      type: 'subagent_event'
      id: string
      payload: {
        type: string
        text?: string
        thinking?: string
        tool_name?: string
        tool_id?: string
      }
    } & SessionId)
  | ({
      /** Generative UI widget — emitted by the `show_widget` tool when
       *  an agent wants to render an interactive HTML/SVG fragment
       *  inline in the conversation. The renderer keys widgets by
       *  `toolCallId` so they appear at the exact spot in the message
       *  stream where the tool was invoked. */
      type: 'widget_render'
      toolCallId: string
      widget: {
        id: string
        title: string
        kind: 'html' | 'svg'
        code: string
        loadingMessages: string[]
        createdAt: number
      }
    } & SessionId)
  | ({ type: 'memory_retrieved'; memory: MemoryRecord; reason?: string } & SessionId)
  | ({ type: 'memory_updated'; memory: MemoryRecord; reason?: string } & SessionId)
  | {
      /** Reply to `list_memories`: every memory on disk, archived ones
       *  too. No session id: memories belong to no one session. */
      type: 'memories_snapshot'
      memories: MemoryRecord[]
    }
  | {
      /** A memory edit (update, archive, restore, merge) did not happen. */
      type: 'memory_edit_failed'
      id: string
      action: 'memory_update' | 'memory_delete' | 'memory_restore' | 'memory_merge'
      error: string
    }
  | ({ type: 'skill_retrieved'; skill: Skill; reason?: string } & SessionId)
  | ({ type: 'skill_loaded'; skill: Skill; reason?: string } & SessionId)
  | ({ type: 'skill_pruned'; skill: Skill; reason?: string } & SessionId)
  | ({ type: 'skill_updated'; skill: Skill } & SessionId)
  | ({
      type: 'usage'
      contextTokens?: number
      inputTokens: number
      outputTokens: number
      cacheReadTokens: number
      cacheWriteTokens: number
      /** The session's total spend. The token fields above are the running
       *  turn's; the session's totals are the session* fields (absent on a
       *  sub-agent's usage, whose token fields are its run's). */
      cost: number
      sessionInputTokens?: number
      sessionOutputTokens?: number
      sessionCacheReadTokens?: number
      sessionCacheWriteTokens?: number
      /** Provider's real context window — authoritative dashboard denominator. */
      contextWindow?: number
      /** Estimated composition of the request context (system prompt + tool
       *  schemas + transcript). Lets the panel show WHICH part dominates the
       *  context floor instead of just the total. Static-ish except transcript. */
      systemPromptTokens?: number
      toolTokens?: number
      transcriptTokens?: number
      /** Number of tools registered in this session's tool registry. */
      toolCount?: number
    } & SessionId)
  | ({
      type: 'usage_snapshot'
      contextTokens?: number
      inputTokens: number
      outputTokens: number
      cacheReadTokens: number
      cacheWriteTokens: number
      cost: number
      sessionInputTokens?: number
      sessionOutputTokens?: number
      sessionCacheReadTokens?: number
      sessionCacheWriteTokens?: number
      /** Provider's real context window — authoritative dashboard denominator. */
      contextWindow?: number
      systemPromptTokens?: number
      toolTokens?: number
      transcriptTokens?: number
      toolCount?: number
    } & SessionId)
  | ({ type: 'message_stop'; stopReason: string } & SessionId)
  | ({ type: 'turn_complete'; turnId: string; success: boolean } & SessionId)
  // The turn raised past run_turn's own handler. No turn_complete follows.
  // `hint` is advice for the Slack thread (where the gateway reads its keys).
  | ({ type: 'turn_failed'; message: string; hint?: string; model?: string | null } & SessionId)
  | {
      type: 'scheduler_response'
      requestId?: string
      subtype: string
      jobs?: Record<string, unknown>[]
      job?: Record<string, unknown> | null
      runs?: Record<string, unknown>[]
      run?: Record<string, unknown>
      metrics?: Record<string, unknown>
      status?: Record<string, unknown>
      result?: Record<string, unknown>
      ok?: boolean
      error?: string
      jobId?: string
    }
  | ({
      type: 'file_matches'
      query: string
      matches: Array<{ path: string; name: string }>
    } & SessionId)
  | ({
      type: 'permission_request'
      requestId: string
      level: 'info' | 'low' | 'medium' | 'high' | 'dangerous'
      prompt: string
      reason?: string
      details?: string
    } & SessionId)
  | ({
      /** Drafter produced a new skill candidate awaiting operator review.
       *  The candidate has already passed Skills Guard; `guardVerdict` is
       *  the scan outcome ("safe" or "caution"). Renderer displays a
       *  non-modal toast; operator decides via the
       *  `skill_candidate_resolve` command. */
      type: 'skill_candidate'
      candidateId: string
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
      /** Diff stats against the existing on-disk SKILL.md with the
       *  same name. Lets the SkillToast / SkillCandidatesPanel show
       *  "↻ overwrites existing: +47 / -287 lines" and flag
       *  destructive promotes BEFORE the operator clicks PROMOTE. When
       *  the named skill doesn't exist, exists=false and the candidate
       *  is net-new. */
      existingSkill?: ExistingSkillStats
    } & SessionId)
  | ({
      /** Resolution echo — fired after the operator decides on a
       *  candidate. Renderer uses this to clear the toast even if the
       *  decision came from another surface (Slack click while desktop
       *  was showing the candidate). */
      type: 'skill_candidate_resolved'
      candidateId: string
      action: 'promote' | 'discard'
      actor: 'operator' | 'auto'
      ok?: boolean
      skillPath?: string
      reason?: string
    } & SessionId)
  | ({
      /** Drafter completed a pass. Carries the decision and rationale
       *  so the DrafterActivityStrip can show "last decision: skip
       *  (...)" without needing to dive into events.jsonl. Fired both
       *  for save and skip outcomes; save is also accompanied by a
       *  `skill_candidate` event with the candidate detail. */
      type: 'skill_drafter_pass'
      decision: 'save' | 'skip' | 'discard' | 'error'
      rationale?: string
      model?: string
      ranAt: number
      /** Populated on `decision: 'save'` — operator-facing skill name
       *  + on-disk candidate id so the DrafterActivityStrip can link
       *  to the pending candidate directly. */
      name?: string
      candidateId?: string
      /** Pairs this completion event with the earlier
       *  ``skill_drafter_started`` so the renderer can join start →
       *  end without timing heuristics. Empty for events emitted by
       *  paths that didn't go through the new started flow (none
       *  today, kept optional for safety). */
      runId?: string
    } & SessionId)
  | ({
      /** Drafter sub-agent's session id resolved. Fires once after the
       *  agentic drafter has been spawned and we know the child's
       *  session id. Lets the DrafterRunsPanel row link to the
       *  sub-agent's transcript so the operator can open it. */
      type: 'skill_drafter_run_linked'
      runId: string
      subagentSessionId: string
    } & SessionId)
  | ({
      /** Drafter started a pass. Carries everything the renderer needs
       *  to render an in-flight row in the Drafter Runs view: the
       *  trigger (cadence vs operator-issued /learn-this), the
       *  operator's free-text guidance if any, the list of skills the
       *  drafter is seeing as already-loaded, the conversation size
       *  the drafter is reading, and the model. Pairs with
       *  ``skill_drafter_pass`` via ``runId``. */
      type: 'skill_drafter_started'
      runId: string
      startedAt: number
      trigger: 'cadence' | 'learn_this' | 'unknown'
      guidance: string
      loadedSkills: string[]
      allSkillsCount: number
      conversationCharCount: number
      model: string
      sourceTurnId?: string
    } & SessionId)
  | ({
      /** Periodic cadence-counter snapshot. The bridge emits one per
       *  tick so the operator can see "next drafter pass in N turns."
       *  `turnsUntilTrip` may be 0 when a trip is imminent. */
      type: 'cadence_state'
      turnsSinceLastReview: number
      turnsUntilTrip: number
      lastTrippedAt?: number
    } & SessionId)
  | ({
      /** Renderer-side title update. The bridge fires this after the
       *  first user → assistant exchange completes so it can give a
       *  default-titled session a concise Haiku-generated label
       *  ("Spec review", "Pricing audit", etc.). `source: 'auto'`
       *  signals automatic origin so future operator/manual renames
       *  can be distinguished if needed; nothing currently branches
       *  on it. */
      type: 'session_renamed'
      title: string
      source?: 'auto' | 'operator'
    } & SessionId)
  | ({
      /** Append a single message to a session's transcript out-of-band
       *  (i.e. not produced by the runner's turn loop). Used by the
       *  deep judge synthesis pass to inject the "render verdict now"
       *  user prompt into the judge subagent's session so the operator
       *  can see investigation → synthesis as one continuous chat.
       *
       *  The reducer treats this as a hard append: the message lands
       *  at the end of the existing transcript, indexed by its own id
       *  (no merging with the streaming-message id). Use turn_start +
       *  text_delta for streaming assistant content; this event is for
       *  fully-formed messages whose text is known up front. */
      type: 'message_appended'
      role: 'user' | 'assistant' | 'system'
      content: string
      messageId?: string
      createdAt?: number
    } & SessionId)
  | ({
      /** The bridge did not act on an edit, rerun or delete (its message
       *  went into a compaction summary, a turn is running, the agent has
       *  no entry for it, ...). The renderer cut its chat when it sent the
       *  command, and puts it back. */
      type: 'rewind_refused'
      requestId?: string | null
      /** Refused because a turn is running: the renderer puts that turn
       *  back on screen as well as the chat. */
      turnRunning?: boolean
    } & SessionId)
  | ({
      /** The bridge did not deliver a message typed for a session: a Slack
       *  session's did not go to the gateway (none runs, or it is too large
       *  to hand over), a sub-agent had nothing saved to resume, or a
       *  scheduled job's session runs in the background scheduler. The
       *  renderer showed it as sent, and takes it back out: its text and
       *  attachments go back into the composer. */
      type: 'send_refused'
      /** The `clientId` of the refused `send_message`. */
      clientId?: string | null
    } & SessionId)
  | ({
      type: 'session_spawned'
      parentSessionId: string
      title: string
      model: string
      reasoningLevel?: string
      task: string
      /** Full system prompt the child runner is configured with. Stored
       *  on the child slice so the conversation pane can render it as a
       *  collapsible header — useful for inspecting judge / calibrator
       *  child sessions where the system prompt is the whole contract. */
      systemPrompt?: string
      mode?: string
      agentType?: string
      coordinationStrategy?: CoordinationStrategy
      kanbanTaskId?: string
      taskId?: string
      workspace?: string
      createdAt: number
      /** Re-wake metadata — set by SubAgentTool.resume_archived. */
      wokenBy?: 'operator' | 'agent'
      resumed?: boolean
    } & SessionId)
  | ({
      type: 'session_completed'
      success: boolean
      elapsedMs: number
      contextTokens?: number
      inputTokens?: number
      outputTokens?: number
      toolsCalled?: number
      artifactPath?: string
      createdFiles?: string[]
    } & SessionId)
  | {
      // Bridge answers a delete_session. `filesKept`: another process runs
      // the session (a scheduled job's tick owner, the gateway), so the
      // bridge only dropped its own copy and every file stays.
      type: 'session_deleted'
      deletedSessionId: string
      filesKept: boolean
    }
  | {
      // Bridge confirms a branch operation. `idRemap` maps every old
      // session id (parent + each cloned subagent) to its new id; the
      // renderer applies the same remap to its in-memory snapshots.
      type: 'session_branched'
      originalSessionId: string
      newSessionId: string
      newName: string
      messageOrdinal: number
      /** Echo of the branch anchor (renderer ms), null for a whole fork.
       *  The renderer truncates its own UI slice at this point. */
      messageCreatedAt?: number | null
      /** Where compaction events end in the fork (ms): later than the
       *  anchor when the fork keeps a summary made after it, since that
       *  compaction is then part of the fork's history. */
      compactionRecordsUntil?: number | null
      /** The fork's kanban board, replayed from the journal rows kept
       *  before the anchor; null for a whole fork. */
      kanbanCards?: Array<Record<string, unknown>> | null
      idRemap: Record<string, string>
      childMappings: Array<{ oldId: string; newId: string }>
      /** Project dir the fork writes into (its own id when cloned). */
      projectSessionId?: string
      projectCloned?: boolean
    }
  // --- Computer-use events ---
  | ({
      type: 'computer_session_start'
      parentSessionId: string
      goal: string
      targetApp?: string
      maxSteps: number
    } & SessionId)
  | ({
      type: 'computer_session_end'
      outcome: 'done' | 'failed' | 'cancelled' | 'stuck'
      summary: string
    } & SessionId)
  | ({
      type: 'screenshot_frame'
      // As for a tool result's images. Historical name: may be JPEG data.
      pngBase64?: string
      pngSha256?: string
      byteSize?: number
      mimeType?: string // "image/png" or "image/jpeg"; defaults to png
      width: number
      height: number
      takenAt: number
      reason?: string
    } & SessionId)
  | ({
      type: 'action_planned'
      action: string
      description?: string
      x?: number
      y?: number
      w?: number
      h?: number
      key?: string
      modifiers?: string[]
      double?: boolean
      length?: number
    } & SessionId)
  | ({
      type: 'action_executed'
      action: string
      success: boolean
      durationMs: number
      error?: string
    } & SessionId)
  | { type: 'emergency_stop'; reason?: string; stopped?: number }
  // Which processes confirmed an emergency stop: the app's bridge, and the
  // Slack gateway and the scheduler daemon when they run. `stopped` is
  // the cancel signals each fired, null for one that did not answer.
  | {
      type: 'emergency_stop_report'
      stopId: string
      message: string
      processes: { process: string; confirmed: boolean; stopped: number | null }[]
    }
  // ── Voice events (docs/GALDR-BUILD.md §2) ─────────────────────────
  // Deliberately NOT session-scoped: voice sessions are keyed by
  // voiceSessionId, not by chat sessionId, so these skip the SessionId
  // mixin and its per-session persistence side effects.
  | {
      type: 'voice_session_ready'
      voiceSessionId: string
      /** 'live' = GPT-Live: no client secret; the SDP exchange goes through
       *  voice_live_connect. Absent on older bridges ⇒ realtime. */
      transport?: 'realtime' | 'live'
      clientSecret: string
      model: string
      /** GPT-Live only: the Responses model the session delegates to. */
      backendModel?: string
      expiresAt: number
      webrtcUrl: string
    }
  | {
      /** Answer to voice_live_connect — always sent, ok or not, so the
       *  renderer's pending SDP exchange settles. */
      type: 'voice_live_answer'
      voiceSessionId: string
      ok: boolean
      sdp?: string
      liveSessionId?: string
      error?: string
    }
  | {
      type: 'voice_session_closed'
      voiceSessionId: string
      reason: string
      receiptsCount: number
      seconds: number
    }
  | {
      type: 'voice_tool_result'
      voiceSessionId?: string
      callId: string
      ok: boolean
      /** JSON string for the model — relayed verbatim as function_call_output. */
      output: string
      say?: string
      receipt?: Receipt
      needsConfirm?: { token: string; summary: string }
      /** Visual computer-control rework (docs/GALDR-BUILD.md §12.1): a
       *  screenshot the realtime model should SEE. Set only by computer.*
       *  verbs. The renderer injects it as an `input_image` user item after
       *  the function_call_output text and prunes the previous one so only
       *  the newest screenshot stays in the conversation. base64 PNG. */
      imageB64?: string
      /** 'image/png' unless the bridge re-encoded an oversized screenshot
       *  as JPEG to fit the data channel (same pixel dimensions). */
      imageMime?: string
      imageW?: number
      imageH?: number
    }
  | { type: 'voice_receipt'; receipt: Receipt }
  | { type: 'voice_receipts'; receipts: Receipt[] }
  | { type: 'voice_config'; config: VoiceConfig }
  | { type: 'voice_error'; voiceSessionId?: string; code: string; message: string }
  | {
      /** Floor detected a stop-word in the live transcript. Renderer must
       *  response.cancel, pause playback, and end the session. */
      type: 'voice_panic'
      voiceSessionId: string
      matched: string
    }
  | { type: 'voice_timer_fired'; label: string; seconds: number }
  | {
      /** A spawned mission finished (report-back watcher). If a voice
       *  session is live the renderer speaks it in-conversation. */
      type: 'voice_mission_update'
      /** Active voice session at report time, '' when none was live. */
      voiceSessionId: string
      missionSessionId: string
      title: string
      /** Final assistant text, capped at 400 chars bridge-side. */
      text: string
    }
  | {
      /** Proactive unprompted announcement — Freyja speaking up when a
       *  background mission finished and NO live exchange was open. The
       *  bridge already gated this (proactiveVoice on, not quiet hours,
       *  no active session, deduped); the renderer re-checks proactiveVoice
       *  and plays audioB64 through a dedicated short-lived audio element. */
      type: 'voice_announce'
      /** The spoken line (also shown in the subtle notice). */
      text: string
      /** base64 audio from the bridge's TTS; may be absent if synth failed. */
      audioB64?: string
      /** MIME type of audioB64 (audio/wav since the Realtime TTS); mp3 if absent. */
      audioMime?: string
      /** What triggered it — 'mission' for a finished background mission. */
      source: 'mission'
    }
  | {
      /** Which global hotkey the MAIN process actually managed to
       *  register for the voice toggle. Sent on every window load. The
       *  accelerator is a fallback chain (⌥Space is commonly taken by
       *  Raycast/Alfred), so the UI reads this instead of hardcoding a
       *  label that might be a lie. Both fields are null when every
       *  candidate was taken — the title-bar sigil still works. */
      type: 'voice_hotkey'
      accelerator: string | null
      label: string | null
    }
  | {
      /** Which global hotkey the main process registered for appshots.
       *  Same fallback-chain idea as `voice_hotkey`; null when every
       *  candidate was taken, and the composer button still works. */
      type: 'appshot_hotkey'
      accelerator: string | null
      label: string | null
    }
  | {
      /** Result of an `appshot_capture` command. `image` is null when the
       *  image part failed but the text arrived; `appshot.textStatus` says
       *  the same for the text. `error` is set only when `ok` is false. */
      type: 'appshot_captured'
      requestId: string
      source: string
      ok: boolean
      error?: string
      appshot?: AppshotMeta
      image?: {
        mimeType: string
        dataBase64: string
        width: number
        height: number
      } | null
    }
)

// --- ⌘K palette intent (Jev) ---

/** One Jev pass over a palette query. `domain` picks the widget family,
 *  `subTarget` the granular view inside it, `readiness` (0..2) how complete
 *  the instruction is. Slot values (who, when, which model) are parsed in
 *  the renderer, not here. */
export interface JevPaletteDecision {
  ok: boolean
  query: string
  domain: string
  subTarget: string
  /** Confidence of the domain choice, 0..1. */
  confidence: number
  subTargetConfidence?: number
  /** 0 fragment · 1 clear but missing a detail · 2 complete. */
  readiness: number
  probabilities?: Record<string, number>
  latencyMs: number
  error?: string
}

// --- Channel names ---

export const IPC = {
  bridgeEvent: 'harness:bridge-event',
  sendCommand: 'harness:send-command',
  getMode: 'harness:get-mode',
  requestDemoBurst: 'harness:demo-burst',
  restartBridge: 'harness:restart-bridge',
  openExternal: 'shell:open-external',
  /** Open a file in its default app; a file the OS would run is revealed in Finder instead. */
  openPath: 'shell:open-path',
  /** Store a widget document in main and get the freyja-widget: URL that serves it. */
  widgetServe: 'widget:serve',
  /** Save a stored image (its freyja-media: address) where the owner picks. */
  mediaDownload: 'media:download',
  appInfo: 'app:info',
  sessionList: 'session:list',
  sessionLoad: 'session:load',
  sessionSave: 'session:save',
  sessionIndexSave: 'session:index-save',
  sessionIndexPatch: 'session:index-patch',
  sessionDelete: 'session:delete',
  sessionHide: 'session:hide',
  /** Sidebar search over the text of every session file on disk. */
  sessionSearch: 'session:search',
  sessionExport: 'session:export',
  sessionDownload: 'session:download',
  settingsGet: 'settings:get',
  settingsUpdate: 'settings:update',
  artifactRead: 'artifact:read',
  artifactWrite: 'artifact:write',
  // Global artifact index — every file every session ever produced. Backed by
  // the main-process scan of ~/.freyja/projects/*/manifest.jsonl, NOT by the
  // renderer's session-scoped `artifacts` slice.
  /** Resolve an artifact path to a URL on the local preview origin, so the
   *  preview iframe gets a real HTTP document with working asset paths and
   *  Range support instead of a script-less file:// frame. */
  artifactServeUrl: 'artifact:serveUrl',
  artifactIndexQuery: 'artifact:index:query',
  artifactIndexStats: 'artifact:index:stats',
  artifactIndexRevisions: 'artifact:index:revisions',
  artifactNoteList: 'artifact:notes:list',
  artifactNoteCreate: 'artifact:notes:create',
  artifactNoteResolve: 'artifact:notes:resolve',
  compactionMetrics: 'compaction:metrics',
  getActionLedger: 'session:actionLedger',
  getTurnLedger: 'session:turnLedger',
  getWorkingMemory: 'session:workingMemory',
  getRecall: 'session:recall',
  getBriefing: 'briefing:read',
  // Gateway / Slack onboarding
  gatewayStatus: 'gateway:status',
  gatewayInstall: 'gateway:install',
  gatewayUninstall: 'gateway:uninstall',
  gatewayStart: 'gateway:start',
  gatewayStop: 'gateway:stop',
  slackManifest: 'gateway:slack:manifest',
  slackCopyManifest: 'gateway:slack:copy-manifest',
  slackVerifyTokens: 'gateway:slack:verify-tokens',
  slackSaveTokens: 'gateway:slack:save-tokens',
  slackSetAllowlist: 'gateway:slack:set-allowlist',
  slackGetConfig: 'gateway:slack:get-config',
  // Skill-learning IPC — operator-facing inspection + edit surfaces.
  skillRollup: 'skill:rollup',
  skillListCandidates: 'skill:listCandidates',
  skillListRejected: 'skill:listRejected',
  skillListPromoted: 'skill:listPromoted',
  skillSave: 'skill:save',
  skillReadFile: 'skill:readFile',
  skillOpen: 'skill:open',
  skillCandidateDiff: 'skill:candidateDiff',
  fsCompletePath: 'fs:completePath',
  llmKeysProbe: 'llm:keys:probe',
  // Voice: main-process ⌥Space globalShortcut → renderer toggleVoice().
  voiceToggle: 'voice:toggle',
  /** ⌘K palette: classify a natural-language query through Jev (System One). */
  jevClassify: 'jev:classify',
  palettePrs: 'palette:prs',
  paletteClipboard: 'palette:clipboard',
  paletteReveal: 'palette:reveal',
  paletteOpenExternal: 'palette:openExternal',
  // Island: the notch-hugging mini view (shared/island.ts). The main
  // renderer pushes a digest of its store, main relays it to the island
  // window, and the island's actions come back to be performed by the
  // main renderer.
  islandDigest: 'island:digest',
  islandState: 'island:state',
  islandGeometry: 'island:geometry',
  islandAction: 'island:action',
  islandPerform: 'island:perform',
  islandControl: 'island:control',
  islandToggle: 'island:toggle',
  /** The ⌘K rows for the island's field: main renderer → main → island. */
  islandPalette: 'island:palette',
} as const

/** Answer to `session:search` (src/main/sessionSearch.ts). */
export interface SessionSearchResult {
  ok: boolean
  /** Sessions whose title or message text holds every query token as the
   *  start of a word, the sidebar's own match rule. */
  ids: string[]
  /** Session files the index holds. */
  sessions?: number
  /** Files this query had to read because they changed since the last one. */
  reread?: number
  error?: string
}

// ── Gateway IPC result types ────────────────────────────────────

// ─── Morning briefing contract ───────────────────────────────────────
// Written daily by the briefer scheduled job to
// ~/.freyja/briefing/{date}/briefing.json (schema authored in
// bridge/briefing.py BRIEFING_SCHEMA_DOC — keep in lockstep).

export interface BriefingIntent {
  kind: 'open_session' | 'fire_job' | 'prompt'
  session_id?: string | null
  job_id?: string | null
  prompt?: string | null
}

export interface BriefingAction {
  label: string
  kind: 'primary' | 'secondary'
  intent?: BriefingIntent | null
}

export interface BriefingProject {
  name: string
  /** 'quiet' only appears in version-1 editions. */
  state: 'ready' | 'in_motion' | 'blocked' | 'quiet'
  attention?: boolean
  /** YYYY-MM-DD of the newest work in any of the project's sessions (v2). */
  last_active?: string | null
  /** Where it stands now. */
  summary: string
  /** What changed since the last edition (v2). */
  moved?: string[] | null
  /** Open work and who owns it (v2). */
  pending?: string[] | null
  /** The single next action, naming who does it (v2). */
  next?: string | null
  session_id?: string | null
}

export interface BriefingDecision {
  verb: string
  project: string
  ref?: string
  meta?: string
  body: string
  actions: BriefingAction[]
}

export interface BriefingTodayItem {
  time?: string
  project: string
  what: string
  duration?: string
  intent?: BriefingIntent | null
}

export interface BriefingDoc {
  version: number
  date: string
  generated_at_iso?: string
  since_label?: string
  hero?: { projects_in_motion?: number; events_since?: number }
  projects?: BriefingProject[]
  decisions?: BriefingDecision[]
  today?: BriefingTodayItem[]
  weekly_review?: unknown
  colophon?: string
}

export interface BriefingReadResult {
  ok: boolean
  dates: string[]
  date: string | null
  json: BriefingDoc | null
  markdown: string | null
  brieferJobId: string | null
  error?: string
}

export interface GatewayStatus {
  pid: number | null
  freyjaBin: string | null  // resolved path to the `freyja` binary
  plistInstalled: boolean
  plistPath: string
  logPath: string
  errPath: string
  slackConfigured: boolean   // both tokens present in ~/.freyja/.env
  // Read from the allowlist config, which knows only team ids; the
  // names come from a live Slack check (SlackVerifyResult), not here.
  workspaces: Array<{
    teamId: string
    teamName?: string
    botUserId?: string
    botName?: string
    allowlist: string[]      // empty = allow any in this workspace
  }>
  error?: string
}

export interface SlackVerifyResult {
  ok: boolean
  botName?: string
  botUserId?: string
  teamId?: string
  teamName?: string
  error?: string
}

export interface SlackManifestResult {
  ok: boolean
  manifestJson?: string
  manifestPath?: string
  error?: string
}

export interface SimpleResult {
  ok: boolean
  error?: string
  message?: string
}

/** Stats comparing a candidate body to the existing on-disk SKILL.md.
 *  Computed in bridge/knowledge/learning/drafter.py at candidate-emit
 *  time AND by the list-candidates helper for pre-existing pending
 *  candidates. ``isDestructive`` is true when the new body deletes
 *  ≥100 lines OR ≥50% of the existing body — the operator gets a
 *  red warning + a renamed PROMOTE button in either case. */
export interface ExistingSkillStats {
  exists: boolean
  linesAdded?: number
  linesRemoved?: number
  linesExisting?: number
  linesNew?: number
  bytesExisting?: number
  bytesNew?: number
  isDestructive?: boolean
  skillPath?: string
}

export interface SkillCandidateDiffResult {
  ok: boolean
  /** False when no existing SKILL.md — the "diff" is the whole new
   *  body. The renderer renders this as a single +-block. */
  exists?: boolean
  skillPath?: string
  existingBody?: string
  candidateBody?: string
  /** difflib.unified_diff output joined by newlines. Empty when
   *  exists=false. */
  unifiedDiff?: string
  error?: string
}

// Local filesystem path-completion result. Used by the InputDock to
// offer Hermes-style autocomplete when the operator types `~/` or `/`
// in a message. Handler lives in main.ts (direct Node fs, no bridge
// round-trip) because the data is local and the suggestion needs to
// be responsive on every keystroke.
export interface PathCompletionResult {
  ok: boolean
  /** Up to N entries matching the prefix. Empty array on no match. */
  matches: Array<{
    /** Basename of the entry. */
    name: string
    /** Full path with `~/` left intact when the prefix used it, so
     *  the inserted string matches what the operator was typing. */
    path: string
    /** True for directories — InputDock appends a trailing `/` on
     *  insertion so the operator can keep tab-completing. */
    isDir: boolean
  }>
  error?: string
}

// ── Skill-learning IPC result types ─────────────────────────────

export interface SkillRollupResult {
  ok: boolean
  /** Serialized ValueRollup — only present on ok=true. */
  rollup?: {
    skill: string
    score: number
    headline: string
    loadCount: number
    windowedLoadCount: number
    counts: Record<string, number>
    recentOutcomes: Array<{
      ts: number
      category: string
      evidence?: string
      sessionId?: string
      turnId?: string
    }>
    computedAt: number
  }
  error?: string
}

export interface SkillCandidateRecord {
  candidateId: string
  name: string
  description: string
  skillType: string
  bodyPreview: string
  body?: string
  triggers: string[]
  tags: string[]
  guardVerdict: 'safe' | 'caution' | 'dangerous'
  guardSummary?: string
  decision: 'save' | 'discard' | 'skip'
  draftedAt: number
  sourceSessionId?: string
  sourceTurnId?: string
  /** Same shape as the skill_candidate event field — populated by
   *  list-candidates so the panel can render the +/- badge on every
   *  pending row, not just on freshly-arrived ones. */
  existingSkill?: ExistingSkillStats
}

export interface SkillRejectedRecord extends SkillCandidateRecord {
  rejectedAt?: number
  reason?: string
  actor?: string
}

/** A skill that was promoted from a candidate. Backs the "learned" tab
 *  in SkillCandidatesPanel. Lives in `~/.freyja/skills/.events.jsonl`
 *  (EVENT_PROMOTED entries); the bridge dehydrates each entry by reading
 *  the corresponding SKILL.md for description/triggers/tags. */
export interface SkillPromotedRecord {
  candidateId: string
  name: string
  description: string
  triggers: string[]
  tags: string[]
  promotedAt: number
  skillPath?: string
  /** Reconstructed from the SKILL.md frontmatter+body when available. */
  body?: string
  bodyPreview?: string
  /** Optional actor (operator | autopromote) — recorded in the event log. */
  actor?: string
  /** Session that produced the original candidate. Lets the activity
   *  panel scope its "learned" tab to the current session + descendants
   *  instead of showing every promote across every session. */
  sourceSessionId?: string
}

export interface SkillListResult {
  ok: boolean
  candidates?: SkillCandidateRecord[]
  rejected?: SkillRejectedRecord[]
  promoted?: SkillPromotedRecord[]
  error?: string
}

export interface SkillReadResult {
  ok: boolean
  body?: string
  path?: string
  error?: string
}

export interface LlmKeysProbeResult {
  ok: boolean
  /** Keys that are present in the desktop's process.env AND already
   *  saved to ~/.freyja/.env where the daemon will read them. */
  present: string[]
  /** Keys missing from process.env entirely. The daemon won't have
   *  these unless the operator adds them to ~/.freyja/.env by hand. */
  missing: string[]
  /** Whether at least one frontier-tier key (Anthropic / OpenAI) is
   *  available somewhere — useful for the wizard to say "you'll need
   *  this to use Slack" with a stronger warning vs. soft heads-up. */
  hasFrontierKey: boolean
  error?: string
}

export interface CompactionMetricsResult {
  ok: boolean
  rows: CompactionTelemetryRow[]
  error?: string
}

export type CompactionTelemetryRow =
  | {
      type: 'pressure_signal'
      ts: number
      session_id: string
      agent_type?: string | null
      parent_session_id?: string | null
      band: 'clean' | 'pruning' | 'awareness' | 'soft' | 'strong' | 'fallback'
      pressure_pct: number
      used_tokens: number
      effective_window: number
      model?: string
    }
  | {
      type: 'compaction_event'
      ts: number
      session_id: string
      /** The bridge's turn, or a sub-agent's step `<sub id>-t<n>`. Empty
       *  on thrash_skip and computer-use rows. */
      turn_id?: string | null
      agent_type?: string | null
      parent_session_id?: string | null
      subtype: string
      model?: string
      tokens_before: number
      tokens_after: number
      /** The window less the reply's reserve, and the sizes before and
       *  after as a percent of it. Null when the event carried none. */
      effective_window?: number | null
      pressure_pct_before?: number | null
      pressure_pct_after?: number | null
      /** The reading that set a pre-request or overflow compaction off,
       *  and its percent of the window. The sizes before and after are
       *  both the tokenizer's count, so the size before is not this. */
      trigger_tokens?: number | null
      trigger_pressure_pct?: number | null
      /** media_pruning rows: how many images left the context. Null when
       *  the event carried none. */
      omitted_images?: number | null
      summary_tokens?: number
      mechanism: string
      trigger?: string | null
      scope?: string | null
      reason?: string | null
      resumed_from_previous?: boolean
      summarizer_input_tokens?: number
      summarizer_output_tokens?: number
      summarizer_duration_ms?: number
      summarizer_cost_usd?: number | null
      /** First ~240 chars of the produced summary — for at-a-glance
       *  lists where the full text is too long. */
      summary_excerpt?: string | null
      /** Full produced summary text. Powers the clickable
       *  compaction-log rows in the dashboard so users can inspect
       *  exactly what was summarized. */
      summary_text?: string | null
      /** thrash_skip rows: how many compactions in a row saved < 10%. */
      ineffective_run?: number
    }
  | {
      type: 'llm_call_metric'
      ts: number
      session_id: string
      turn_id?: string
      agent_type?: string | null
      parent_session_id?: string | null
      model: string
      input_tokens: number
      output_tokens: number
      cache_read_tokens: number
      cache_write_tokens: number
      cost_usd: number | null
      duration_ms: number
      /** "main" for regular agent-loop calls; "summarizer" for
       *  compaction LLM calls forwarded through the runner's
       *  on_llm_call hook. Lets the dashboard break out compaction
       *  overhead distinct from main-loop spend. */
      call_kind?: 'main' | 'summarizer'
      /** Only set when call_kind === 'summarizer': true iff this
       *  summarizer call used the SUMMARY_UPDATE_PROMPT (iterative
       *  path) instead of the fresh SUMMARY_PROMPT. */
      iterative_summarizer?: boolean | null
    }
  | {
      type: 'tool_call_metric'
      ts: number
      session_id: string
      turn_id?: string
      agent_type?: string | null
      parent_session_id?: string | null
      tool_call_id?: string
      tool_name: string
      duration_ms: number
      ok: boolean
      result_bytes: number
    }
  | {
      type: 'profile_invocation'
      ts: number
      session_id: string
      parent_session_id: string
      agent_type: string
      model: string
      max_iterations: number | null
      task_preview: string
    }
  | {
      type: 'profile_completion'
      ts: number
      session_id: string
      parent_session_id: string
      agent_type: string
      iterations_used: number
      final_outcome: 'success' | 'error' | 'cancelled'
      duration_ms: number
    }
  | {
      type: 'summarize_context_call'
      ts: number
      session_id: string
      turn_id?: string
      agent_type?: string | null
      parent_session_id?: string | null
      scope: string
      level_requested?: string
      level_used?: string
      preserve_facts_count?: number
      preserve_facts_missing?: string[]
      pinned_ordinals?: number[]
      reason?: string
      pressure_pct_at_call?: number | null
      tokens_before: number
      tokens_after: number
      resumed_from_previous?: boolean
      entries_removed?: number
      success: boolean
      error?: string | null
      elapsed_ms?: number
      model?: string
    }

/** A text artifact up to this size is read whole; a larger one in parts. */
export const ARTIFACT_WHOLE_BYTES = 32 * 1024 * 1024
/** The size of one part of a larger text artifact. */
export const ARTIFACT_PART_BYTES = 8 * 1024 * 1024

/** Response from the artifact:read IPC. */
export interface ArtifactReadResult {
  ok: boolean
  /** Text content (decoded utf-8): the whole file, or `part` of it. Null when
   *  binary. */
  content: string | null
  /** True for bytes (images, media, archives). They are not sent: a viewer
   *  loads them from the preview origin (`artifact:serveUrl`). */
  binary: boolean
  /** MIME type inferred from extension. */
  mimeType: string
  /** Size in bytes. */
  size: number
  /** When the file last changed (ms). */
  modifiedAt?: number
  /** Set when the file is too long to send whole: `content` holds the bytes
   *  from `start` to `end`, and `firstLine` is its first line's number. */
  part?: { start: number; end: number; firstLine: number }
  /** Hash of exactly what was returned. The editor sends it back on save as
   *  an optimistic-concurrency guard. */
  sha256?: string
  /** Error message if ok=false. */
  error?: string
}

// ── Global artifact index ───────────────────────────────────────
//
// These mirror python's manifest row shape (`creatorId`/`sessionId`), NOT the
// renderer's session-scoped `ArtifactRecord` (whose field is `creator`). The
// two records describe the same facts and routinely disagree — the manifest is
// the durable one. Don't feed one into code expecting the other without
// mapping the field names.

/** One artifact — the newest revision of one path, with the rest folded in. */
export interface ArtifactIndexRow {
  /** Stable across re-ingests: derived from the path. */
  id: string
  path: string
  filename: string
  /** Lowercased extension, no dot. Empty for extensionless files. */
  fileType: string
  /** Session whose project dir owns the manifest this came from. */
  sessionId: string
  /** Human title for that session, joined from the session index. */
  sessionTitle?: string
  /** Directory name under ~/.freyja/projects (the sanitized session id). */
  projectId: string
  /** Who wrote the newest revision — 'parent' or a sub-agent session id. */
  creatorId: string
  creatorLabel: string
  /** Operation on the newest revision: write | edit | create | update |
   *  subagent_artifact | user_edit. */
  operation: string
  source: string
  /** Newest revision timestamp — "last touched". */
  createdAt: number
  /** Oldest revision timestamp — "first produced". */
  firstSeenAt: number
  /** How many manifest rows exist for this path. */
  revisions: number
  bytes: number
  lines: number | null
  sha256: string | null
  /** Re-stat'ed at ingest, not trusted from the manifest — ~6 % of indexed
   *  paths no longer exist on disk. */
  exists: boolean
  /** File mtime when last ingested, present only when the file still exists. */
  modifiedAt?: number
  /** Precomputed at ingest so rendering a page costs zero file reads. */
  title: string
  excerpt: string
  agentType?: string
  task?: string
  toolCallId?: string | null
  /** Open notes attached to this artifact. */
  noteCount?: number
}

export interface ArtifactIndexFacets {
  types: Array<{ key: string; count: number }>
  sessions: Array<{ id: string; title: string; count: number }>
  creators: Array<{ id: string; label: string; count: number }>
}

export interface ArtifactIndexStats {
  artifacts: number
  revisions: number
  sessions: number
  projects: number
  /** Indexed paths that no longer exist on disk. */
  missing: number
  builtAt: number
}

export type ArtifactSortKey =
  | 'newest'
  | 'oldest'
  | 'name'
  | 'title'
  | 'size'
  | 'revisions'
  | 'session'

export interface ArtifactQuery {
  text?: string
  types?: string[]
  sessionIds?: string[]
  creators?: string[]
  onlyExisting?: boolean
  sort?: ArtifactSortKey
  offset?: number
  limit?: number
  /** Skip the ingest min-interval guard (the explicit refresh button). */
  forceRefresh?: boolean
}

export interface ArtifactQueryResult {
  ok: boolean
  rows: ArtifactIndexRow[]
  /** Matches before paging. */
  total: number
  /** Computed over the WHOLE index, so the filter rail doesn't collapse to
   *  whatever the current search already narrowed to. */
  facets: ArtifactIndexFacets
  stats: ArtifactIndexStats
  /** Set when the match set is larger than one query can return. Rows past
   *  this cannot be reached by scrolling — the operator has to filter. */
  cappedAt?: number
  error?: string
}

/** One manifest row for a path, as shown in the revision history. */
export interface ArtifactRevisionRow {
  id: string
  createdAt: number
  operation: string
  source: string
  creatorId: string
  creatorLabel: string
  bytes: number
  lines: number | null
  sha256: string | null
  toolCallId?: string | null
  additions?: number | null
  deletions?: number | null
}

/**
 * A comment the operator attached to a slice of an artifact.
 *
 * Notes are how a review turns back into work: writing one routes the comment
 * to whichever session most recently touched the artifact, so the agent that
 * built the thing is the one asked to change it.
 */
export interface ArtifactNote {
  id: string
  artifactPath: string
  artifactFilename: string
  createdAt: number
  /** The highlighted region, captured at write time. Null for a whole-file
   *  note. `quote` lets the anchor survive edits that move line numbers. */
  anchor: { startLine: number; endLine: number; quote: string } | null
  body: string
  /** Session the note was routed to — the artifact's most recent writer. */
  targetSessionId: string
  targetSessionTitle?: string
  status: 'pending' | 'delivered' | 'failed' | 'resolved'
  deliveredAt?: number
  resolvedAt?: number
  error?: string
  /** Artifact hash when the note was written, so a stale anchor is detectable. */
  artifactSha256?: string | null
}

export interface ArtifactNoteListResult {
  ok: boolean
  notes: ArtifactNote[]
  error?: string
}

export interface ArtifactNoteCreateResult {
  ok: boolean
  note?: ArtifactNote
  /** How the note reached the session: 'live' | 'queued' | 'none'. */
  delivery?: string
  error?: string
}

export type PermissionTier = 'none' | 'low' | 'medium' | 'high' | 'yolo'

export interface ComputerControlSettings {
  /** Master toggle -- off by default. Flipping this on the first time
   *  triggers the permission wizard (Screen Recording + Accessibility). */
  enabled: boolean
  /** First-run wizard completion state. `never` = not yet shown.
   *  `done` = user confirmed it's set up. Rewizard = ask again. */
  wizardState: 'never' | 'done' | 'rewizard'
  /** Per-app allowlist -- if non-empty, ONLY these bundle ids may be
   *  driven. Empty = allow any app not on the blocklist. */
  allowlist: string[]
  /** Per-app blocklist -- these bundle ids are ALWAYS refused. */
  blocklist: string[]
  /** Default cap on `computer_use.max_steps` when the caller doesn't
   *  specify one. */
  maxStepsDefault: number
  /** Whether to show live screenshots in the parent feed (thumbnail)
   *  vs. only in the activity panel. */
  showScreenshotsInline: boolean
}

/** Window appearance. `system` follows macOS (System Settings → Appearance);
 *  `dark` and `light` pin the app regardless of the OS. The main process
 *  mirrors this into `nativeTheme.themeSource` so the vibrancy material
 *  and `prefers-color-scheme` in the renderer agree. */
export type AppearanceTheme = 'system' | 'dark' | 'light'

export interface AppearanceSettings {
  theme: AppearanceTheme
}

/** The island, the notch-hugging mini view. Mirrors `IslandSettings` in main/settings.ts. */
export interface IslandSettings {
  enabled: boolean
  /** Override of the notch width in points; null measures nothing and uses the known 185. */
  notchWidth: number | null
}

export interface DesktopSettings {
  version: 1
  permissions: {
    autoApprove: PermissionTier
  }
  computer: ComputerControlSettings
  appearance: AppearanceSettings
  island: IslandSettings
}

/** Default blocklist for computer control -- shipped on day one.
 *  Password managers + banks + keychain. */
export const DEFAULT_COMPUTER_BLOCKLIST: string[] = [
  'com.agilebits.onepassword7',
  'com.agilebits.onepassword8',
  'com.apple.keychainaccess',
  'com.bitwarden.desktop',
  'com.lastpass.LastPass',
  'com.dashlane.mac',
]

export type AppInfo = {
  version: string
  electronVersion: string
  platform: NodeJS.Platform
  workspace: string
  harnessRoot: string
}

/** One pull request row for the ⌘K triage card (built in main via `gh`). */
export interface PalettePr {
  repo: string
  number: number
  title: string
  url: string
  author: string
  isDraft: boolean
  updatedAt: string
  additions?: number
  deletions?: number
  changedFiles?: number
  reviewDecision?: string
  /** success | failure | pending | none */
  checks: string
  /** Files whose paths look like prompt / skill / tool-description text. */
  promptFiles: string[]
  mergeable?: string
  labels: string[]
}

export interface PalettePrResult {
  ok: boolean
  scope: string
  prs: PalettePr[]
  error?: string
  latencyMs: number
}

export interface PaletteClipboard {
  text: string
  /** url | json | stack | path | code | text | empty */
  kind: string
  chars: number
  hasImage: boolean
}
