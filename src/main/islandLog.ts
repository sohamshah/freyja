/**
 * A trace of the island window, appended to ~/.freyja/logs/island.log.
 *
 * The island is a click-through panel: it takes the mouse only while the
 * page says the pointer is over the drawn island. On 2026-12-30 an approval
 * card ignored clicks in an island that had run for 16 hours, and a fresh
 * window could not reproduce it. Nothing recorded where the clicks died: in
 * the window server, in the browser process, or in the page. This log does.
 *
 * Each line carries the time, what happened, and the state that decides
 * where a click goes: whether the window takes the mouse, whether it is the
 * key window, whether the app is active, and where the pointer is in the
 * window's points.
 *
 * No message text is written: actions are logged by type and id only.
 * A full log is renamed with a timestamp, never overwritten.
 */
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const MAX_BYTES = 2_000_000

function logFile(): string {
  return path.join(os.homedir(), '.freyja', 'logs', 'island.log')
}

function stamp(date: Date): string {
  return date.toISOString().replace(/[-:]/g, '').replace('T', '-').slice(0, 15)
}

export function islandLog(message: string): void {
  const file = logFile()
  const now = new Date()
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
    try {
      if (fs.statSync(file).size > MAX_BYTES) fs.renameSync(file, `${file}.${stamp(now)}`)
    } catch {
      // No log yet.
    }
    fs.appendFileSync(file, `${now.toISOString()} ${message}\n`, { mode: 0o600 })
  } catch {
    // A trace line is never worth failing the island.
  }
}
