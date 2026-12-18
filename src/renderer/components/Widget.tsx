import React, { useEffect, useMemo, useRef, useState } from 'react'
import { buildWidgetHtml } from '../widgetRuntime'
import { useHarness } from '../state/store'
import { getEffectiveTheme, useEffectiveTheme } from '../lib/theme'

/** Mount a generative-UI widget in a sandboxed iframe — chromeless by
 *  default so the widget content floats directly in the message
 *  stream, matching Claude Desktop's "Imagine" rendering style.
 *
 *  The document is served by the main process on its own scheme
 *  (src/main/widgetServer.ts) under the widget content policy, and the
 *  iframe is sandboxed with `allow-scripts` only: no `allow-same-origin`
 *  (an opaque origin, so no reach into the parent's storage or DOM) and
 *  no `allow-popups`. All cross-frame messaging is via `postMessage`. We
 *  identity-check `event.source === iframe.contentWindow` on every
 *  inbound message — origin checks are useless under opaque origin.
 *
 *  A widget can ask, never act: a `ui/message` shows the text in a strip
 *  and is sent only when the owner clicks send, as text alone (the draft
 *  and queued files stay in the composer). A `ui/open-link` shows a strip
 *  too, and the link opens through the main process's link gate.
 *
 *  The iframe's height is owned by the iframe itself: it reports its
 *  content height via `ui/resize` and we mirror it on the
 *  `<iframe height>` attribute. Avoids nested scrollers, which is a
 *  documented runtime constraint.
 *
 *  `chromeless` is the default. Set it false only if you need the
 *  debug header strip (kind / live / title) — e.g. inside a tool
 *  inspector. The normal in-chat rendering should always be
 *  chromeless. */
export function Widget({
  toolCallId,
  title,
  code,
  kind,
  loadingMessages,
  isStreaming,
  chromeless = true,
}: {
  toolCallId: string
  title: string
  code: string
  kind: 'html' | 'svg'
  loadingMessages: string[]
  isStreaming: boolean
  chromeless?: boolean
}) {
  const iframeRef = useRef<HTMLIFrameElement>(null)
  const [iframeHeight, setIframeHeight] = useState<number>(80)
  const [ready, setReady] = useState(false)
  const [linkConfirm, setLinkConfirm] = useState<string | null>(null)
  const [promptConfirm, setPromptConfirm] = useState<string | null>(null)
  const sendMessage = useHarness((s) => s.sendMessage)

  // Build the srcdoc only once per (code, kind, title) tuple. Mounting
  // a fresh srcdoc resets the iframe, so we want it stable across
  // renders unrelated to the widget content.
  const srcdoc = useMemo(() => {
    if (isStreaming) return null
    // The theme at build time is deliberately not a dependency: a flip
    // later is sent as `ui/theme` (below) so the widget keeps its state.
    return buildWidgetHtml({ title, code, kind, loadingMessages, theme: getEffectiveTheme() })
  }, [isStreaming, title, code, kind, loadingMessages])

  // The main process serves the document on its own scheme, so the widget
  // gets the widget policy instead of inheriting the app page's strict one.
  // Outside the app (tests) there is no server, and srcdoc stands in.
  const [frameUrl, setFrameUrl] = useState<string | null>(null)
  const [serveFailed, setServeFailed] = useState(false)
  const api = (window as any).harness
  const canServe = typeof api?.widgetServe === 'function'
  useEffect(() => {
    setFrameUrl(null)
    setServeFailed(false)
    if (!srcdoc || !canServe) return
    let cancelled = false
    api
      .widgetServe(srcdoc)
      .then((r: { ok: boolean; url?: string }) => {
        if (cancelled) return
        if (r?.ok && r.url) setFrameUrl(r.url)
        else setServeFailed(true)
      })
      .catch(() => {
        if (!cancelled) setServeFailed(true)
      })
    return () => {
      cancelled = true
    }
  }, [srcdoc, canServe])

  // Re-skin a mounted widget when the shell flips between dark and light.
  const theme = useEffectiveTheme()
  useEffect(() => {
    const win = iframeRef.current?.contentWindow
    if (!win || !ready) return
    try {
      win.postMessage({ type: 'ui/theme', theme }, '*')
    } catch {
      /* iframe torn down mid-flip */
    }
  }, [theme, ready])

  // Cycle loading messages while we wait for `ui/ready`. Defaults to
  // a generic shimmer when the agent didn't pass any.
  const [loadingIdx, setLoadingIdx] = useState(0)
  useEffect(() => {
    if (ready || !loadingMessages.length) return
    const id = window.setInterval(
      () => setLoadingIdx((i) => (i + 1) % loadingMessages.length),
      1200,
    )
    return () => window.clearInterval(id)
  }, [ready, loadingMessages.length])

  // postMessage handler.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const iframe = iframeRef.current
      if (!iframe || event.source !== iframe.contentWindow) return
      const data = event.data
      if (!data || typeof data !== 'object') return
      switch ((data as { type?: string }).type) {
        case 'ui/ready':
          setReady(true)
          break
        case 'ui/resize': {
          const h = Number((data as { height?: unknown }).height)
          if (Number.isFinite(h) && h > 0) {
            setIframeHeight(Math.min(2000, Math.max(40, Math.round(h))))
          }
          break
        }
        case 'ui/message': {
          // Never sent on the widget's word alone: the owner clicks send.
          const text = String((data as { text?: unknown }).text ?? '').trim().slice(0, 4000)
          if (text) setPromptConfirm(text)
          break
        }
        case 'ui/open-link': {
          const url = String((data as { url?: unknown }).url ?? '').trim()
          if (url) setLinkConfirm(url)
          break
        }
        default:
          break
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [])

  const containerClass = chromeless
    ? 'my-2 animate-fade-in'
    : 'my-3 overflow-hidden rounded-md border border-white/[0.06] bg-white/[0.015] animate-fade-in'

  return (
    <div className={containerClass}>
      {!chromeless && (
        <header className="flex items-center justify-between gap-3 border-b border-white/[0.04] bg-black/[0.18] px-3 py-1.5">
          <div className="flex items-center gap-2 font-mono text-[10px] uppercase tracking-[0.18em] text-fg-3">
            <span aria-hidden>◰</span>
            <span>widget</span>
            <span className="text-fg-4">·</span>
            <span className="normal-case tracking-normal text-fg-1">{title}</span>
          </div>
          <span className="font-mono text-[10px] tabular-nums text-fg-4">
            {kind}
            {ready && !isStreaming ? ' · live' : ''}
          </span>
        </header>
      )}

      {serveFailed ? (
        <div className="my-2 font-mono text-[10.5px] text-fg-3">widget could not be shown</div>
      ) : srcdoc && (frameUrl || !canServe) ? (
        <iframe
          ref={iframeRef}
          title={title}
          {...(frameUrl ? { src: frameUrl } : { srcDoc: srcdoc })}
          /* allow-scripts only. No allow-same-origin: the frame gets an
             opaque origin, so it cannot reach the parent's storage or DOM.
             No allow-popups: links go through the strip below. */
          sandbox="allow-scripts"
          style={{
            display: 'block',
            width: '100%',
            height: ready ? `${iframeHeight}px` : '64px',
            border: 'none',
            background: 'transparent',
            // Must match the document inside: when the frame element and
            // the embedded page disagree on colour scheme, Chromium paints
            // the frame opaque (a white slab under the light shell).
            colorScheme: theme,
            transition: 'height 200ms cubic-bezier(0.16, 1, 0.3, 1)',
          }}
        />
      ) : (
        <ChromelessLoader label={loadingMessages[loadingIdx] || 'Composing widget…'} />
      )}

      {promptConfirm && (
        <ConfirmStrip
          lead="send to chat →"
          text={promptConfirm}
          action="send"
          onCancel={() => setPromptConfirm(null)}
          onConfirm={() => {
            void sendMessage(promptConfirm, { keepComposer: true })
            setPromptConfirm(null)
          }}
        />
      )}
      {linkConfirm && (
        <ConfirmStrip
          lead="open link →"
          text={linkConfirm}
          action="open"
          onCancel={() => setLinkConfirm(null)}
          onConfirm={() => {
            // The main process opens web and mail links only.
            void (window as any).harness?.openExternal?.(linkConfirm)
            setLinkConfirm(null)
          }}
        />
      )}
    </div>
  )
}

