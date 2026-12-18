// Electron fuses for the packaged app (scripts/electron-fuses.js). Run from
// the repo root:
//   node test-electron-fuses.mjs
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const { flipFusesInBuffer, SENTINEL } = require('./scripts/electron-fuses.js')

// Electron's defaults for its nine v1 fuses, around some binary noise.
const wire = (fuses) => Buffer.concat([Buffer.from('noise'), SENTINEL, Buffer.from([1, fuses.length]), Buffer.from(fuses), Buffer.from('tail')])

// RunAsNode, NODE_OPTIONS and --inspect off; asar integrity and asar-only on.
assert.equal(flipFusesInBuffer(wire('101100011')), '000011011')
assert.throws(() => flipFusesInBuffer(wire('r01100011')), /removed/)
assert.throws(() => flipFusesInBuffer(Buffer.from('no sentinel here')), /not found/)
console.log('ok   the wanted fuses are set and nothing else changes')

// The Electron this repo builds with must carry every fuse we set. Checked
// in memory only; the installed binary is not written.
const bin = 'node_modules/electron/dist/Electron.app/Contents/Frameworks/Electron Framework.framework/Versions/A/Electron Framework'
if (fs.existsSync(bin)) {
  const out = flipFusesInBuffer(fs.readFileSync(bin))
  assert.equal(out.slice(0, 6), '000011', out)
  console.log(`ok   the installed Electron takes the fuses (${out})`)
}
console.log('\nall passed')
