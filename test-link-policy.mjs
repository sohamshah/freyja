// What may call the preload API, and what may leave the app for the OS
// (src/main/linkPolicy.ts). Run from the repo root:
//   npx tsx test-link-policy.mjs
import assert from 'node:assert/strict'
import { isAppPageUrl, externalUrlAction, isRiskyToOpen, settingsPatchProblem } from './src/main/linkPolicy.ts'

let failures = 0
function check(name, fn) {
  try {
    fn()
    console.log(`ok   ${name}`)
  } catch (err) {
    failures++
    console.log(`FAIL ${name}\n     ${err.message.split('\n').join('\n     ')}`)
  }
}

const pages = {
  files: { main: '/Applications/Freyja.app/Contents/Resources/app.asar/dist-renderer/index.html', island: '/Applications/Freyja.app/Contents/Resources/app.asar/dist-renderer/island.html' },
  devOrigin: null,
}

check('only the app page itself may call the preload API', () => {
  assert.ok(isAppPageUrl('file:///Applications/Freyja.app/Contents/Resources/app.asar/dist-renderer/index.html?backdrop=1#x', 'main', pages))
  assert.ok(isAppPageUrl('file:///Applications/Freyja.app/Contents/Resources/app.asar/dist-renderer/island.html', 'island', pages))
  for (const foreign of [
    'file:///Users/me/Downloads/evil.html', // a dropped file the window navigated to
    'file:///Applications/Freyja.app/Contents/Resources/app.asar/dist-renderer/island.html', // the island page in the main window
    'http://127.0.0.1:5555/a/token/index.html', // an artifact preview
    'freyja-widget://w/abc', // a widget
    'about:srcdoc',
    'https://example.com/',
  ]) {
    assert.ok(!isAppPageUrl(foreign, 'main', pages), foreign)
  }
  const dev = { ...pages, devOrigin: 'http://localhost:5179' }
  assert.ok(isAppPageUrl('http://localhost:5179/', 'main', dev))
  assert.ok(!isAppPageUrl('http://localhost:5180/', 'main', dev))
})

check('links reach the OS only as web, mail or settings links', () => {
  assert.deepEqual(externalUrlAction('https://example.com/a'), { action: 'open', url: 'https://example.com/a' })
  assert.equal(externalUrlAction('mailto:a@b.c', { mailto: true }).action, 'open')
  assert.equal(externalUrlAction('mailto:a@b.c').action, 'deny')
  assert.equal(
    externalUrlAction('x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility', { systemSettings: true }).action,
    'open',
  )
  for (const bad of [
    'file:///Applications/Calculator.app',
    'file:///Users/me/Downloads/run.command',
    'smb://attacker.example/share',
    'javascript:alert(1)',
    'vscode://file/x',
    'x-apple.systempreferences:com.apple.preference.general',
  ]) {
    assert.equal(externalUrlAction(bad, { mailto: true, systemSettings: true }).action, 'deny', bad)
  }
  assert.deepEqual(externalUrlAction('file:///Users/me/report.md', { fileReveal: true }), { action: 'reveal', path: '/Users/me/report.md' })
})

check('a file the OS would run is revealed, not opened', () => {
  const file = (mode) => ({ isDirectory: () => false, mode })
  const dir = { isDirectory: () => true, mode: 0o755 }
  assert.ok(isRiskyToOpen('/Users/me/x.command', file(0o644)))
  assert.ok(isRiskyToOpen('/Users/me/tool', file(0o755)))
  assert.ok(isRiskyToOpen('/Applications/Evil.app', dir))
  assert.ok(!isRiskyToOpen('/Users/me/report.md', file(0o644)))
  assert.ok(!isRiskyToOpen('/Users/me/project', dir))
})

check('the settings IPC changes only what the app screens change', () => {
  assert.equal(settingsPatchProblem({ permissions: { autoApprove: 'low' }, island: { enabled: true } }), null)
  assert.equal(settingsPatchProblem({ computer: { enabled: true, wizardState: 'done' } }), null)
  assert.ok(settingsPatchProblem({ computer: { blocklist: [] } }))
  assert.ok(settingsPatchProblem({ computer: { allowlist: ['com.apple.keychainaccess'] } }))
  assert.ok(settingsPatchProblem({ version: 2 }))
  assert.ok(settingsPatchProblem(null))
})

if (failures) {
  console.log(`\n${failures} failed`)
  process.exit(1)
}
console.log('\nall passed')
