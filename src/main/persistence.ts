import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { Worker } from 'node:worker_threads'
import {
  externalizeEventMedia,
  externalizeSliceMedia,
  imageBlockUrl,
  inlineStoredImages,
  messagesWithMedia,
  toolCallWithMedia,
} from './mediaStore'
import { buildTurnLedger, type LedgerTurn } from '../shared/turnLedger.js'
import { stripAppshotBlocks } from '../shared/appshot.js'
import { readCompactionTelemetry } from './telemetryReader.js'
import {
  LazyObject,
  newestRows,
  readCompactions,
  readJsonl,
  readRawRecord,
  sanitizeForFsId,
  writeJsonFile,
  writeTextFile,
  type RawRecord,
} from './sessionRecord'
import { buildSessionExport, exportToolCall } from '../shared/sessionExport'

/**
 * Disk-backed session persistence. Lives under Electron's main process so
 * the renderer stays sandboxed. Sessions are stored one JSON file per id
 * in ~/.freyja/sessions/.
 *
 * NOTE: This is display-state persistence only -- we save the renderer's
 * SessionSlice so the UI can show the transcript after a restart. Full
 * transcript restoration (so follow-ups keep LLM context) is a follow-up;
 * the bridge currently starts a fresh LLM conversation when the user
 * returns to a persisted session.
 */

const SESSIONS_DIR = path.join(
  os.homedir(),
  '.freyja',
  'sessions',
)
const SESSION_INDEX_FILE = '_index.json'
let indexWriteQueue: Promise<unknown> = Promise.resolve()

function ensureDir(): void {
  if (!fs.existsSync(SESSIONS_DIR)) {
    fs.mkdirSync(SESSIONS_DIR, { recursive: true, mode: 0o700 })
  }
}

function sanitizeId(id: string): string {
  // Strip anything that isn't safe for a filename.
  return id.replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 160)
}

/** Legacy sanitizer that STRIPS invalid chars instead of replacing
 *  them with ``_``. Files written before the sanitizer switched to
 *  underscore-replacement use this scheme; the resolver falls back
 *  to it for backward compat.
 *
 *  Mirrors the (also-now-superseded) shape of
 *  ``bridge/transcript_persistence.py:_sanitize_session_id``. Saves and
 *  loads both go through ``resolveSessionPath``, so a legacy-named file
 *  keeps working under its old name. (A startup migration used to rename
 *  these files; it parsed every session file on each launch and was
 *  removed on 2026-11-30, when no legacy-named files were left.) */
function sanitizeIdLegacyStrip(id: string): string {
  return id.replace(/[^a-zA-Z0-9._-]/g, '').slice(0, 160)
}

/** Resolve a file path under SESSIONS_DIR with backward-compat: try
 *  the current sanitizer first, then the legacy strip-style
 *  sanitizer. Returns the first path that exists, or the modern path
 *  if neither exists (so callers can use it for error messages). */
function resolveSessionPath(id: string, suffix: string): string {
  const modern = path.join(SESSIONS_DIR, `${sanitizeId(id)}${suffix}`)
  if (fs.existsSync(modern)) return modern
  const legacy = path.join(SESSIONS_DIR, `${sanitizeIdLegacyStrip(id)}${suffix}`)
  if (fs.existsSync(legacy)) return legacy
  return modern
}

function sessionFile(id: string): string {
  return resolveSessionPath(id, '.json')
}

function sessionIndexFile(): string {
  return path.join(SESSIONS_DIR, SESSION_INDEX_FILE)
}

export interface PersistedSession {
  version: 1
  id: string
  title: string
  model: string
  workspace: string
  createdAt: number
  updatedAt: number
  messageCount: number
  totalInputTokens: number
  totalOutputTokens: number
  cacheReadTokens: number
  /** Cumulative USD spend for this session alone. Older files predate
   *  this field — loaders backfill it from `slice.usage.totalCost`,
   *  which was always persisted inside the slice. */
  totalCost?: number
  // Sub-agent lineage. Without these, the "swarm" panel in the
  // sidebar is empty after app restart: `childSessions` is derived
  // from `parentSessionId` on each row, and if we don't round-trip
  // that field the nesting disappears and nothing is clickable.
  parentSessionId?: string
  childSessionIds?: string[]
  task?: string
  agentType?: string
  completed?: boolean
  completedAt?: number
  success?: boolean
  /** Execution runtime: undefined or 'native' means Freyja's own loop;
   *  'claude_code_acp' / 'codex_app_server' delegate the agent loop to
   *  an external CLI subprocess. Persisted so resumed sessions go back
   *  to the same harness they started under. */
  runtime?: string
  /** Opaque session id assigned by the harness on session/new. When
   *  present on resume, the bridge tries session/load(id) before
   *  falling back to a fresh session/new + history replay. */
  harnessSessionId?: string
  /** Set by listSessions on a sub-agent saved before its parent's last
   *  reset (markBeforeParentReset); the renderer hides it. Never saved. */
  beforeParentReset?: boolean
  /** The full SessionSlice as a JSON-safe object. */
  slice: unknown
}

export type PersistedSessionMeta = Omit<PersistedSession, 'slice'>

interface PersistedSessionIndex {
  version: 1
  updatedAt: number
  sessions: PersistedSessionMeta[]
}

function toMeta(data: PersistedSession): PersistedSessionMeta {
  const { slice: _unused, ...meta } = data
  return meta
}

function sortSessions(rows: PersistedSessionMeta[]): PersistedSessionMeta[] {
  return rows.slice().sort((a, b) => b.updatedAt - a.updatedAt)
}

function dedupeSessions(rows: PersistedSessionMeta[]): PersistedSessionMeta[] {
  const seen = new Set<string>()
  const out: PersistedSessionMeta[] = []
  for (const row of rows) {
    if (!row?.id || seen.has(row.id)) continue
    seen.add(row.id)
    out.push(row)
  }
  return out
}

// Mtime-keyed cache for the parsed _index.json. The index can grow to
// 1-2MB on installs with many sessions, and listSessions runs in the
// hot path (renderer's 30s sidebar refresh poll + every focus event).
// Re-reading + JSON-parsing on every call is wasteful when the index
// hasn't changed. Cache invalidates the moment mtime advances.
let _indexCache: {
  mtimeMs: number
  rows: PersistedSessionMeta[]
} | null = null

function readIndexSync(): PersistedSessionMeta[] | null {
  ensureDir()
  const indexPath = sessionIndexFile()
  let stat: fs.Stats
  try {
    stat = fs.statSync(indexPath)
  } catch {
    return null
  }
  if (_indexCache && _indexCache.mtimeMs === stat.mtimeMs) {
    // Clone to avoid callers mutating cache state.
    return [..._indexCache.rows]
  }
  try {
    const raw = fs.readFileSync(indexPath, 'utf8')
    const parsed = JSON.parse(raw) as PersistedSessionIndex
    if (!parsed || parsed.version !== 1 || !Array.isArray(parsed.sessions)) {
      return null
    }
    const rows = sortSessions(dedupeSessions(parsed.sessions))
    _indexCache = { mtimeMs: stat.mtimeMs, rows }
    return [...rows]
  } catch {
    return null
  }
}

async function readIndexAsync(): Promise<PersistedSessionMeta[] | null> {
  ensureDir()
  const indexPath = sessionIndexFile()
  try {
    // Every session save upserts its row, and re-parsing a multi-MB index
    // for each one cost the main thread ~12 ms; reuse the parsed rows while
    // the file is the one we last read or wrote (another process writing it
    // moves the mtime and forces a fresh read).
    const stat = await fs.promises.stat(indexPath)
    if (_indexCache && _indexCache.mtimeMs === stat.mtimeMs) return [..._indexCache.rows]
    const raw = await fs.promises.readFile(indexPath, 'utf8')
    const parsed = JSON.parse(raw) as PersistedSessionIndex
    if (!parsed || parsed.version !== 1 || !Array.isArray(parsed.sessions)) {
      return null
    }
    const rows = sortSessions(dedupeSessions(parsed.sessions))
    _indexCache = { mtimeMs: stat.mtimeMs, rows }
    return [...rows]
  } catch {
    return null
  }
}

// ─── Off-thread JSON writes ──────────────────────────────────────────
//
// A long session's file is ~30 MB of JSON. Stringifying it here took the
// main process ~65–140 ms per save, and this thread also routes the
// window's input: each save froze typing for that long (measured live,
// ~120 ms). A worker stringifies and writes instead; this thread only
// structured-clones the value across (a few ms). One worker handles every
// write in the order it was asked for, so rapid saves of the same file can
// no longer finish out of order and leave an older save on disk.
//
// The session index is different: ~20 MB for 3,600 sessions, rewritten on
// every session save and every index save, and cloning it across cost this
// thread 16-20 ms each time. So the worker keeps its own copy of the rows,
// and this thread posts only the rows it does not hold, plus the order
// (writeIndexFile).
const WRITER_SOURCE = `
const { parentPort } = require('node:worker_threads')
const fs = require('node:fs')
let index = null // { filePath, rows: Map<id, row> }: the index rows last written
function indexValue(filePath, { version, updatedAt, reset, upsert, order }) {
  if (reset) {
    index = { filePath, rows: new Map(reset.map((r) => [r.id, r])) }
    return { version, updatedAt, sessions: reset }
  }
  if (!index || index.filePath !== filePath) throw new Error('index patch with no rows to patch')
  for (const r of upsert) index.rows.set(r.id, r)
  const sessions = order.map((rid) => index.rows.get(rid))
  if (sessions.some((r) => !r)) {
    index = null
    throw new Error('index patch names a row the writer does not hold')
  }
  index.rows = new Map(sessions.map((r) => [r.id, r]))
  return { version, updatedAt, sessions }
}
parentPort.on('message', ({ id, filePath, tmpPath, value, index: patch }) => {
  try {
    if (patch) value = indexValue(filePath, patch)
    const raw = JSON.stringify(value)
    fs.writeFileSync(tmpPath, raw, { encoding: 'utf8', mode: 0o600 })
    fs.renameSync(tmpPath, filePath)
    parentPort.postMessage({ id, bytes: Buffer.byteLength(raw, 'utf8') })
  } catch (err) {
    try { fs.rmSync(tmpPath, { force: true }) } catch {}
    parentPort.postMessage({ id, error: String((err && err.stack) || err) })
  }
})
`

