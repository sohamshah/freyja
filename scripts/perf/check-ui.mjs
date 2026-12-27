// UI behaviour checks on the built renderer, with the mock bridge and
// synthetic sessions (nothing reads or writes ~/.freyja):
//   npx vite build --outDir "$PWD/scripts/perf/out/dist" --minify false --emptyOutDir
//   node scripts/perf/check-ui.mjs [--dist scripts/perf/out/dist]
// Covers: delete the session on screen, the delete confirm, Esc on the row
// menu, a rename with a space, Esc with ⌘K over the dashboard, the
// permission prompt above the dashboard, and a message that starts with a
// path. Screenshots land in out/ui-shots.
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'
import { chromium } from 'playwright-core'

const HERE = path.dirname(new URL(import.meta.url).pathname)
const distArg = process.argv.indexOf('--dist')
const DIST = path.resolve(distArg > 0 ? process.argv[distArg + 1] : path.join(HERE, 'out/dist'))
const SESS = path.join(HERE, 'out/ui-sessions')
const SHOTS = path.join(HERE, 'out/ui-shots')
const MOCK = path.join(HERE, 'mock-harness.js')
fs.rmSync(SESS, { recursive: true, force: true })
fs.mkdirSync(SESS, { recursive: true })
fs.mkdirSync(SHOTS, { recursive: true })

const now = Date.now()
const slice = (text) => ({
  messages: [
    { id: `u-${text}`, role: 'user', parts: [{ type: 'text', text: `question about ${text}` }], createdAt: now - 60000 },
    { id: `a-${text}`, role: 'assistant', parts: [{ type: 'text', text: `answer about ${text}` }], createdAt: now - 50000 },
  ],
  currentStreamingMessageId: null, currentTurnId: null, thinking: '', isStreaming: false,
  toolCalls: {}, toolCallOrder: [], fileChanges: [], subagents: {}, subagentOrder: [],
  usage: {
    currentContextTokens: 0, totalInputTokens: 0, totalOutputTokens: 0, totalCacheReadTokens: 0,
    totalCacheWriteTokens: 0, totalCost: 0, lastTurnInputTokens: 0, lastTurnOutputTokens: 0, contextWindow: 200000,
  },
  systemEvents: [], kanbanCards: {}, busMessages: [], inboxEvents: [], artifacts: [], widgets: {},
  autoDispatchEnabled: false, model: 'claude-sonnet-5-5', reasoningLevel: 'medium', coordinationStrategy: 'bus', runtime: 'native',
})
const titles = ['Alpha research', 'Beta deploy', 'Gamma notes', 'Delta review']
const metas = titles.map((title, i) => ({
  version: 1, id: `session-${title.split(' ')[0].toLowerCase()}`, title, model: 'claude-sonnet-5-5',
  reasoningLevel: 'medium', coordinationStrategy: 'bus', workspace: '~/', createdAt: now - 1e6,
  updatedAt: now - i * 60000, messageCount: 2, totalInputTokens: 0, totalOutputTokens: 0, cacheReadTokens: 0, totalCost: 0,
}))
fs.writeFileSync(path.join(SESS, '_index.json'), JSON.stringify({ sessions: metas }))
for (const m of metas) fs.writeFileSync(path.join(SESS, `${m.id}.json`), JSON.stringify({ ...m, slice: slice(m.title) }))

// The built pages carry the app's content policy. The harness serves them
// over http and its mock bridge fetches sessions and widgets from this
// server, so it adds 'self' to connect-src and frame-src; nothing else in
// the policy changes.
const widgets = new Map()
const harnessPolicy = (html) =>
  html.replace(/connect-src /, "connect-src 'self' ").replace(/frame-src /, "frame-src 'self' ")
const server = http.createServer((req, res) => {
  if (req.method === 'POST' && req.url === '/__widget') {
    let body = ''
    req.on('data', (c) => { body += c })
    req.on('end', () => {
      const id = String(widgets.size + 1)
      widgets.set(id, body)
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ url: `/__widget/${id}` }))
    })
    return
  }
  if (req.url.startsWith('/__widget/')) {
    const html = widgets.get(req.url.slice('/__widget/'.length))
    res.writeHead(html ? 200 : 404, { 'content-type': 'text/html; charset=utf-8' })
    res.end(html ?? '')
    return
  }
  const u = decodeURIComponent(req.url.split('?')[0])
  const f = u.startsWith('/__sessions/') ? path.join(SESS, u.slice(12)) : path.join(DIST, u === '/' ? 'index.html' : u)
  fs.readFile(f, (e, d) => {
    if (e) { res.writeHead(404); res.end(); return }
    const ext = path.extname(f)
    res.writeHead(200, { 'content-type': { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.json': 'application/json' }[ext] || 'application/octet-stream' })
    res.end(ext === '.html' ? harnessPolicy(d.toString()) : d)
  })
})
await new Promise((r) => server.listen(0, '127.0.0.1', r))
const browser = await chromium.launch({ executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless: true })
const ctx = await browser.newContext({ viewport: { width: 1400, height: 860 } })
await ctx.addInitScript({ path: MOCK })
// Every content-policy violation the page hits, for the CSP checks below.
await ctx.addInitScript(() => {
  window.__csp = []
  document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(`${e.effectiveDirective} ${e.blockedURI}`))
})
const page = await ctx.newPage()
const errors = []
page.on('pageerror', (e) => errors.push(String(e)))