/** Skinny loading shimmer matched to chromeless widget alignment.
 *  Centered label + a thin animated progress strip below it. */
function ChromelessLoader({ label }: { label: string }) {
  return (
    <div className="flex h-[64px] items-center justify-center px-4 opacity-80">
      <div className="flex w-full max-w-[360px] flex-col gap-1.5">
        <div className="text-center font-mono text-[10.5px] tracking-[0.08em] text-fg-3">
          {label}
        </div>
        <div className="relative h-[2px] w-full overflow-hidden rounded-full bg-white/[0.04]">
          <div
            className="absolute inset-y-0 left-0 w-1/3 rounded-full animate-shimmer"
            style={{
              backgroundImage:
                'linear-gradient(90deg, transparent 0%, rgb(var(--accent-rgb) / 0.55) 50%, transparent 100%)',
              backgroundSize: '200% 100%',
            }}
          />
        </div>
      </div>
    </div>
  )
}

/** Inline confirm strip for what a widget asks: a message to send
 *  (`sendPrompt`, a form submit) or a link to open (`openLink`, an
 *  `<a href>`). Agent-written content can say anything, so the owner
 *  reads it and clicks before it goes anywhere. */
function ConfirmStrip({
  lead,
  text,
  action,
  onConfirm,
  onCancel,
}: {
  lead: string
  text: string
  action: string
  onConfirm: () => void
  onCancel: () => void
}) {
  return (
    <div className="mt-2 flex items-center justify-between gap-3 rounded-md border border-white/[0.06] bg-black/[0.18] px-3 py-2 font-mono text-[11px]">
      <div className="line-clamp-3 min-w-0 flex-1 break-words text-fg-2" title={text}>
        <span className="text-fg-3">{lead}</span>{' '}
        <span className="text-fg-1">{text}</span>
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <button
          type="button"
          onClick={onCancel}
          className="rounded border border-white/[0.06] px-2 py-0.5 text-[10px] uppercase tracking-[0.18em] text-fg-3 transition hover:bg-white/[0.04] hover:text-fg-1"
        >
          cancel
        </button>
        <button
          type="button"
          onClick={onConfirm}
          className="rounded border border-accent/[0.30] bg-accent/[0.10] px-2 py-0.5 text-[10px] uppercase tracking-[0.18em] text-accent transition hover:bg-accent/[0.18]"
        >
          {action}
        </button>
      </div>
    </div>
  )
}
