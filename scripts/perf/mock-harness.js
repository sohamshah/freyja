// Stand-in for the Electron preload's window.harness. Serves real session
// files from ~/.freyja/sessions through the harness server and records what
// the renderer tries to persist, so a profiling run sees the same data and
// the same save traffic as the app.
;(() => {
  const listeners = new Set()
  const stats = {
    sessionSave: [], // { id, cloneMs, at }
    sessionIndexSave: [], // { rows, cloneMs, at }
    sessionIndexPatch: [], // { rows, keep, cloneMs, at }
    commands: [],
    metricsCalls: [], // the window start each compactionMetrics call asked for
  }
  window.__harnessStats = stats
  window.__emit = (events) => {
    for (const ev of Array.isArray(events) ? events : [events]) {
      for (const l of listeners) {
        try { l(ev) } catch (err) { console.error('[mock] listener error', err) }
      }
    }
  }
  // Electron's ipcRenderer.invoke serializes the payload synchronously on
  // the renderer main thread (V8 ValueSerializer). structuredClone runs the
  // same serializer plus a deserialize, so it is an upper bound on the cost.
  const emulateIpc = (payload) => {
    const t0 = performance.now()
    try { structuredClone(payload) } catch { /* ignore */ }
    return performance.now() - t0
  }
  const base = {
    onEvent(listener) {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    async sendCommand(cmd) {
      stats.commands.push(cmd?.type)
      return { ok: true }
    },
    async getMode() { return 'live' },
    getZoomFactor() { return 1 },
    async sessionList() {
      const r = await fetch('/__sessions/_index.json')
      const j = await r.json()
      return { ok: true, sessions: j.sessions }
    },
    async sessionLoad(id) {
      const t0 = performance.now()
      const r = await fetch(`/__sessions/${id}.json`)
      if (!r.ok) return { ok: false, error: 'not found' }
      const text = await r.text()
      const t1 = performance.now()
      const session = JSON.parse(text)
      const t2 = performance.now()
      ;(stats.loads = stats.loads || []).push({ id, fetchMs: Math.round(t1 - t0), parseMs: Math.round(t2 - t1), mb: +(text.length / 1e6).toFixed(1), at: Math.round(t0) })
      return { ok: true, session }
    },
    async sessionSave(payload) {
      const cloneMs = emulateIpc(payload)
      stats.sessionSave.push({ id: payload?.id, cloneMs, at: performance.now() })
      return { ok: true, bytes: 0, durationMs: 0 }
    },
    async sessionIndexSave(rows) {
      const cloneMs = emulateIpc(rows)
      stats.sessionIndexSave.push({ rows: rows?.length, cloneMs, at: performance.now() })
      return { ok: true, bytes: 0, durationMs: 0 }
    },
    async sessionIndexPatch(payload) {
      const cloneMs = emulateIpc(payload)
      stats.sessionIndexPatch.push({ rows: payload?.rows?.length, keep: payload?.keep?.length, cloneMs, at: performance.now() })
      return { ok: true, bytes: 0, missing: [] }
    },
    async settingsGet() { return { ok: false } },
    // The app serves widgets from main on their own scheme; the harness
    // server stands in for it (check-ui.mjs).
    async widgetServe(html) {
      const r = await fetch('/__widget', { method: 'POST', body: html })
      return r.ok ? { ok: true, url: (await r.json()).url } : { ok: false }
    },
    async getAppInfo() { return { version: 'harness' } },
    // Forty days of telemetry, one LLM call an hour across three sessions;
    // main answers with the rows at or after the window start it is given.
    async compactionMetrics(sinceTs) {
      stats.metricsCalls.push(typeof sinceTs === 'number' ? sinceTs : null)
      const now = Date.now() / 1000
      const rows = []
      for (let h = 40 * 24; h > 0; h--) {
        // Half an hour off each window's edge: the dashboard's cutoff is
        // taken a few ms after this, and a row on the edge then fell out.
        const ts = now - h * 3600 + 1800
        if (typeof sinceTs !== 'number' || ts >= sinceTs) {
          rows.push({ type: 'llm_call_metric', ts, session_id: `s${h % 3}`, model: 'claude-opus-5-5', cost_usd: 0.01, input_tokens: 1000, output_tokens: 100 })
        }
      }
      return { ok: true, rows }
    },
  }
  window.harness = new Proxy(base, {
    get(target, prop) {
      if (prop in target) return target[prop]
      if (typeof prop === 'symbol') return undefined
      // The preload's event subscriptions (onVoiceToggle, …) return an
      // unsubscribe function, which the app calls on cleanup.
      if (/^on[A-Z]/.test(prop)) return () => () => {}
      // The palette reads a clipboard description, not an error object.
      if (prop === 'paletteClipboard') return async () => ({ kind: 'empty' })
      return async () => ({ ok: false, error: 'harness: not mocked', rows: [], sessions: [] })
    },
  })
})()