let failures = 0
const check = (name, ok, detail = '') => {
  console.log(`${ok ? '  ok  ' : '  FAIL'} ${name}${detail ? `  (${detail})` : ''}`)
  if (!ok) failures++
}
const shot = (name) => page.screenshot({ path: path.join(SHOTS, `${name}.png`) })
const row = (title) => page.locator('[data-session-id]').filter({ hasText: title }).first()
const activeTitle = () => page.evaluate(() => {
  return document.querySelector('[data-session-id] button.ring-hairline')?.textContent ?? ''
})
const commands = () => page.evaluate(() => window.__harnessStats.commands.slice())

await page.goto(`http://127.0.0.1:${server.address().port}/`)
await row('Alpha research').waitFor({ timeout: 60000 })
await page.waitForTimeout(2500)

// View Beta, then Alpha: deleting Alpha should land back on Beta.
await row('Beta deploy').locator('button').first().click()
await page.waitForTimeout(600)
await row('Alpha research').locator('button').first().click()
await page.waitForTimeout(600)
check('Alpha is on screen', (await activeTitle()).includes('Alpha research'))

await row('Alpha research').hover()
await row('Alpha research').locator('[title="More options"]').click()
await page.waitForTimeout(200)
await shot('1-menu-on-active')
const del = page.getByRole('button', { name: 'Delete', exact: true })
check('Delete shows in the menu of the session on screen', await del.isVisible())
// Escape closes the menu.
await page.keyboard.press('Escape')
await page.waitForTimeout(200)
check('Escape closes the menu', !(await del.isVisible()))

await row('Alpha research').hover()
await row('Alpha research').locator('[title="More options"]').click()
await page.waitForTimeout(200)
await page.getByRole('button', { name: 'Delete', exact: true }).click()
await page.waitForTimeout(200)
const confirm = page.getByRole('button', { name: 'Confirm delete' })
check('first click asks to confirm', await confirm.isVisible())
check('nothing deleted yet', (await row('Alpha research').count()) === 1)
await shot('2-confirm')
await confirm.click()
await page.waitForTimeout(1200)
await shot('3-after-delete')
check('Alpha row is gone', (await page.locator('[data-session-id]').filter({ hasText: 'Alpha research' }).count()) === 0)
check('view moved to Beta (the previous session)', (await activeTitle()).includes('Beta deploy'), await activeTitle())
const cmds = await commands()
check('bridge was told to delete', cmds.includes('delete_session'), cmds.slice(-4).join(','))
const shown = await page.evaluate(() => document.body.innerText.includes('answer about Beta deploy'))
check('Beta transcript is on screen', shown)

// Rename a session that is not on screen, with a space in the name.
await row('Gamma notes').click({ button: 'right' })
await page.waitForTimeout(200)
await page.getByRole('button', { name: 'Rename', exact: true }).click()
await page.waitForTimeout(200)
await page.keyboard.press('Meta+A')
await page.keyboard.type('Gamma two words')
await page.keyboard.press('Enter')
await page.waitForTimeout(600)
check('rename kept the space', (await page.locator('[data-session-id]').filter({ hasText: 'Gamma two words' }).count()) === 1)
check('typing a space did not switch session', (await activeTitle()).includes('Beta deploy'), await activeTitle())
await shot('4-after-rename')


// ⌘K over the dashboard: Esc closes only ⌘K.
await page.keyboard.press('Meta+o')
await page.waitForTimeout(800)
const dashOpen = () => page.evaluate(() => document.body.innerText.toLowerCase().includes('mission dashboard'))
check('dashboard opens', await dashOpen())
await page.keyboard.press('Meta+k')
await page.waitForTimeout(500)
const paletteOpen = () => page.evaluate(() => !!document.querySelector('.z-\\[60\\]'))
check('⌘K opens over it', await paletteOpen())
await page.keyboard.press('Escape')
await page.waitForTimeout(400)
check('Esc closes ⌘K', !(await paletteOpen()))
check('…and the dashboard stays', await dashOpen())
await shot('5-dashboard-after-esc')