interface WriteJob {
  resolve: (bytes: number) => void
  reject: (err: Error) => void
}

let writer: Worker | null = null
let writerFailed = false
let nextWriteId = 0
const pendingWrites = new Map<number, WriteJob>()
let drainWaiters: Array<() => void> = []

function settleWrite(id: number, outcome: { bytes?: number; error?: string }): void {
  const job = pendingWrites.get(id)
  if (!job) return
  pendingWrites.delete(id)
  if (outcome.error) job.reject(new Error(outcome.error))
  else job.resolve(outcome.bytes ?? 0)
  if (pendingWrites.size === 0) {
    const waiters = drainWaiters
    drainWaiters = []
    for (const done of waiters) done()
  }
}

function getWriter(): Worker | null {
  if (writer) return writer
  if (writerFailed) return null
  try {
    const w = new Worker(WRITER_SOURCE, { eval: true })
    // Never hold the process open by itself; quitting drains it explicitly
    // (flushPersistenceWrites).
    w.unref()
    w.on('message', (msg: { id: number; bytes?: number; error?: string }) => settleWrite(msg.id, msg))
    const fail = (err: unknown) => {
      writerFailed = true
      writer = null
      const error = err instanceof Error ? err : new Error(String(err))
      for (const id of [...pendingWrites.keys()]) settleWrite(id, { error: error.message })
    }
    w.on('error', fail)
    w.on('exit', (code) => {
      if (writer === w) fail(new Error(`persistence writer exited (${code})`))
    })
    writer = w
    return w
  } catch {
    writerFailed = true
    return null
  }
}

function tmpPathFor(filePath: string): string {
  return `${filePath}.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}.tmp`
}

async function writeJsonAtomicHere(filePath: string, value: unknown): Promise<number> {
  const raw = JSON.stringify(value)
  const bytes = Buffer.byteLength(raw, 'utf8')
  const tmp = tmpPathFor(filePath)
  // Sessions hold every transcript: owner-only (security review K8).
  await fs.promises.writeFile(tmp, raw, { encoding: 'utf8', mode: 0o600 })
  await fs.promises.rename(tmp, filePath)
  return bytes
}

function postToWriter(w: Worker, message: Record<string, unknown>): Promise<number> {
  const id = ++nextWriteId
  const done = new Promise<number>((resolve, reject) => pendingWrites.set(id, { resolve, reject }))
  try {
    w.postMessage({ id, ...message })
  } catch (err) {
    settleWrite(id, { error: String(err) })
  }
  return done
}

async function writeJsonAtomic(filePath: string, value: unknown): Promise<number> {
  ensureDir()
  const w = getWriter()
  if (!w) return writeJsonAtomicHere(filePath, value)
  const id = ++nextWriteId
  const done = new Promise<number>((resolve, reject) => pendingWrites.set(id, { resolve, reject }))
  try {
    w.postMessage({ id, filePath, tmpPath: tmpPathFor(filePath), value })
  } catch (err) {
    // Not cloneable (shouldn't happen for JSON data): write it here.
    settleWrite(id, { bytes: 0 })
    void done
    return writeJsonAtomicHere(filePath, value)
  }
  try {
    return await done
  } catch (err) {
    // The worker died mid-write: this write still has to land.
    if (writerFailed) return writeJsonAtomicHere(filePath, value)
    throw err
  }
}

/** Resolve once every queued off-thread write has landed, or after
 *  `timeoutMs`. Called on quit so the last saves aren't cut off. */
export function flushPersistenceWrites(timeoutMs = 3000): Promise<void> {
  if (pendingWrites.size === 0) return Promise.resolve()
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, timeoutMs)
    drainWaiters.push(() => {
      clearTimeout(timer)
      resolve()
    })
  })
}

export function hasPendingPersistenceWrites(): boolean {
  return pendingWrites.size > 0
}

// The row objects the writer worker holds for the index, or null when it
// holds none it can be trusted with (none written yet, or the last write
// failed). Rows are compared by identity: a row taken from _indexCache is
// the object last written, and code here never changes a cached row in
// place (listSessions copies a row it changes). Keep it that way, or the
// worker's copy goes stale.
let writerIndexRows: Set<PersistedSessionMeta> | null = null

async function writeIndexFile(
  indexPath: string,
  sessions: PersistedSessionMeta[],
  updatedAt: number,
): Promise<number> {
  ensureDir()
  const whole = (): PersistedSessionIndex => ({ version: 1, updatedAt, sessions })
  const w = getWriter()
  if (!w) return writeJsonAtomicHere(indexPath, whole())
  const send = (index: Record<string, unknown>) =>
    postToWriter(w, { filePath: indexPath, tmpPath: tmpPathFor(indexPath), index })
  const reset = { version: 1, updatedAt, reset: sessions }
  const held = writerIndexRows
  writerIndexRows = null // until this write lands
  try {
    let bytes: number
    if (!held) bytes = await send(reset)
    else {
      const order = sessions.map((r) => r.id)
      try {
        bytes = await send({ version: 1, updatedAt, order, upsert: sessions.filter((r) => !held.has(r)) })
      } catch (err) {
        if (writerFailed) throw err
        bytes = await send(reset) // the worker's copy was out of step: send every row
      }
    }
    writerIndexRows = new Set(sessions)
    return bytes
  } catch (err) {
    // The worker died mid-write: this write still has to land.
    if (writerFailed) return writeJsonAtomicHere(indexPath, whole())
    throw err
  }
}

async function writeIndexUnlocked(rows: PersistedSessionMeta[]): Promise<number> {
  const sessions = sortSessions(dedupeSessions(rows))
  const indexPath = sessionIndexFile()
  const bytes = await writeIndexFile(indexPath, sessions, Date.now())
  // Keep the parsed rows for the next upsert (see readIndexAsync).
  try {
    const stat = await fs.promises.stat(indexPath)
    _indexCache = { mtimeMs: stat.mtimeMs, rows: sessions }
  } catch {
    _indexCache = null
  }
  return bytes
}

function enqueueIndexWrite<T>(work: () => Promise<T>): Promise<T> {
  const next = indexWriteQueue.then(work, work)
  indexWriteQueue = next.catch(() => {})
  return next
}

export function sessionsDirectory(): string {
  ensureDir()
  return SESSIONS_DIR
}

// Ids whose backing file has been seen on disk. A row only needs
// checking once per process; the set keeps the sweep below O(new rows)
// rather than two stat() calls per row per 30s poll.
const _verifiedRowIds = new Set<string>()
const GHOST_ROW_GRACE_MS = 60_000

/** Drop index rows that nothing on disk backs any more. A root session
 *  row whose ``<id>.json`` AND ``<id>.transcript.json`` are both gone
 *  can only ever produce a "Session not found" toast — it is a ghost
 *  left behind when files were removed out from under a running
 *  renderer (which rewrites the whole index from memory). Sub-agent
 *  rows are left alone: their index metadata (task, outcome) is still
 *  meaningful under the parent even without a file. Rows touched in
 *  the last minute are skipped so a session mid-first-save isn't
 *  mistaken for a ghost. */
function pruneGhostRows(rows: PersistedSessionMeta[]): PersistedSessionMeta[] {
  const now = Date.now()
  let dropped = 0
  const kept = rows.filter((row) => {
    if (!row?.id || _verifiedRowIds.has(row.id)) return true
    if (row.parentSessionId) return true
    if (typeof row.updatedAt === 'number' && now - row.updatedAt < GHOST_ROW_GRACE_MS) {
      return true
    }
    if (
      fs.existsSync(sessionFile(row.id)) ||
      fs.existsSync(resolveSessionPath(row.id, '.transcript.json'))
    ) {
      _verifiedRowIds.add(row.id)
      return true
    }
    dropped += 1
    return false
  })
  if (dropped > 0) {
    console.log(`[persistence] dropped ${dropped} ghost session row(s) with no file on disk`)
    enqueueIndexWrite(async () => {
      const indexed = (await readIndexAsync()) ?? []
      const keep = new Set(kept.map((r) => r.id))
      return writeIndexUnlocked(indexed.filter((row) => keep.has(row.id) || !!row.parentSessionId))
    }).catch((err) => {
      console.error('[persistence] failed to write index after ghost sweep:', err)
    })
  }
  return kept
}

