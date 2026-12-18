import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'

/**
 * Append-only JSON-line writer for desktop → daemon commands.
 *
 * Mirrors ``bridge/gateway/control_channel.py`` on the daemon side:
 * one JSON command per line in ``~/.freyja/control/commands.jsonl``.
 * The daemon tails the same file and dispatches by ``type``.
 *
 * Today we only emit ``permission_response``. Future commands
 * (``cancel_turn``, ``set_permission_policy``, ...) drop in by adding
 * a method here and a handler in ``run.py``.
 *
 * Why a file and not a socket: keeps both sides decoupled from each
 * other's lifecycle. The daemon can restart, the desktop can restart,
 * and command delivery resumes at the file's last byte offset without
 * either side needing to handshake. Append+fsync is atomic enough for
 * a single-writer (the desktop is the only writer).
 */

const HOME = os.homedir()
const CONTROL_DIR = path.join(HOME, '.freyja', 'control')
const COMMANDS_FILE = path.join(CONTROL_DIR, 'commands.jsonl')
// A new random key each launch, readable by the owner only. The gateway
// acts on an approval, a raised tier or a skill promotion only when the
// command carries an HMAC under this key (bridge/gateway/control_auth.py):
// any process that runs as the owner can append to the commands file.
const KEY_FILE = path.join(CONTROL_DIR, 'desktop-auth.key')
const SIGNED_TYPES = new Set(['permission_response', 'set_permission_policy', 'skill_candidate_resolve'])
let launchKey: Buffer | null = null

export type ControlCommand =
  | {
      type: 'permission_response'
      sessionId: string
      requestId: string
      approved: boolean
      response?: string
    }
  | {
      type: 'set_permission_policy'
      sessionId: string
      autoApprove: string
    }
  | {
      type: 'skill_candidate_resolve'
      sessionId: string
      candidateId: string
      action: 'promote' | 'discard'
      edits?: {
        name?: string
        description?: string
        body?: string
      }
    }
  | {
      // Operator-issued /learn-this from the desktop. The bridge looks
      // up the session by id, force-trips its cadence counter, and
      // spawns a drafter pass against the current conversation. The
      // gateway has its own Slack-side handler that does the same
      // thing — this command lets the desktop reach the same path.
      //
      // ``guidance`` is the free-text accompanying the slash command
      // ("focus on the deploy workflow", "generalize the X pattern",
      // etc.). Empty when the operator just typed /learn-this with no
      // hint. Passed through verbatim to the drafter.
      type: 'skill_learn_this'
      sessionId: string
      guidance?: string
    }
  | {
      // An operator comment on a slice of an artifact, addressed to the
      // session that most recently wrote that file. Reaches the daemon when
      // that session is gateway-owned (a Slack thread, or a sub-agent
      // beneath one); locally-owned sessions get the identical payload down
      // the bridge's stdin instead.
      type: 'artifact_note'
      sessionId: string
      noteId: string
      artifactPath: string
      artifactFilename: string
      body: string
      anchor?: { startLine: number; endLine: number; quote: string } | null
    }
  // Add new commands here as `| { type: 'cancel_turn'; ... }` etc.

function ensureDir(): void {
  try {
    fs.mkdirSync(CONTROL_DIR, { recursive: true })
  } catch {
    // Permission errors here mean the desktop can't ever talk to the
    // daemon — let the caller see the eventual write failure rather
    // than silently swallowing the cause.
  }
}

/** Make this launch's key and write it, 0600, where the gateway reads it.
 *  Called once at startup; sendControlCommand makes it if that did not. */
export function initControlAuth(): Buffer {
  if (launchKey) return launchKey
  ensureDir()
  const key = crypto.randomBytes(32)
  const tmp = `${KEY_FILE}.${process.pid}.tmp`
  fs.writeFileSync(tmp, key.toString('hex') + '\n', { mode: 0o600 })
  fs.chmodSync(tmp, 0o600)
  fs.renameSync(tmp, KEY_FILE)
  launchKey = key
  return key
}

/** Remove this launch's key at quit, so no stale key outlives the app. */
export function dropControlAuth(): void {
  if (!launchKey) return
  launchKey = null
  try {
    fs.unlinkSync(KEY_FILE)
  } catch {}
}

/** ``cmd`` with ``signed`` (the command plus a time and a nonce, as JSON)
 *  and ``auth`` (HMAC-SHA256 of that string under this launch's key). */
function signCommand(cmd: ControlCommand): Record<string, unknown> {
  const payload = { ...cmd, ts: Date.now() / 1000, nonce: crypto.randomBytes(16).toString('hex') }
  const signed = JSON.stringify(payload)
  const auth = crypto.createHmac('sha256', initControlAuth()).update(signed, 'utf8').digest('hex')
  return { ...cmd, signed, auth }
}

export function sendControlCommand(cmd: ControlCommand): { ok: boolean; error?: string } {
  ensureDir()
  try {
    const out = SIGNED_TYPES.has(cmd.type) ? signCommand(cmd) : cmd
    const line = JSON.stringify(out) + '\n'
    // Append atomically — open with O_APPEND so concurrent writers
    // (we don't have any today, but defensive against future renderer
    // background workers) interleave at line boundaries rather than
    // shredding each other's payloads.
    fs.appendFileSync(COMMANDS_FILE, line, { mode: 0o600 })
    return { ok: true }
  } catch (err) {
    return { ok: false, error: String((err as Error)?.message ?? err) }
  }
}