// A permission request while the dashboard is open shows on top of it.
await page.evaluate(() => window.__emit({ type: 'permission_request', requestId: 'perm-1', sessionId: 'session-beta', level: 'high', prompt: 'rm -rf build/', reason: 'cleanup' }))
await page.waitForTimeout(600)
const promptOnTop = await page.evaluate(() => {
  const label = [...document.querySelectorAll('span')].find((el) => el.textContent === 'permission required')
  if (!label) return 'no prompt'
  const r = label.getBoundingClientRect()
  const hit = document.elementFromPoint(r.left + 4, r.top + r.height / 2)
  return hit && label.closest('.fixed').contains(hit) ? 'top' : `covered by ${hit?.className}`
})
check('permission prompt is on top of the dashboard', promptOnTop === 'top', promptOnTop)
await shot('6-permission-over-dashboard')
await page.waitForTimeout(500) // past the 400 ms guard
await page.keyboard.press('Escape')
await page.waitForTimeout(400)
const afterDeny = await commands()
check('Esc denies the request', afterDeny.includes('permission_response'), afterDeny.slice(-3).join(','))
check('…and the dashboard stays', await dashOpen())
await page.keyboard.press('Escape')
await page.waitForTimeout(400)
check('a second Esc closes the dashboard', !(await dashOpen()))

// A message that starts with a path is sent, not erased.
const box = page.locator('textarea[placeholder*="mention files"]')
await box.click()
await box.fill('/Users/me/app/log.txt shows a crash, why?')
await page.keyboard.press('Enter')
await page.waitForTimeout(600)
const sent = await commands()
check('a path-led message is sent', sent.includes('send_message'), sent.slice(-3).join(','))
const toastText = await page.evaluate(() => document.body.innerText)
check('no unknown-command toast', !/unknown command/i.test(toastText))
await shot('7-path-message')

// A mistyped command is held once with a suggestion; Enter again sends it.
const sendsBefore = (await commands()).filter((c) => c === 'send_message').length
await page.waitForTimeout(3500) // let the earlier toast clear
await box.click()
await box.fill('/compcat')
await page.keyboard.press('Enter')
await page.waitForTimeout(400)
const heldText = await page.evaluate(() => document.body.innerText)
check('a mistyped command is held, with a suggestion', /did you mean \/compact/i.test(heldText))
check('…and stays in the composer', (await box.inputValue()) === '/compcat', await box.inputValue())
check('…and is not sent', (await commands()).filter((c) => c === 'send_message').length === sendsBefore)
await page.keyboard.press('Enter')
await page.waitForTimeout(400)
check('Enter again sends it', (await commands()).filter((c) => c === 'send_message').length === sendsBefore + 1)
await shot('8-mistyped-command')