export function listSessions(): PersistedSessionMeta[] {
  ensureDir()
  let rows: PersistedSessionMeta[]
  const indexed = readIndexSync()
  if (indexed) {
    rows = pruneGhostRows([...indexed])
  } else {
    rows = []
    let files: string[] = []
    try {
      files = fs.readdirSync(SESSIONS_DIR)
    } catch {
      return rows
    }
    for (const f of files) {
      if (!f.endsWith('.json')) continue
      if (f === SESSION_INDEX_FILE || f.endsWith('.transcript.json')) continue
      try {
        const raw = fs.readFileSync(path.join(SESSIONS_DIR, f), 'utf8')
        const parsed = JSON.parse(raw) as PersistedSession
        if (!parsed || parsed.version !== 1) continue
        if (parsed.totalCost == null) {
          const sliceCost = (parsed.slice as { usage?: { totalCost?: number } } | undefined)
            ?.usage?.totalCost
          if (typeof sliceCost === 'number') parsed.totalCost = sliceCost
        }
        // Return only the metadata fields (not the heavy slice)
        rows.push(toMeta(parsed))
      } catch {
        // Corrupt file -- skip silently; user can manually clean up.
      }
    }
  }

  // Mirror gateway-created sessions (Slack, etc.) — sessions whose
  // transcripts live in ~/.freyja/sessions/<id>.transcript.json but
  // that don't have a renderer-owned slice. Synthesize a stub
  // PersistedSessionMeta so the sidebar shows them with their
  // canonical `freyja:slack:*` id. Click-through still works since
  // the bridge will rehydrate from the transcript when the renderer
  // attaches to that id.
  rows = [...rows, ...mirrorGatewaySessions(new Set(rows.map((r) => r.id)))]

  return sortSessions(dedupeSessions(markBeforeParentReset(withoutHiddenSessions(rows))))
}

/** Sub-agents saved at or before their parent's last reset (Slack's
 *  /reset, or new_session under a loaded id) belong to the conversation
 *  the reset set aside: the bridge no longer counts them as the fresh
 *  one's children (transcript_persistence.predates_reset), but the sidebar
 *  nested them under it by parentSessionId. Marked, so the renderer hides
 *  them; every file stays. The reset's time is the stamp in the names the
 *  bridge gives the parent's transcript and inbox, or its marker
 *  (reset_at); a sub-agent's save is the last write of its sidecar or
 *  transcript. */
function markBeforeParentReset(rows: PersistedSessionMeta[]): PersistedSessionMeta[] {
  if (!rows.some((row) => row.parentSessionId)) return rows
  const stamps = new Map<string, number>()
  let files: string[] = []
  try {
    files = fs.readdirSync(SESSIONS_DIR)
  } catch {
    return rows
  }
  for (const f of files) {
    const at = f.lastIndexOf('.reset-')
    const stamp = f.slice(at + '.reset-'.length)
    if (at < 0 || !/^\d+$/.test(stamp)) continue
    const head = f.slice(0, at)
    stamps.set(head, Math.max(stamps.get(head) ?? 0, Number(stamp)))
  }
  if (stamps.size === 0) return rows
  return rows.map((row) => {
    if (!row.parentSessionId) return row
    const stem = sanitizeId(row.parentSessionId)
    const reset = Math.max(
      ...[`${stem}.transcript.json`, `${stem}.inbox.json`, stem].map((head) => stamps.get(head) ?? 0),
    )
    if (!reset) return row
    let saved = 0
    for (const suffix of ['.subagent.json', '.transcript.json']) {
      try {
        saved = Math.max(saved, fs.statSync(resolveSessionPath(row.id, suffix)).mtimeMs)
      } catch {
        // Not saved under this name.
      }
    }
    return saved > 0 && saved <= reset ? { ...row, beforeParentReset: true } : row
  })
}

const HIDDEN_SESSIONS_FILE = '_hidden.json'

/** Slack sessions deleted in the app, with when each was hidden (ms). The
 *  gateway runs their threads and saves their files, so every file stays:
 *  deleting one removed its transcript under the running gateway. The list
 *  leaves a hidden session out, with its sub-agents, until its thread has a
 *  turn after that (its transcript is saved again). */
function readHiddenSessions(): Record<string, number> {
  try {
    const parsed = JSON.parse(fs.readFileSync(path.join(SESSIONS_DIR, HIDDEN_SESSIONS_FILE), 'utf8'))
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
  } catch {
    return {}
  }
}

export function hideSession(id: string): void {
  ensureDir()
  writeJsonFile(path.join(SESSIONS_DIR, HIDDEN_SESSIONS_FILE), {
    ...readHiddenSessions(),
    [id]: Date.now(),
  })
}

function withoutHiddenSessions(rows: PersistedSessionMeta[]): PersistedSessionMeta[] {
  const hiddenAt = readHiddenSessions()
  const hidden = new Set(
    Object.keys(hiddenAt).filter((id) => {
      try {
        return fs.statSync(resolveSessionPath(id, '.transcript.json')).mtimeMs <= hiddenAt[id]
      } catch {
        return true
      }
    }),
  )
  if (hidden.size === 0) return rows
  const parentOf = new Map(rows.map((row) => [row.id, row.parentSessionId]))
  const isHidden = (id: string | undefined): boolean => {
    for (let depth = 0; id && depth < 32; depth += 1, id = parentOf.get(id)) {
      if (hidden.has(id)) return true
    }
    return false
  }
  return rows.filter((row) => !isHidden(row.id))
}

// Per-file mtime cache for parsed gateway-transcript metadata. The
// renderer's session-list refresh runs every 30s + on every window
// focus. Without this cache, each call read+parsed every
// ``.transcript.json`` file in ~/.freyja/sessions/ — and a single
// install can hit 50MB+ desktop transcripts. The fast-path filename
// filter (only files starting with ``freyja``) plus per-file mtime
// caching makes repeat polls O(stat()) instead of O(parse all).
const _gatewayMirrorCache = new Map<
  string,
  { mtimeMs: number; meta: PersistedSessionMeta | null }
>()

/** Scan for bridge-owned transcripts that don't have a renderer-owned
 *  slice, and produce stub meta entries so the gateway-created
 *  sessions show up in the sidebar. */
function mirrorGatewaySessions(known: Set<string>): PersistedSessionMeta[] {
  const out: PersistedSessionMeta[] = []
  let files: string[] = []
  try {
    files = fs.readdirSync(SESSIONS_DIR)
  } catch {
    return out
  }
  const seenPaths = new Set<string>()
  for (const f of files) {
    if (!f.endsWith('.transcript.json')) continue
    // Two file-name patterns surface gateway-owned sessions:
    //   · ``freyja_*.transcript.json`` — gateway ROOT sessions (Slack DMs,
    //     channel threads, etc.). The session id sanitizes to a leading
    //     ``freyja`` prefix.
    //   · ``sub_*.transcript.json`` — SUB-AGENTS. Their id is opaque
    //     (``sub_<hex>_<n>``) so we can't filter by name alone — we
    //     have to parse the transcript and check whether the parent
    //     session is gateway-owned (parent id starts with ``freyja:``).
    //
    // Desktop sub-agents share the ``sub_*`` filename pattern, so the
    // parent-id check is what distinguishes the two. Caching by mtime
    // means we only pay the parse cost on first sight + on transcript
    // updates — repeat polls stay O(stat).
    if (!f.startsWith('freyja') && !f.startsWith('sub_')) continue
    const fullPath = path.join(SESSIONS_DIR, f)
    seenPaths.add(fullPath)
    let stat: fs.Stats | null = null
    try {
      stat = fs.statSync(fullPath)
    } catch {
      continue
    }
    const mtimeMs = stat.mtimeMs
    const cached = _gatewayMirrorCache.get(fullPath)
    if (cached && cached.mtimeMs === mtimeMs) {
      if (cached.meta && !known.has(cached.meta.id)) {
        out.push(cached.meta)
      }
      continue
    }
    let parsed: any = null
    try {
      const raw = fs.readFileSync(fullPath, 'utf8')
      parsed = JSON.parse(raw)
    } catch {
      _gatewayMirrorCache.set(fullPath, { mtimeMs, meta: null })
      continue
    }
    const sessionId: string | undefined = parsed?.session_id
    if (!sessionId) {
      _gatewayMirrorCache.set(fullPath, { mtimeMs, meta: null })
      continue
    }
    const isGatewayRoot = sessionId.startsWith('freyja:')
    const parentSessionId: string | undefined =
      parsed?.metadata?.parent_session_id ?? parsed?.parent_session_id
    const isGatewaySubAgent =
      sessionId.startsWith('sub_') &&
      typeof parentSessionId === 'string' &&
      parentSessionId.startsWith('freyja:')
    if (!isGatewayRoot && !isGatewaySubAgent) {
      // Not a gateway-owned session — cache the negative so we don't
      // re-parse this transcript on every poll. Desktop sub-agents
      // dominate the ``sub_*`` population, so this matters.
      _gatewayMirrorCache.set(fullPath, { mtimeMs, meta: null })
      continue
    }
    if (isGatewayRoot && !parsed?.transcript?.entries?.length) {
      // A Slack thread with nothing in it yet: the gateway saves a mode or
      // model set before its first message as metadata alone, so a
      // restart keeps it. Listed, it was an empty session in the sidebar.
      _gatewayMirrorCache.set(fullPath, { mtimeMs, meta: null })
      continue
    }
    const messageCount = Array.isArray(parsed?.transcript?.entries)
      ? parsed.transcript.entries.filter((e: any) => e?.message).length
      : 0
    const title = isGatewayRoot
      ? sessionId.replace(/^freyja:/, '')
      : (parsed?.metadata?.subagent_label || 'Sub-agent')
    const meta: PersistedSessionMeta = {
      version: 1,
      id: sessionId,
      title,
      model: parsed?.metadata?.model_id ?? '',
      workspace: parsed?.metadata?.workspace ?? '',
      createdAt: stat?.birthtimeMs ?? stat?.mtimeMs ?? Date.now(),
      updatedAt: stat?.mtimeMs ?? Date.now(),
      messageCount,
      totalInputTokens: 0,
      totalOutputTokens: 0,
      cacheReadTokens: 0,
      task: isGatewayRoot
        ? '(gateway-mirrored — read-only mirror of an external chat)'
        : (parsed?.metadata?.subagent_label || ''),
      agentType: isGatewayRoot
        ? 'gateway-slack'
        : (parsed?.metadata?.agent_type || 'gateway-subagent'),
      // Parent linkage — drives sidebar nesting under the originating
      // Slack thread. Only set for sub-agents; root sessions have no
      // parent by construction.
      ...(isGatewaySubAgent ? { parentSessionId } : {}),
    }
    _gatewayMirrorCache.set(fullPath, { mtimeMs, meta })
    if (!known.has(sessionId)) out.push(meta)
  }
  // Evict stale cache entries for deleted files.
  for (const cachedPath of [..._gatewayMirrorCache.keys()]) {
    if (!seenPaths.has(cachedPath)) _gatewayMirrorCache.delete(cachedPath)
  }
  return out
}

