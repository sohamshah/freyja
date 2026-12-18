/**
 * Electron fuses for the packaged app, flipped in the afterPack hook
 * (scripts/sign-resources.js) before the app is signed.
 *
 * A fuse is a byte in the Electron Framework binary that Electron reads at
 * startup; flipping it needs no rebuild of Electron. This writes the bytes
 * directly, in the same wire format @electron/fuses uses, so the build
 * needs no extra package: a 32-byte sentinel, then a version byte (1), a
 * length byte, then one byte per fuse: '0' off, '1' on, 'r' removed.
 *
 * Off: RunAsNode (ELECTRON_RUN_AS_NODE=1 would run any script as Freyja,
 * with its Screen Recording and Accessibility grants), the NODE_OPTIONS
 * variable, and the --inspect flags. On: asar integrity validation and
 * loading the app only from app.asar. electron-builder writes the asar
 * hash into Info.plist (ElectronAsarIntegrity), which the integrity fuse
 * checks. Nothing in Freyja spawns itself as Node (checked 2026-12-18).
 *
 * Left as Electron ships them: cookie encryption (the app keeps no
 * cookies, and the Keychain item it creates would prompt on every ad-hoc
 * rebuild) and the file: protocol privileges (the renderer loads its ES
 * modules from file://).
 */

const fs = require('fs')
const path = require('path')

const SENTINEL = Buffer.from('dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX', 'ascii')

/** Fuse positions in wire version 1. */
const FUSE = {
  RunAsNode: 0,
  EnableCookieEncryption: 1,
  EnableNodeOptionsEnvironmentVariable: 2,
  EnableNodeCliInspectArguments: 3,
  EnableEmbeddedAsarIntegrityValidation: 4,
  OnlyLoadAppFromAsar: 5,
  LoadBrowserProcessSpecificV8Snapshot: 6,
  GrantFileProtocolExtraPrivileges: 7,
}

const WANTED = {
  [FUSE.RunAsNode]: false,
  [FUSE.EnableNodeOptionsEnvironmentVariable]: false,
  [FUSE.EnableNodeCliInspectArguments]: false,
  [FUSE.EnableEmbeddedAsarIntegrityValidation]: true,
  [FUSE.OnlyLoadAppFromAsar]: true,
}

/** Set the wanted fuses in a buffer holding the Electron Framework binary. */
function flipFusesInBuffer(buf) {
  const at = buf.indexOf(SENTINEL)
  if (at < 0) throw new Error('fuse sentinel not found')
  if (buf.indexOf(SENTINEL, at + 1) >= 0) throw new Error('fuse sentinel found twice')
  const version = buf[at + SENTINEL.length]
  if (version !== 1) throw new Error(`unknown fuse wire version ${version}`)
  const count = buf[at + SENTINEL.length + 1]
  const first = at + SENTINEL.length + 2
  for (const [index, on] of Object.entries(WANTED)) {
    const i = Number(index)
    if (i >= count) throw new Error(`this Electron has no fuse ${i}`)
    const current = String.fromCharCode(buf[first + i])
    if (current === 'r') throw new Error(`fuse ${i} was removed from this Electron`)
    buf[first + i] = (on ? '1' : '0').charCodeAt(0)
  }
  return buf.subarray(first, first + count).toString('ascii')
}

/** Flip the fuses in a packaged macOS app. Returns the fuse string written. */
function flipFuses(appPath) {
  const binary = fs.realpathSync(
    path.join(appPath, 'Contents', 'Frameworks', 'Electron Framework.framework', 'Electron Framework'),
  )
  const buf = fs.readFileSync(binary)
  const wire = flipFusesInBuffer(buf)
  fs.writeFileSync(binary, buf)
  return wire
}

module.exports = { FUSE, WANTED, flipFuses, flipFusesInBuffer, SENTINEL }