// Archived memories: opening the memory section asks for the full list, an
// archived one shows under "archived (N)", and Restore sends the command.
const memHead = page.locator('button.fold-head').filter({ hasText: /^memory/ })
await memHead.scrollIntoViewIfNeeded()
await memHead.click()
await page.waitForTimeout(400)
check('opening the memory section asks for every memory', (await commands()).includes('list_memories'))
const mem = (id, text, archived) => ({ id, scope: 'user', kind: 'preference', text, summary: text, tags: [], archived, updatedAt: Date.now() })
await page.evaluate((list) => window.__emit({ type: 'memories_snapshot', memories: list }), [
  mem('mem-kept', 'Prefer short answers.', false),
  mem('mem-gone', 'Use imperial units.', true),
])
await page.waitForTimeout(500)
const archivedToggle = page.getByRole('button', { name: 'archived (1)' })
check('an archived memory is counted under the list', await archivedToggle.isVisible())
await archivedToggle.click()
await page.waitForTimeout(400)
await page.getByRole('button', { name: /Use imperial units/ }).click()
await page.waitForTimeout(400)
await shot('9-archived-memory')
const restore = page.getByRole('button', { name: 'Restore', exact: true })
check('its inspector offers Restore', await restore.isVisible())
await restore.click()
await page.waitForTimeout(400)
check('Restore sends memory_restore', (await commands()).includes('memory_restore'))
await page.evaluate(() => window.__emit({ type: 'memory_edit_failed', id: 'mem-gone', action: 'memory_restore', error: 'that memory was not found' }))
await page.waitForTimeout(300)
check('a refused restore says so', /couldn't restore that memory/i.test(await page.evaluate(() => document.body.innerText)))
await page.keyboard.press('Escape')
await page.waitForTimeout(300)

// Content policy: the app page runs under its strict policy, a tool's SVG
// shows as an image without running, and a widget still runs its script
// in its own frame but cannot send a message without a click.
const sid = await page.evaluate(() => document.querySelector('[data-session-id] button.ring-hairline')?.closest('[data-session-id]')?.getAttribute('data-session-id'))
const widgetSendsBefore = (await commands()).filter((c) => c === "send_message").length
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40" onload="window.__pwned=1"><rect width="40" height="40" fill="red"/></svg>'
await page.evaluate(({ sid, svg }) => {
  window.__emit([
    { type: 'turn_start', sessionId: sid, turnId: 'turn-csp' },
    { type: 'tool_use_start', sessionId: sid, id: 't-svg', name: 'view_image' },
    { type: 'tool_input_end', sessionId: sid, id: 't-svg', toolName: 'view_image', arguments: { path: 'x.svg' } },
    { type: 'tool_result', sessionId: sid, id: 't-svg', preview: 'ok', isError: false, durationMs: 5,
      images: [{ dataBase64: btoa(svg), mimeType: 'image/svg+xml', width: 40, height: 40, label: 'svg result' }] },
    { type: 'tool_use_start', sessionId: sid, id: 't-widget', name: 'show_widget' },
    { type: 'tool_result', sessionId: sid, id: 't-widget', preview: 'ok', isError: false, durationMs: 5 },
    { type: 'widget_render', sessionId: sid, toolCallId: 't-widget', widget: { id: 'w1', title: 'probe', kind: 'html', createdAt: Date.now(),
      code: '<div style="height:180px">probe widget</div><script>parent.postMessage({ type: "ui/message", text: "from the widget" }, "*")</script>' } },
  ])
}, { sid, svg })
await page.waitForTimeout(2500)
await shot('10-csp-svg-widget')
check('a tool SVG never runs its handlers', (await page.evaluate(() => window.__pwned)) === undefined)
const widgetFrame = await page.evaluate(() => {
  const f = document.querySelector('iframe[title="probe"]')
  return f ? { src: f.getAttribute('src') || '', sandbox: f.getAttribute('sandbox'), h: f.getBoundingClientRect().height } : null
})
check('the widget is served on its own URL, sandboxed', !!widgetFrame && widgetFrame.src.startsWith('/__widget/') && widgetFrame.sandbox === 'allow-scripts', JSON.stringify(widgetFrame))
check('the widget script ran (it reported its height)', !!widgetFrame && widgetFrame.h > 100, JSON.stringify(widgetFrame))
check('its message waits for a click', (await commands()).filter((c) => c === "send_message").length === widgetSendsBefore &&
  (await page.evaluate(() => document.body.innerText.includes('from the widget'))))
const violations = await page.evaluate(() => window.__csp)
check('the app page hit no content-policy violations', violations.length === 0, violations.slice(0, 4).join(' | '))

// The metrics dashboard asks main for its window's rows, and only "all"
// asks for every row.
const metricsCalls = () => page.evaluate(() => window.__harnessStats.metricsCalls.slice())
const metricsEvents = () => page.evaluate(() => {
  const label = [...document.querySelectorAll('span.label')].find((el) => el.textContent === 'compaction metrics')
  return ((label?.nextElementSibling?.textContent || '').match(/([\d,]+) events ·/) || [])[1]
})
// The window filter's buttons, not the other "all" buttons on the page.
const windowButton = (name) =>
  page.locator(`xpath=//span[normalize-space()="window"]/following-sibling::div[1]/button[normalize-space()="${name}"]`)
await page.locator('button[title^="Open compaction metrics"]').click()
await page.waitForTimeout(600)
const firstAsk = (await metricsCalls()).at(-1)
const sevenDays = Date.now() / 1000 - 7 * 86400
check('metrics opens on a 7-day window from main', typeof firstAsk === 'number' && Math.abs(firstAsk - sevenDays) < 120, String(firstAsk))
check('…and shows that window\'s rows', (await metricsEvents()) === '168', await metricsEvents())
await windowButton('all').click()
await page.waitForTimeout(600)
check('"all" asks for every row', (await metricsCalls()).at(-1) === null, JSON.stringify((await metricsCalls()).slice(-2)))
check('…and shows them', (await metricsEvents()) === '960', await metricsEvents())
await windowButton('24h').click()
await page.waitForTimeout(600)
check('24h shows a day', (await metricsEvents()) === '24', await metricsEvents())
await page.keyboard.press('Escape')
await page.waitForTimeout(300)

const island = await ctx.newPage()
island.on('pageerror', (e) => errors.push(`island: ${e}`))
await island.goto(`http://127.0.0.1:${server.address().port}/island.html`)
await island.waitForTimeout(2500)
check('the island renders under the policy', await island.evaluate(() => (document.getElementById('root')?.childElementCount ?? 0) > 0))
const islandViolations = await island.evaluate(() => window.__csp)
check('the island hit no content-policy violations', islandViolations.length === 0, islandViolations.slice(0, 4).join(' | '))

check('no page errors', errors.length === 0, errors.slice(0, 3).join(' | '))
await browser.close()
server.close()
console.log(failures ? `\n${failures} failed` : '\nall passed')
process.exit(failures ? 1 : 0)