export function loadSession(id: string): PersistedSession | null {
  ensureDir()
  try {
    const raw = fs.readFileSync(sessionFile(id), 'utf8')
    const parsed = JSON.parse(raw) as PersistedSession
    if (!parsed || parsed.version !== 1) return null
    if (parsed.totalCost == null) {
      const sliceCost = (parsed.slice as { usage?: { totalCost?: number } } | undefined)
        ?.usage?.totalCost
      if (typeof sliceCost === 'number') parsed.totalCost = sliceCost
    }
    if (parsed.agentType === 'gateway-slack') addJournalKanbanCards(id, parsed)
    // Sessions saved before 2026-12-28 hold their images inline.
    externalizeSliceMedia(parsed.slice)
    return parsed
  } catch {
    // Fall back to synthesizing a read-only PersistedSession from the
    // gateway-owned ``.transcript.json`` file. Gateway sessions
    // (Slack DMs, etc.) never get a renderer-owned slice on disk
    // because they're persisted by the daemon, not by the desktop
    // runner; without this fallback every click on a gateway-mirrored
    // sidebar row would fire a "Session not found" toast even though
    // the conversation exists on disk.
    return synthesizeSessionFromTranscript(id)
  }
}

const EVENTS_CHUNK_BYTES = 4 * 1024 * 1024
/** More than this since the last save is not a turn the window missed. */
const MAX_MISSED_EVENTS_BYTES = 128 * 1024 * 1024

/**
 * The events in a session's `.events.jsonl` that its saved slice does not
 * hold: those numbered after the slice's `lastEventSeq`. The bridge writes
 * every event there, so when the window crashed, reloaded or closed during a
 * turn, the rest of that turn is here. Reads back from the end of the file
 * and stops at the first event the slice has, so a session that missed
 * nothing costs one small read.
 */
export function missedSessionEvents(id: string, slice: unknown): Array<Record<string, unknown>> {
  const since = (slice as { lastEventSeq?: unknown } | undefined)?.lastEventSeq
  if (typeof since !== 'number') return []
  const missed: Array<Record<string, unknown>> = []
  let fd: number | null = null
  try {
    fd = fs.openSync(resolveSessionPath(id, '.events.jsonl'), 'r')
    let end = fs.fstatSync(fd).size
    const oldest = Math.max(0, end - MAX_MISSED_EVENTS_BYTES)
    // Bytes of a line whose start is in the chunk before.
    let rest: Buffer = Buffer.alloc(0)
    while (end > 0) {
      if (end <= oldest) return []
      const start = Math.max(0, end - EVENTS_CHUNK_BYTES)
      const chunk = Buffer.alloc(end - start)
      fs.readSync(fd, chunk, 0, chunk.length, start)
      const bytes = Buffer.concat([chunk, rest])
      end = start
      const firstLine = start === 0 ? 0 : bytes.indexOf(10) + 1
      if (start > 0 && firstLine === 0) {
        rest = bytes
        continue
      }
      rest = bytes.subarray(0, firstLine)
      const lines = bytes.subarray(firstLine).toString('utf8').split('\n')
      for (let i = lines.length - 1; i >= 0; i--) {
        if (!lines[i].trim()) continue
        let event: Record<string, unknown>
        try {
          event = JSON.parse(lines[i])
        } catch {
          continue // cut off by a kill mid-write
        }
        if (typeof event._seq !== 'number') continue
        if (event._seq <= since) return missed.reverse()
        event.receivedAt = event._t
        externalizeEventMedia(event)
        missed.push(event)
      }
    }
    return missed.reverse()
  } catch {
    return []
  } finally {
    if (fd !== null) fs.closeSync(fd)
  }
}

/** Build a minimal read-only PersistedSession from a gateway-owned
 *  transcript file. Used when the renderer asks for a session that
 *  only exists as ``<id>.transcript.json`` (no slice). Populates the
 *  fields the conversation view needs — user + assistant text turns,
 *  basic token totals, model/reasoning/strategy from transcript
 *  metadata. Kanban cards come from the session's kanban journal.
 *  Tool calls, sub-agents etc. are left empty (transcripts don't break
 *  them out and they're not meaningful for an external chat). */
/** Openings of the bridge's synthetic wake prompts (freyja_bridge.py
 *  TALK_WAKE_PROMPT / MEMO_WAKE_PROMPT / INBOX_WAKE_PROMPT). */
const SYNTHETIC_WAKE_PREFIXES = [
  '[system] One or more inter-agent messages were just delivered',
  '[system] Background sub-agent work you dispatched just finished',
  '[system] New items arrived in your inbox while you were idle',
]

