/**
 * Lifecycle lines from the main process, appended to
 * ~/.freyja/logs/desktop.log.
 *
 * A packaged app opened from Finder or `open` has no terminal, so its
 * console output goes nowhere. Without this file nothing records how long
 * a launch took, whether the window ever showed, or when a quit started.
 * scripts/rebuild.sh waits for the "window shown" line to confirm that a
 * launch worked.
 *
 * Each line carries the pid and the milliseconds since the process
 * started, so one launch reads as a timeline:
 *   2026-11-30T12:00:00.000Z pid=123 +412ms app ready
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const LOG_FILE = path.join(os.homedir(), '.freyja', 'logs', 'desktop.log')
const MAX_BYTES = 1_000_000

export function desktopLog(message: string): void {
  const sinceStart = Math.round(process.uptime() * 1000)
  const line = `${new Date().toISOString()} pid=${process.pid} +${sinceStart}ms ${message}\n`
  console.log(`[desktop] ${message}`)
  try {
    fs.mkdirSync(path.dirname(LOG_FILE), { recursive: true, mode: 0o700 })
    try {
      if (fs.statSync(LOG_FILE).size > MAX_BYTES) fs.renameSync(LOG_FILE, `${LOG_FILE}.1`)
    } catch {
      // No log yet.
    }
    fs.appendFileSync(LOG_FILE, line, { mode: 0o600 })
  } catch {
    // A log line is never worth failing a launch or a quit.
  }
}
