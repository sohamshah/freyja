// Markup from tools, files and models never runs in the app window. The app
// window holds the whole preload API, so one event handler that runs there
// controls the machine. Run from the repo root:
//   npx tsx test-untrusted-markup.mjs
// Needs jsdom (not a project dependency):  npm i --no-save jsdom

import assert from 'node:assert/strict'
import { createElement } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'

let JSDOM
try {
  ({ JSDOM } = await import('jsdom'))
} catch {
  console.error('jsdom not found — run:  npm i --no-save jsdom')
  process.exit(2)
}
const dom = new JSDOM('<!doctype html><body></body>')
globalThis.window = dom.window
globalThis.document = dom.window.document
globalThis.IS_REACT_ACT_ENVIRONMENT = false

// An SVG that runs script the moment it becomes live DOM.
const EVIL_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" onload="window.__pwned=1">' +
  '<image href="x" onerror="window.__pwned=1"/></svg>'

window.harness = {
  sendCommand: async () => ({ ok: true }),
  artifactRead: async () => ({ ok: true, content: EVIL_SVG, binary: null, mimeType: 'image/svg+xml', size: EVIL_SVG.length }),
  artifactServeUrl: async () => ({ ok: false }),
}

const { ToolResultImages } = await import('./src/renderer/components/ToolCallChip.tsx')
const { ArtifactPreview } = await import('./src/renderer/components/ArtifactPreview.tsx')
const { renderMarkdown } = await import('./src/renderer/lib/markdown.ts')

let failures = 0
async function check(name, fn) {
  try {
    await fn()
    console.log(`ok   ${name}`)
  } catch (err) {
    failures++
    console.log(`FAIL ${name}\n     ${err.message.split('\n').join('\n     ')}`)
  }
}

async function mount(element, settle = 0) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const root = createRoot(host)
  flushSync(() => root.render(element))
  if (settle) await new Promise((r) => setTimeout(r, settle))
  return { host, done: () => { root.unmount(); host.remove() } }
}

function assertInert(host) {
  assert.equal(host.querySelector('svg [onerror], svg[onload], [onload], [onerror]'), null, host.innerHTML)
  const img = host.querySelector('img[src^="data:image/svg+xml"]')
  assert.ok(img, `no <img> carries the SVG: ${host.innerHTML.slice(0, 300)}`)
}

await check('a tool result SVG renders as an image, not live markup', async () => {
  const image = {
    pngBase64: Buffer.from(EVIL_SVG).toString('base64'),
    mimeType: 'image/svg+xml',
    width: 10,
    height: 10,
    takenAt: 1,
  }
  const { host, done } = await mount(createElement(ToolResultImages, { images: [image], toolCallId: 't1' }))
  assertInert(host)
  done()
})

await check('an SVG artifact renders as an image, not live markup', async () => {
  const { host, done } = await mount(createElement(ArtifactPreview, { path: '/tmp/x.svg', fileType: 'svg' }), 50)
  assertInert(host)
  done()
})

await check('markdown keeps only safe link schemes', async () => {
  for (const bad of ['javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'java\tscript:alert(1)', 'data:text/html,x', 'smb://host/share', 'vbscript:x']) {
    const html = renderMarkdown(`[click](${bad})`)
    assert.ok(!html.includes('<a '), `${bad} became a link: ${html}`)
  }
  for (const good of ['https://example.com/a?b=1&c=2', 'mailto:a@b.c', 'file:///Users/me/report.md', '/Users/me/report.md']) {
    assert.ok(renderMarkdown(`[ok](${good})`).includes('<a '), good)
  }
})

assert.equal(window.__pwned, undefined, 'a handler ran')
if (failures) {
  console.log(`\n${failures} failed`)
  process.exit(1)
}
console.log('\nall passed')