function synthesizeSessionFromTranscript(id: string): PersistedSession | null {
  const transcriptPath = resolveSessionPath(id, '.transcript.json')
  let raw: string
  try {
    raw = fs.readFileSync(transcriptPath, 'utf8')
  } catch {
    return null
  }
  let parsed: any
  try {
    parsed = JSON.parse(raw)
  } catch {
    return null
  }
  const entries: any[] = Array.isArray(parsed?.transcript?.entries)
    ? parsed.transcript.entries
    : []
  let stat: fs.Stats | null = null
  try {
    stat = fs.statSync(transcriptPath)
  } catch { /* ignore */ }

  const messages: any[] = []
  let totalInput = 0, totalOutput = 0, totalCacheR = 0, totalCacheW = 0
  let attachmentSeq = 0
  // Stamp (ms) of the last entry holding a message, shown or not.
  let prevMs = -Infinity
  for (const e of entries) {
    // Compaction entries carry no `message` (it's null) — they hold the
    // summary the compactor wrote. Reconstruct them as an expandable inline
    // compaction part so the event is visible AND its full call output
    // survives a quit/rebuild/reopen, instead of silently vanishing.
    if (e?.is_compaction && typeof e?.compaction_summary === 'string') {
      messages.push({
        id: e.id || String(messages.length),
        role: 'assistant',
        parts: [
          {
            type: 'system',
            systemSubtype: 'compaction_complete',
            text: 'Context compacted',
            systemSummaryText: e.compaction_summary,
          },
        ],
        createdAt: Math.floor((e.timestamp ?? 0) * 1000),
      })
      continue
    }
    // What a compaction carried over, written by the runtime for the model.
    if (e?.is_note) continue
    const msg = e?.message
    // Branch, pin and delete resolve a message to the first entry stamped
    // at or after its createdAt. A turn queued behind another appends its
    // user entry in the same ms as that turn's last entry, so the ms floor
    // can fall at or before that entry: then it is shown between the two.
    const ms = (e?.timestamp ?? 0) * 1000
    const createdAt = Math.floor(ms) > prevMs ? Math.floor(ms) : (prevMs + ms) / 2
    if (msg) prevMs = ms
    if (!msg || (msg.role !== 'user' && msg.role !== 'assistant')) continue
    const parts: any[] = []
    // MessageAttachmentRef entries for inline image blocks (e.g. Slack
    // user-uploaded images). The bridge normalizes anthropic-style
    // image content into a flat {type, source_type, media_type, data}
    // shape — we read directly from that and synthesize data URLs
    // so the desktop conversation renderer can paint them inline.
    const attachments: any[] = []
    if (typeof msg.content === 'string') {
      parts.push({ type: 'text', text: msg.content })
    } else if (Array.isArray(msg.content)) {
      for (const block of msg.content) {
        if (typeof block === 'string') {
          parts.push({ type: 'text', text: block })
        } else if (block?.type === 'text' && typeof block?.text === 'string') {
          parts.push({ type: 'text', text: block.text })
        } else if (block?.type === 'image') {
          // Slack uploads land here. Extract base64 data + mime and
          // emit a MessageAttachmentRef. The renderer's conversation
          // pane reads `message.attachments[]` and renders preview
          // chips next to the message body.
          const mime = String(block.media_type || 'image/png')
          const image = imageBlockUrl(block, mime)
          if (image) {
            attachments.push({
              id: `attach-${e.id || ''}-${attachmentSeq++}`,
              type: 'image',
              previewUrl: image.url,
              mimeType: mime,
              sizeBytes: image.byteSize,
            })
          }
        } else if (block?.type === 'tool_use') {
          parts.push({
            type: 'text',
            text: `[tool_use: ${block?.name || 'unknown'}]`,
          })
        } else if (block?.type === 'tool_result') {
          const txt = typeof block?.content === 'string'
            ? block.content
            : '[tool_result]'
          parts.push({ type: 'text', text: txt })
        }
      }
    }
    if (Array.isArray(msg.thinking_blocks)) {
      for (const tb of msg.thinking_blocks) {
        if (typeof tb?.thinking === 'string') {
          parts.unshift({ type: 'thinking', text: tb.thinking })
        }
      }
    }
    // Runtime framing the bridge wraps around operator text (a stop
    // notice, the mid-turn follow-up header) is for the model, not the
    // transcript view. An <appshot> block is the captured window's text, which
    // can run to tens of thousands of characters, so it shows as a one-line
    // placeholder: the picture is already an attachment.
    if (msg.role === 'user') {
      for (let i = parts.length - 1; i >= 0; i--) {
        const p = parts[i]
        if (p.type !== 'text' || typeof p.text !== 'string') continue
        const stripped = stripAppshotBlocks(
          p.text.replace(/<system-reminder>[\s\S]*?<\/system-reminder>\s*/g, ''),
        )
        if (stripped.trim()) p.text = stripped
        else if (stripped !== p.text) parts.splice(i, 1)
      }
    }
    if (parts.length === 0 && attachments.length === 0) continue
    // Wake turns (a sub-agent memo or an agent message arrived while the
    // session sat idle) open with a synthetic "[system] …" prompt the
    // bridge writes as the user turn. Nobody typed it — don't render it
    // as the operator speaking.
    if (
      msg.role === 'user' &&
      attachments.length === 0 &&
      parts.length === 1 &&
      parts[0].type === 'text' &&
      typeof parts[0].text === 'string' &&
      SYNTHETIC_WAKE_PREFIXES.some((p) => parts[0].text.startsWith(p))
    ) {
      continue
    }
    totalInput += msg.input_tokens ?? 0
    totalOutput += msg.output_tokens ?? 0
    totalCacheR += msg.cache_read_tokens ?? 0
    totalCacheW += msg.cache_write_tokens ?? 0
    messages.push({
      id: e.id || String(messages.length),
      role: msg.role,
      parts,
      createdAt,
      ...(attachments.length > 0 ? { attachments } : {}),
    })
  }

  // Read the gateway daemon's per-session events JSONL, if it exists.
  // The daemon emits one line per event (text_delta, tool_use,
  // tool_result, log, system_event, etc.) — same shape as the
  // desktop bridge's stdout stream. We map them into the slice's
  // systemEvents (for the activity panel) and use them to enrich
  // ToolCallRecord entries when the transcript itself doesn't break
  // tool calls out as first-class records.
  const eventsPath = resolveSessionPath(id, '.events.jsonl')
  const gatewayEvents: any[] = []
  let eventsWrittenAt = 0
  try {
    const raw = fs.readFileSync(eventsPath, 'utf8')
    eventsWrittenAt = fs.statSync(eventsPath).mtimeMs
    for (const line of raw.split('\n')) {
      const trimmed = line.trim()
      if (!trimmed) continue
      try {
        gatewayEvents.push(JSON.parse(trimmed))
      } catch {
        // Skip corrupt lines — the daemon may have died mid-write.
      }
    }
  } catch {
    // No events file (older session, file purged) — fall through with
    // an empty events array; the transcript still drives the slice.
  }

  // Project events → systemEvents records the desktop activity panel
  // understands. We surface log + system_event + error events as
  // narrator lines; skip the high-volume stream events (text_delta,
  // thinking_delta) because they're already captured in messages
  // and would flood the activity feed. Keep a rolling window of the
  // newest so the JSON payload sent to the renderer stays manageable.
  const systemEvents: Array<{
    id: string
    subtype: string
    message: string
    at: number
    details?: Record<string, unknown>
  }> = []
  const SYSTEM_EVENT_CAP = 200
  let systemEventSeq = 0
  // When each line happened. The gateway stamps each line in ms
  // (_append_session_event_jsonl) since 2026-09-21, and some events carry
  // their own `at`. A line with neither, from an older file, takes the time
  // of the line before it, or else of the line after it (the file is in
  // the order things happened); in a file with no time at all, the time
  // the file was last written. Never the time it was loaded: that put every
  // such line after the newest message.
  const lineTimes = gatewayEvents.map((ev): number | undefined => {
    const t = Number(ev?._t ?? ev?.at)
    return Number.isFinite(t) && t > 0 ? t : undefined
  })
  let near: number | undefined
  for (let i = 0; i < lineTimes.length; i++) lineTimes[i] = near = lineTimes[i] ?? near
  near = undefined
  for (let i = lineTimes.length - 1; i >= 0; i--) lineTimes[i] = near = lineTimes[i] ?? near
  for (const [i, ev] of gatewayEvents.entries()) {
    if (!ev || typeof ev !== 'object') continue
    const t = String(ev.type || '')
    let subtype = ''
    let message = ''
    let details: Record<string, unknown> | undefined
    if (t === 'log') {
      subtype = `log.${ev.level || 'info'}`
      message = String(ev.message || '')
    } else if (t === 'error') {
      subtype = 'error'
      message = String(ev.message || 'error')
      details = { recoverable: !!ev.recoverable }
    } else if (t === 'system_event') {
      subtype = String(ev.subtype || 'system')
      message = String(ev.message || subtype)
      if (ev.details && typeof ev.details === 'object') {
        details = ev.details as Record<string, unknown>
      }
    } else if (t === 'llm_call_metric') {
      subtype = 'llm.metric'
      const model = String(ev.model || '')
      const stop = String(ev.stopReason || '')
      const dur = ev.durationMs
      message = `${model} · ${dur}ms · stop=${stop}`
      details = ev as Record<string, unknown>
    } else {
      continue
    }
    systemEvents.push({
      id: `gw-${systemEventSeq++}`,
      subtype,
      message,
      at: lineTimes[i] ?? eventsWrittenAt,
      ...(details ? { details } : {}),
    })
  }
  systemEvents.splice(0, Math.max(0, systemEvents.length - SYSTEM_EVENT_CAP))

  // Build a slice containing ALL fields required by SessionSlice
  // (see ``src/renderer/state/store.ts:73``). Missing required fields
  // cause the renderer's setActive to silently drop the click — the
  // conversation pane stays on whatever it was showing.
  const modelId = parsed?.metadata?.model_id || 'claude-sonnet-5-5'
  const reasoning = parsed?.metadata?.reasoning_level || 'auto'
  const strategy = parsed?.metadata?.coordination_strategy || 'bus'
  const slice = {
    messages,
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
      currentContextTokens: totalInput,
      totalInputTokens: totalInput,
      totalOutputTokens: totalOutput,
      totalCacheReadTokens: totalCacheR,
      totalCacheWriteTokens: totalCacheW,
      totalCost: 0,
      lastTurnInputTokens: 0,
      lastTurnOutputTokens: 0,
      contextWindow: 200_000,
    },
    systemEvents,
    kanbanCards: kanbanCardsFromJournal(id),
    busMessages: [],
    inboxEvents: [],
    artifacts: [],
    widgets: {},
    autoDispatchEnabled: false,
    model: modelId,
    reasoningLevel: reasoning,
    coordinationStrategy: strategy,
  }

  return {
    version: 1,
    id,
    title: id.replace(/^freyja:/, ''),
    model: modelId,
    workspace: parsed?.metadata?.workspace ?? '',
    createdAt: (parsed?.created_at ?? 0) * 1000 || stat?.birthtimeMs || Date.now(),
    updatedAt: (parsed?.last_activity ?? 0) * 1000 || stat?.mtimeMs || Date.now(),
    messageCount: messages.length,
    totalInputTokens: totalInput,
    totalOutputTokens: totalOutput,
    cacheReadTokens: totalCacheR,
    agentType: 'gateway-slack',
    slice,
  }
}

/** The cards a session's kanban journal rebuilds, keyed by id, as the
 *  bridge's `SessionKanbanBoard.replay_events` rebuilds them. That
 *  replay fills a desktop session's cards on restore (`kanban_replay`);
 *  a gateway session's board lives in the gateway, so the app reads
 *  its journal here. Each create or update row holds the whole card. */
function kanbanCardsFromJournal(id: string): Record<string, Record<string, unknown>> {
  const cards: Record<string, Record<string, any>> = {}
  let raw: string
  try {
    // bridge/kanban_journal.py strips invalid characters from the id;
    // resolveSessionPath falls back to that name.
    raw = fs.readFileSync(resolveSessionPath(id, '.kanban.jsonl'), 'utf8')
  } catch {
    return cards
  }
  const ids = (list: unknown, add: string) => [
    ...new Set([...(Array.isArray(list) ? list : []), add]),
  ]
  // Stamps a card with a link or unblock row's time (never back) and
  // adds the event the live write added, at that time. A card that
  // already has that event (the rows came twice) gets none, as the
  // bridge's replay run twice on one board adds none.
  const addRowEvent = (cardId: string, kind: string, message: string, row: any) => {
    const card = cards[cardId]
    if (!card) return
    const at = typeof row.ts === 'number' ? row.ts : undefined
    const actor = typeof row.actor === 'string' ? row.actor : ''
    const events = Array.isArray(card.events) ? card.events : []
    // The bridge keeps a card's last 30 events (DEFAULT_HISTORY_TAIL).
    const event = { kind, actor, message, timestamp: at ?? Date.now(), details: {} }
    const seen = events.some((e: any) => e?.kind === kind && e?.actor === actor && e?.message === message && e?.timestamp === event.timestamp)
    if (!seen) cards[cardId] = { ...card, events: [...events, event].slice(-30), eventCount: (Number(card.eventCount) || events.length) + 1 }
    if (at !== undefined && card.updatedAt < at) cards[cardId].updatedAt = at
  }
  let missionRoot = ''
  for (const line of raw.split('\n')) {
    let row: any
    try {
      row = JSON.parse(line)
    } catch {
      continue
    }
    const taskId = typeof row?.task?.id === 'string' ? row.task.id : ''
    // An update row holds the whole card too, so a card whose create row
    // was lost is rebuilt from its first.
    if ((row?.kind === 'create' || row?.kind === 'update') && taskId && !cards[taskId]) {
      cards[taskId] = row.task
      if (!missionRoot && row.task.metadata?.role === 'mission_root') missionRoot = taskId
      // The row is the new card's alone; create() also added it to each
      // parent's children and stamped the parent then. A parent whose
      // create row was lost is skipped.
      for (const pid of Array.isArray(row.task.parents) ? row.task.parents : []) {
        if (!cards[pid]) continue
        cards[pid] = { ...cards[pid], children: ids(cards[pid].children, taskId) }
        if (cards[pid].updatedAt < row.task.createdAt) cards[pid].updatedAt = row.task.createdAt
      }
    } else if (row?.kind === 'update' && cards[taskId]) {
      cards[taskId] = row.task
    } else if (row?.kind === 'link' && typeof row.parent === 'string' && row.parent && cards[row.child]) {
      // A parent whose create row was lost is still the child's: it is
      // not done, as for a card created under it.
      if (cards[row.parent]) cards[row.parent] = { ...cards[row.parent], children: ids(cards[row.parent].children, row.child) }
      const parents = ids(cards[row.child].parents, row.parent)
      cards[row.child] = { ...cards[row.child], parents }
      // The row carries the ids, the actor and the time; link() also moved
      // the child if no worker had picked it up (the mission root counts
      // as done, a parent whose create row was lost does not), and stamped
      // both cards and gave each a "linked" event then.
      const done = parents.every((pid) => pid === missionRoot || cards[pid]?.status === 'done')
      if (['triage', 'ready'].includes(cards[row.child].status)) cards[row.child].status = done ? 'ready' : 'triage'
      addRowEvent(row.parent, 'linked', `Linked to ${row.child}`, row)
      addRowEvent(row.child, 'linked', `Depends on ${row.parent}`, row)
    } else if (row?.kind === 'unblock' && cards[row.id]) {
      // The row carries the id, the actor and the time; unblock() also
      // stamped the card and gave it an "unblocked" event then.
      cards[row.id] = { ...cards[row.id], status: 'ready' }
      addRowEvent(row.id, 'unblocked', 'Promoted by operator override despite failed parent(s)', row)
    }
  }
  return cards
}

/** A gateway session's board lives in the gateway, so a slice the app
 *  saved never hears of cards made after it. Adds the journal's cards
 *  the slice lacks, and the journal's copy of a card the slice holds
 *  without its history (as the kanban tool's `list` sends it). */
function addJournalKanbanCards(id: string, session: PersistedSession): void {
  const slice = session.slice as { kanbanCards?: Record<string, Record<string, unknown>> } | null
  if (!slice || typeof slice !== 'object') return
  const cards = { ...slice.kanbanCards }
  for (const [cardId, card] of Object.entries(kanbanCardsFromJournal(id))) {
    if (!Array.isArray(cards[cardId]?.events)) cards[cardId] = card
  }
  slice.kanbanCards = cards
}

/** Save a session. `previews` are the new addresses of the attachments that
 *  still held their bytes inline (externalizeSliceMedia). */
export async function saveSession(
  data: PersistedSession,
): Promise<{ bytes: number; previews: Record<string, string> }> {
  const previews = externalizeSliceMedia(data.slice)
  const bytes = await writeJsonAtomic(sessionFile(data.id), data)
  await enqueueIndexWrite(async () => {
    const indexed = (await readIndexAsync()) ?? []
    return writeIndexUnlocked([
      toMeta(data),
      ...indexed.filter((row) => row.id !== data.id),
    ])
  })
  return { bytes, previews }
}

export async function saveSessionIndex(rows: PersistedSessionMeta[]): Promise<number> {
  return enqueueIndexWrite(() => writeIndexUnlocked(rows))
}

/** Index save from the rows that changed. `keep` lists every session the
 *  index should hold, in any order; `rows` are the ones that changed since
 *  the caller's last save, and the rest come from the rows last written.
 *  The result is the index saveSessionIndex would write from every row.
 *  When a kept id has no row here (the index was swept or re-read since),
 *  nothing is written and `missing` names them: the caller sends every row. */
export async function patchSessionIndex(
  rows: PersistedSessionMeta[],
  keep: string[],
): Promise<{ bytes: number; missing: string[] }> {
  return enqueueIndexWrite(async () => {
    const byId = new Map(((await readIndexAsync()) ?? []).map((row) => [row.id, row]))
    for (const row of rows) byId.set(row.id, row)
    const next: PersistedSessionMeta[] = []
    const missing: string[] = []
    for (const id of keep) {
      const row = byId.get(id)
      if (row) next.push(row)
      else missing.push(id)
    }
    if (missing.length) return { bytes: 0, missing }
    return { bytes: await writeIndexUnlocked(next), missing }
  })
}

export function deleteSession(id: string): boolean {
  let deleted = false
  try {
    fs.unlinkSync(sessionFile(id))
    deleted = true
  } catch {
    deleted = false
  }
  enqueueIndexWrite(async () => {
    const indexed = (await readIndexAsync()) ?? []
    return writeIndexUnlocked(indexed.filter((row) => row.id !== id))
  }).catch((err) => {
    console.error('[persistence] failed to update session index after delete:', err)
  })
  return deleted
}

/**
 * Write a session's trace: every turn and every tool call, as text to read.
 * Nothing in it is cut. A tool call shows its arguments as the model sent
 * them, from the raw transcript, and its result whole: a result the engine cut
 * for the model is read back from the file the engine saved. Images are left
 * out; the bundle holds them.
 */
function* sessionTraceLines(sess: PersistedSession, raw: RawRecord): Generator<string> {
  const slice = (sess as any).slice ?? {}
  const messages: any[] = Array.isArray(slice.messages) ? slice.messages : []
  const toolCalls: Record<string, any> = slice.toolCalls ?? {}

  yield `# Session ${sess.id}\n`
  yield `# title: ${sess.title}\n`
  yield `# model: ${sess.model}\n`
  yield `# workspace: ${sess.workspace}\n`
  yield `# createdAt: ${new Date(sess.createdAt).toISOString()}\n`
  yield `# updatedAt: ${new Date(sess.updatedAt).toISOString()}\n`
  yield `# usage: in=${sess.totalInputTokens} out=${sess.totalOutputTokens} cacheRead=${sess.cacheReadTokens}\n`
  yield `# Nothing here is cut. A note under a result says where its text came from.\n\n`

  for (const msg of messages) {
    const parts: any[] = Array.isArray(msg.parts) ? msg.parts : []
    yield `---- ${msg.role} (${msg.id ?? ''}) ----\n`
    if (msg.createdAt) yield `  at: ${new Date(msg.createdAt).toISOString()}\n`
    for (const p of parts) {
      if (p.type === 'text') {
        yield `  TEXT: ${String(p.text ?? '')}\n`
      } else if (p.type === 'thinking') {
        yield `  THINKING: ${String(p.thinking ?? p.text ?? '')}\n`
      } else if (p.type === 'tool_call') {
        const tcId = p.toolCallId
        const tc = toolCalls[tcId]
        if (!tc) {
          yield `  TOOL_CALL ${tcId}: <missing>\n`
          continue
        }
        const call = exportToolCall(tc, raw)
        const ran = call.invokes ? ` -> ${call.invokes}` : ''
        const err = call.isError ? ' [ERR]' : ''
        yield `  TOOL ${call.name}${ran}${err} (${call.durationMs ?? '?'}ms) args=${JSON.stringify(call.arguments ?? {})}\n`
        if (call.argumentsSource !== 'transcript') {
          yield `    (args from the app's record${call.argumentsSource === 'rebuilt' ? ', rebuilt' : ''}: no raw transcript entry for this call)\n`
        }
        if ('executedArguments' in call) {
          yield `    ran with: ${JSON.stringify(call.executedArguments)}\n`
        }
        if (call.result !== undefined && call.result !== '') {
          const text = typeof call.result === 'string' ? call.result : JSON.stringify(call.result)
          const note =
            call.resultSource === 'original'
              ? ', whole: the engine cut it for the model, and this is read back from the file it saved'
              : call.resultSource === 'transcript-truncated'
                ? `, CUT by the engine for the model; the file it saved is gone${
                    call.resultOriginalChars !== undefined
                      ? ` (the full output was ${call.resultOriginalChars} chars)`
                      : ''
                  }`
                : call.resultSource === 'preview' && !call.resultComplete
                  ? ", CUT: the app's 2000-char preview, with no raw transcript to read it from"
                  : ''
          yield `    result (${text.length} chars${note}):\n`
          yield `      ${text.replace(/\n/g, '\n      ')}\n`
        }
        const frame = tc.frame
        if (frame && frame.width && frame.height) {
          yield `    frame: ${frame.width}x${frame.height} ${frame.mimeType ?? ''} reason=${frame.reason ?? ''}\n`
        }
      } else if (p.type === 'image') {
        yield `  IMAGE: [inline image attachment]\n`
      } else {
        yield `  ${p.type}: ${JSON.stringify(p)}\n`
      }
    }
    yield '\n'
  }
}

export type ActionLedgerRow = {
  kind: string
  class: 'effect' | 'observation'
  operation?: string
  summary?: string
  path?: string | null
  repo?: string | null
  dir?: string | null
  target?: string
  resultChars?: number
  creatorId?: string
  toolCallId?: string | null
  createdAt: number
  source?: string
  gitDelta?: Array<{ op: string; path: string }>
  additions?: number
  deletions?: number
  diff?: string
  diffTruncated?: boolean
}

/**
 * Read a session's action ledger (what the agent did) from
 * `~/.freyja/projects/<safeId>/action_ledger.jsonl`. Mirrors the project-dir
 * path-building of loadSessionExportBundle so it lines up with the bridge's
 * `project_output_dir` writer.
 */
export function readActionLedger(
  id: string,
): { ok: true; rows: ActionLedgerRow[] } | { ok: false; error: string } {
  try {
    const safeId = sanitizeForFsId(id)
    const projectDir = path.join(os.homedir(), '.freyja', 'projects', safeId)
    const rows = readJsonl(path.join(projectDir, 'action_ledger.jsonl')) as ActionLedgerRow[]
    return { ok: true, rows }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
}

/**
 * Per-turn tokens, cache use and cost for one session, from its
 * `<id>.events.jsonl` (see src/shared/turnLedger.ts). A session with no
 * events file (never ran here, or purged) has no turns.
 */
export async function readTurnLedger(
  id: string,
): Promise<{ ok: true; turns: LedgerTurn[] } | { ok: false; turns: LedgerTurn[]; error: string }> {
  try {
    const eventsPath = resolveSessionPath(id, '.events.jsonl')
    if (!fs.existsSync(eventsPath)) return { ok: true, turns: [] }
    const text = await fs.promises.readFile(eventsPath, 'utf8')
    return { ok: true, turns: buildTurnLedger(text) }
  } catch (err) {
    return { ok: false, turns: [], error: String(err) }
  }
}

/**
 * Read the morning briefing for one day (newest when `date` is omitted)
 * from `~/.freyja/briefing/{YYYY-MM-DD}/`. Written daily by the briefer
 * scheduled job (see bridge/briefing.py). Missing briefing is a normal
 * empty state — the Morning Room renders its zero-state with a
 * "generate now" affordance using brieferJobId.
 */
export function readBriefing(date?: string): {
  ok: boolean
  dates: string[]
  date: string | null
  json: any | null
  markdown: string | null
  brieferJobId: string | null
  brieferStopped: string | null
  error?: string
} {
  try {
    const root = path.join(os.homedir(), '.freyja', 'briefing')
    let dates: string[] = []
    if (fs.existsSync(root)) {
      dates = fs
        .readdirSync(root, { withFileTypes: true })
        .filter((d) => d.isDirectory() && /^\d{4}-\d{2}-\d{2}$/.test(d.name))
        .map((d) => d.name)
        .sort()
        .reverse()
    }
    const chosen = date && dates.includes(date) ? date : (dates[0] ?? null)
    let json: any | null = null
    let markdown: string | null = null
    if (chosen) {
      const dayDir = path.join(root, chosen)
      const jp = path.join(dayDir, 'briefing.json')
      const mp = path.join(dayDir, 'briefing.md')
      if (fs.existsSync(jp)) {
        try {
          const parsed = JSON.parse(fs.readFileSync(jp, 'utf8'))
          if (parsed && typeof parsed === 'object') json = parsed
        } catch {
          // Malformed JSON — leave null; the view falls back to markdown.
        }
      }
      if (fs.existsSync(mp)) {
        try {
          markdown = fs.readFileSync(mp, 'utf8')
        } catch {
          /* ignore */
        }
      }
    }
    let brieferJobId: string | null = null
    const ptr = path.join(root, 'briefer.json')
    if (fs.existsSync(ptr)) {
      try {
        const parsed = JSON.parse(fs.readFileSync(ptr, 'utf8'))
        if (parsed && typeof parsed.job_id === 'string') brieferJobId = parsed.job_id
      } catch {
        /* ignore */
      }
    }
    const brieferStopped = brieferJobId ? readStoppedJobError(brieferJobId) : null
    return { ok: true, dates, date: chosen, json, markdown, brieferJobId, brieferStopped }
  } catch (err) {
    return {
      ok: false,
      dates: [],
      date: null,
      json: null,
      markdown: null,
      brieferJobId: null,
      brieferStopped: null,
      error: String(err),
    }
  }
}

/**
 * The last run's error when the scheduler stopped job `jobId` because its
 * runs kept failing (status `disabled_error`), else null. The briefer's
 * sink is noop, so the Morning Room is the one place that can say so.
 */
function readStoppedJobError(jobId: string): string | null {
  const root = path.join(os.homedir(), '.freyja', 'schedules')
  try {
    const job = JSON.parse(fs.readFileSync(path.join(root, 'jobs', `${jobId}.json`), 'utf8'))
    if (job?.status !== 'disabled_error') return null
  } catch {
    return null
  }
  try {
    const runsDir = path.join(root, 'runs', jobId)
    const newest = fs
      .readdirSync(runsDir)
      .filter((f) => f.endsWith('.json'))
      .map((f) => ({ f, at: fs.statSync(path.join(runsDir, f)).mtimeMs }))
      .sort((a, b) => b.at - a.at)[0]
    if (newest) {
      const run = JSON.parse(fs.readFileSync(path.join(runsDir, newest.f), 'utf8'))
      if (typeof run?.error === 'string' && run.error) return run.error
    }
  } catch {
    /* no runs on disk */
  }
  return 'no error was recorded'
}

/**
 * Read a session's working-memory doc (the agent's grounded workstreams) from
 * `~/.freyja/projects/<safeId>/working_memory.json`. The file is ONE document
 * `{ version, sessionId, entities: { id -> entity } }` (see
 * `bridge/working_memory.py`), not a JSONL stream — so it's parsed whole.
 * A missing file is a normal empty state, not an error.
 */
export function readWorkingMemory(
  id: string,
):
  | { ok: true; entities: Record<string, any>; overview: WorkingMemoryOverview | null }
  | { ok: false; error: string } {
  try {
    const safeId = sanitizeForFsId(id)
    const projectDir = path.join(os.homedir(), '.freyja', 'projects', safeId)
    const memPath = path.join(projectDir, 'working_memory.json')
    if (!fs.existsSync(memPath)) return { ok: true, entities: {}, overview: null }
    const raw = fs.readFileSync(memPath, 'utf8')
    const doc = JSON.parse(raw) as {
      entities?: Record<string, any>
      overview?: WorkingMemoryOverview | null
    }
    const entities = doc && typeof doc.entities === 'object' && doc.entities ? doc.entities : {}
    // The high-level overview (summary + actions completed) produced by
    // compaction's extraction call (Call B). Null when never written.
    const ov = doc && typeof doc.overview === 'object' && doc.overview ? doc.overview : null
    const overview: WorkingMemoryOverview | null = ov
      ? {
          summary: typeof ov.summary === 'string' ? ov.summary : '',
          actionsCompleted: Array.isArray(ov.actionsCompleted)
            ? ov.actionsCompleted.filter((a: unknown): a is string => typeof a === 'string')
            : [],
          updatedAt: typeof ov.updatedAt === 'number' ? ov.updatedAt : undefined,
        }
      : null
    return { ok: true, entities, overview }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
}

type WorkingMemoryOverview = {
  summary: string
  actionsCompleted: string[]
  updatedAt?: number
}

const RECALL_MAX_ROWS = 200
const RECALL_SNIPPET = 280

/** Best-effort flatten of a serialized Message's content to text — mirrors
 * `recall_tool._message_text` so the renderer's recall drawer sees the same
 * text the agent's `recall` tool searches. */
function flattenMessageContent(message: any): string {
  if (!message) return ''
  const content = message.content
  if (typeof content === 'string') return content
  const parts: string[] = []
  if (Array.isArray(content)) {
    for (const block of content) {
      if (block && typeof block === 'object') {
        if (typeof block.text === 'string') parts.push(block.text)
        else if (typeof block.content === 'string') parts.push(block.content)
        else if (Array.isArray(block.content)) {
          for (const sub of block.content) {
            if (sub && typeof sub === 'object' && typeof sub.text === 'string') parts.push(sub.text)
          }
        }
      } else if (typeof block === 'string') {
        parts.push(block)
      }
    }
  }
  return parts.filter(Boolean).join('\n')
}

/** A window of `text` centered on the first case-insensitive match — mirrors
 * `recall_tool._snippet`. With no query, returns a leading slice. */
function recallSnippet(text: string, query: string): string {
  if (!query) return text.slice(0, RECALL_SNIPPET)
  const lo = text.toLowerCase()
  const idx = lo.indexOf(query.toLowerCase())
  if (idx < 0) return text.slice(0, RECALL_SNIPPET)
  const start = Math.max(0, idx - Math.floor(RECALL_SNIPPET / 3))
  const end = Math.min(text.length, idx + Math.floor((2 * RECALL_SNIPPET) / 3))
  const prefix = start > 0 ? '…' : ''
  const suffix = end < text.length ? '…' : ''
  return `${prefix}${text.slice(start, end)}${suffix}`
}

/**
 * Read a session's verbatim transcript archive from
 * `~/.freyja/projects/<safeId>/raw_messages.jsonl`, or a sub-agent's from
 * beside its sidecars (the same files the `recall` tool searches), and surface
 * it to the renderer's recall drawer. The rows the backfill recovered are read
 * among them by time, and a live row wins, as in exports. Each row is
 * flattened to text; when `query` is given, rows are filtered by a
 * case-insensitive substring match, otherwise a recent timeline slice is
 * returned (never blank). Newest-last, capped at ~200 rows.
 */
export function readRecall(
  id: string,
  query?: string,
):
  | { ok: true; rows: Array<{ role: string; turn_id: string | null; ts: number; text: string; snippet: string }> }
  | { ok: false; error: string } {
  try {
    const q = (query ?? '').trim()
    // Keep the most recent matches/turns, newest-last. A log is read a line at
    // a time, and only what is returned is kept.
    const rows = newestRows(
      id,
      (raw) => {
        const row = raw as { ts?: unknown; turn_id?: string | null; message?: any } | null
        const msg = row?.message ?? {}
        const text = flattenMessageContent(msg)
        if (q && !text.toLowerCase().includes(q.toLowerCase())) return undefined
        // raw_messages.jsonl writes ts via Python time.time() = epoch SECONDS,
        // but the renderer's relativeTime()/Date treats it as epoch MS (matching
        // the ledger + working memory). Normalize seconds → ms here so the spine
        // datelines read correctly (a 10-digit ts is seconds; 13-digit is ms).
        const rawTs = typeof row?.ts === 'number' ? row.ts : 0
        const ts = rawTs > 0 && rawTs < 1e12 ? Math.round(rawTs * 1000) : rawTs
        return {
          role: typeof msg.role === 'string' ? msg.role : '',
          turn_id: row?.turn_id ?? null,
          ts,
          text,
          snippet: recallSnippet(text, q),
        }
      },
      RECALL_MAX_ROWS,
    )
    return { ok: true, rows }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
}

/** The session's telemetry rows, grouped by row type. Rows for other
 *  sessions, including its sub-agents, are left out. */
async function sessionTelemetry(id: string): Promise<Record<string, unknown[]>> {
  const byType: Record<string, unknown[]> = {}
  try {
    for (const row of await readCompactionTelemetry()) {
      const r = row as { session_id?: unknown; type?: unknown } | null
      if (r?.session_id !== id) continue
      const type = typeof r.type === 'string' ? r.type : 'unknown'
      ;(byType[type] ??= []).push(row)
    }
  } catch {
    // No telemetry file yet: the bundle still stands without it.
  }
  return byType
}

/** A tool call record with its result whole, and, for a `call_tool` call saved
 *  before the app kept the model's wrapper args, the tool and args read from
 *  the raw transcript. The record keeps its own `arguments`: those are what the
 *  tool ran with. */
function withWholeResult(tc: any, raw: RawRecord): any {
  const call = exportToolCall(tc, raw)
  const out = toolCallWithMedia({ ...tc })
  if (call.result !== undefined) {
    out.result = call.result
    out.resultSource = call.resultSource
    out.resultComplete = call.resultComplete
    out.resultChars = call.resultChars
    if (call.resultOriginalChars !== undefined) out.resultOriginalChars = call.resultOriginalChars
  }
  if (call.invokes && !tc.invokes) out.invokes = call.invokes
  if (call.invokes && !tc.wrapperArguments && call.argumentsSource === 'transcript') {
    out.wrapperArguments = call.arguments
  }
  return out
}

/** The saved session, with its tool results whole and its images inline. Its
 *  tool calls are read one at a time as the file is written. */
function sessionWithWholeResults(sess: PersistedSession, raw: RawRecord): unknown {
  const slice = (sess as any).slice
  const toolCalls = slice?.toolCalls
  if (!toolCalls || typeof toolCalls !== 'object') return sess
  return {
    ...sess,
    slice: {
      ...slice,
      messages: messagesWithMedia(slice.messages),
      toolCalls: new LazyObject(function* () {
        for (const [callId, tc] of Object.entries(toolCalls)) yield [callId, withWholeResult(tc, raw)]
      }),
    },
  }
}

/** The raw transcript's rows, with stored images put back inline so the file
 *  stands on its own. One row is in memory at a time. */
function* rawRowsWithImages(raw: RawRecord): Generator<unknown> {
  for (const row of raw.rows()) {
    inlineStoredImages(row)
    yield row
  }
}

/**
 * The bundle: the record of what the model was sent and what it sent back.
 *   - ``raw_transcript``: every message ever exchanged, from
 *     ``~/.freyja/projects/<sid>/raw_messages.jsonl``, which the bridge
 *     appends to on every ``transcript.append_message``. Compaction never
 *     touches it. Each call is as the model sent it; each result is as the
 *     model received it, so a result the engine cut for the model is cut here.
 *   - ``full_tool_results``: each of those results, whole, read back from the
 *     file the engine saved when it cut them.
 *   - ``live_transcript``: the renderer's current message slice (what the user
 *     sees), the compacted view the agent is running on.
 *   - ``telemetry``: the session's telemetry rows by type, one
 *     ``llm_call_metric`` per model call.
 *   - ``compactions``: every successful compaction (runtime and agent driven)
 *     with its full summary text, from ``compactions.jsonl`` (a sub-agent's
 *     is beside its sidecars).
 */
async function sessionBundle(sess: PersistedSession, raw: RawRecord): Promise<unknown> {
  const slice = (sess as any).slice ?? {}
  return {
    version: 4,
    exportedAt: Date.now(),
    metadata: {
      id: sess.id,
      title: sess.title,
      model: sess.model,
      workspace: sess.workspace,
      createdAt: sess.createdAt,
      updatedAt: sess.updatedAt,
      messageCount: sess.messageCount,
      totalInputTokens: sess.totalInputTokens,
      totalOutputTokens: sess.totalOutputTokens,
      cacheReadTokens: sess.cacheReadTokens,
      parentSessionId: (sess as any).parentSessionId,
      childSessionIds: (sess as any).childSessionIds,
      agentType: (sess as any).agentType,
      task: (sess as any).task,
    },
    raw_transcript: rawRowsWithImages(raw),
    full_tool_results: raw.restoredResults(),
    live_transcript: messagesWithMedia(slice.messages),
    telemetry: await sessionTelemetry(sess.id),
    compactions: readCompactions(sess.id),
  }
}

/**
 * Export the session to a user-chosen destination as three files, none cut:
 *   - ``<dest>.json`` — the saved session (the renderer slice), with each
 *     tool result whole.
 *   - ``<dest>.bundle.json`` — the bundle: see `sessionBundle`.
 *   - ``<dest>.trace.txt`` — the session as text to read.
 */
export async function exportSessionToFile(
  id: string,
  destPath: string,
): Promise<{
  ok: true
  jsonPath: string
  bundlePath: string
  tracePath: string
} | { ok: false; error: string }> {
  try {
    const sess = loadSession(id)
    if (!sess) return { ok: false, error: 'session not found' }
    const raw = readRawRecord(id)

    const base = destPath.replace(/\.json$/i, '')
    const bundlePath = `${base}.bundle.json`
    const tracePath = `${base}.trace.txt`

    writeJsonFile(destPath, sessionWithWholeResults(sess, raw))
    writeJsonFile(bundlePath, await sessionBundle(sess, raw))
    writeTextFile(tracePath, sessionTraceLines(sess, raw))
    return { ok: true, jsonPath: destPath, bundlePath, tracePath }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
}

/**
 * The download: one file with everything. The training export (see
 * docs/TRAJECTORY-TRAINING.md) built from the saved session and the raw
 * transcript, then the raw transcript, the telemetry and the compactions.
 */
export async function writeSessionDownload(
  id: string,
  destPath: string,
): Promise<{ ok: true; path: string } | { ok: false; error: string }> {
  try {
    const sess = loadSession(id)
    if (!sess) return { ok: false, error: 'session not found' }
    const raw = readRawRecord(id)
    const saved = ((sess as any).slice ?? {}) as Record<string, unknown>
    const slice = {
      messages: [],
      toolCalls: {},
      toolCallOrder: [],
      subagents: {},
      usage: {},
      systemEvents: [],
      ...saved,
    } as Parameters<typeof buildSessionExport>[1]
    const built = buildSessionExport(
      { ...(sess as any), reasoningLevel: (sess as any).reasoningLevel },
      slice,
      raw,
    )
    writeJsonFile(destPath, {
      ...built,
      messages: messagesWithMedia(built.messages),
      rawTranscript: rawRowsWithImages(raw),
      telemetry: await sessionTelemetry(id),
      compactions: readCompactions(id),
    })
    return { ok: true, path: destPath }
  } catch (err) {
    return { ok: false, error: String(err) }
  }
}
