import { useEffect, useMemo, useState } from 'react'
import { renderMarkdown } from '../lib/markdown'
import { openLocalFile } from '../lib/openLocalFile'
import { textRows } from '../lib/textRows'
import { useVirtualList } from '../lib/useVirtualList'
import { ArtifactPartBar, formatBytes, type ArtifactPartRequest } from './ArtifactPartBar'
import type { ArtifactReadResult } from '@shared/events'

/**
 * Artifact preview renderers. One dispatcher + specialized renderers per
 * file type. Inspired by Zed/Glass's per-type preview crates
 * (markdown_preview, svg_preview, csv_preview, image_viewer).
 *
 * Each renderer is responsible for its own loading/error state and tries
 * to make the content beautiful in-app instead of punting to "open
 * externally". Plain text fallback catches everything else.
 */

/**
 * Resolve an artifact to a URL on the main process's local preview origin.
 *
 * Returns `undefined` while resolving and `null` if the origin is unavailable,
 * so callers can tell "not yet" from "fall back to a static preview".
 */
function useServedUrl(path: string): string | null | undefined {
  const [url, setUrl] = useState<string | null | undefined>(undefined)
  useEffect(() => {
    let cancelled = false
    const api = (window as any).harness
    if (!api?.artifactServeUrl) {
      setUrl(null)
      return
    }
    setUrl(undefined)
    api
      .artifactServeUrl(path)
      .then((r: { ok: boolean; url?: string }) => {
        if (!cancelled) setUrl(r?.ok && r.url ? r.url : null)
      })
      .catch(() => {
        if (!cancelled) setUrl(null)
      })
    return () => {
      cancelled = true
    }
  }, [path])
  return url
}

export function ArtifactPreview({
  path,
  fileType,
}: {
  path: string
  fileType: string
}) {
  const [loaded, setLoaded] = useState<
    | { path: string; kind: 'error'; message: string }
    | { path: string; kind: 'ready'; result: ArtifactReadResult }
    | null
  >(null)
  // Which part of a very large text file is shown.
  const [request, setRequest] = useState<{ path: string; part: ArtifactPartRequest } | null>(null)
  const part = request?.path === path ? request.part : undefined

  useEffect(() => {
    let cancelled = false
    const api = (window as any).harness
    if (!api?.artifactRead) {
      setLoaded({ path, kind: 'error', message: 'Artifact IPC unavailable' })
      return
    }
    setLoaded(null)
    api.artifactRead(path, part).then((result: ArtifactReadResult) => {
      if (cancelled) return
      if (!result.ok) {
        setLoaded({ path, kind: 'error', message: result.error ?? 'Unknown error' })
      } else {
        setLoaded({ path, kind: 'ready', result })
      }
    })
    return () => {
      cancelled = true
    }
  }, [path, part])

  // On the first render after the selection moves, what is loaded is still the
  // last file. Drawing it as the new file's type can freeze the window: a large
  // JSON file read as a CSV is one row of millions of columns.
  if (!loaded || loaded.path !== path) {
    return <LoadingPane />
  }
  if (loaded.kind === 'error') {
    return <ErrorPane message={loaded.message} path={path} />
  }

  const { result } = loaded
  const ft = fileType.toLowerCase()

  // Bytes are loaded from the local preview origin, never carried as base64
  // through IPC: a base64 blob cannot seek, and a whole file would go through
  // the renderer's memory. So a file of any size opens.
  if (result.mimeType.startsWith('video/')) {
    return <VideoRenderer path={path} mimeType={result.mimeType} size={result.size} />
  }
  if (result.mimeType.startsWith('audio/')) {
    return <AudioRenderer path={path} mimeType={result.mimeType} size={result.size} />
  }
  if (result.mimeType === 'application/pdf') {
    return <PdfRenderer path={path} size={result.size} />
  }

  if (result.binary) {
    if (result.mimeType.startsWith('image/')) {
      return (
        <ImageRenderer
          mimeType={result.mimeType}
          path={path}
          size={result.size}
          modifiedAt={result.modifiedAt}
        />
      )
    }
    return <BinaryFallback path={path} size={result.size} mimeType={result.mimeType} />
  }

  const content = result.content ?? ''

  if (result.part) {
    // Too long to load whole, so there is no complete document to format.
    if (ft === 'svg') {
      return (
        <ImageRenderer mimeType={result.mimeType} path={path} size={result.size} modifiedAt={result.modifiedAt} />
      )
    }
    if (ft === 'html' || ft === 'htm') return <HtmlRenderer path={path} />
    return (
      <div className="flex h-full flex-col">
        <ArtifactPartBar
          size={result.size}
          part={result.part}
          onPart={(next) => setRequest({ path, part: next })}
        />
        <WindowedText key={result.part.start} content={content} firstLine={result.part.firstLine} />
      </div>
    )
  }

  // Route to specialized renderer by file type
  if (ft === 'md' || ft === 'markdown') return <MarkdownRenderer content={content} />
  if (ft === 'svg') return <SvgRenderer content={content} path={path} />
  if (ft === 'json') return <JsonRenderer content={content} />
  if (ft === 'csv' || ft === 'tsv') return <CsvRenderer content={content} separator={ft === 'tsv' ? '\t' : ','} />
  if (ft === 'html' || ft === 'htm') return <HtmlRenderer path={path} />
  // Code files
  const CODE_TYPES = new Set([
    'ts', 'tsx', 'js', 'jsx', 'py', 'rs', 'go', 'java', 'c', 'h', 'cpp',
    'css', 'scss', 'sh', 'bash', 'zsh', 'sql', 'yaml', 'yml', 'toml', 'xml',
  ])
  if (CODE_TYPES.has(ft)) return <CodeRenderer content={content} language={ft} />
  // Default — plain text
  return <TextRenderer content={content} />
}

// ─── States ─────────────────────────────────────────────────────────

function LoadingPane() {
  return (
    <div className="flex h-full items-center justify-center">
      <div className="font-mono text-[11px] text-fg-3">Loading artifact…</div>
    </div>
  )
}

function ErrorPane({ message, path }: { message: string; path: string }) {
  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="max-w-[520px] rounded-xl bg-danger/[0.06] p-5 ring-1 ring-danger/30">
        <div className="mb-2 font-mono text-[10px] uppercase tracking-[0.1em] text-danger">
          Couldn't load artifact
        </div>
        <div className="mb-3 font-mono text-[11.5px] text-fg-1">{message}</div>
        <div className="break-all font-mono text-[10px] text-fg-3">{path}</div>
      </div>
    </div>
  )
}

function BinaryFallback({
  path,
  size,
  mimeType,
}: {
  path: string
  size: number
  mimeType: string
}) {
  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="rounded-xl bg-black/40 p-6 text-center ring-hairline">
        <div className="mb-3 text-[42px] text-fg-3">⊞</div>
        <div className="mb-1 font-mono text-[12px] text-fg-1">
          Binary file — no inline preview
        </div>
        <div className="font-mono text-[10px] text-fg-3">
          {mimeType} · {formatBytes(size)}
        </div>
        <div className="mt-2 break-all font-mono text-[9px] text-fg-3">{path}</div>
      </div>
    </div>
  )
}

// ─── Long text ──────────────────────────────────────────────────────

/** Above this many characters a view draws only the lines on screen: one
 *  element per token of a longer file freezes the window. */
const FORMAT_ALL_CHARS = 300_000

const TEXT_ROW_HEIGHT = 18

/** Text of any length, one row per line, only the visible rows in the DOM. */
function WindowedText({
  content,
  firstLine = 1,
  highlight,
}: {
  content: string
  firstLine?: number
  highlight?: (text: string) => JSX.Element[]
}) {
  const lines = useMemo(() => content.split('\n'), [content])
  const rows = useMemo(() => textRows(lines), [lines])
  const list = useVirtualList({ count: rows.length, rowHeight: TEXT_ROW_HEIGHT, overscan: 20 })
  return (
    <div
      ref={list.ref}
      onScroll={list.onScroll}
      data-windowed-text
      className="h-full min-h-0 flex-1 overflow-auto bg-bg-0 py-2"
    >
      <div style={{ height: list.totalHeight, position: 'relative' }}>
        <div className="selectable w-max min-w-full" style={{ transform: `translateY(${list.offsetY}px)` }}>
          {rows.slice(list.start, list.end).map((row, i) => {
            const text = lines[row.line].slice(row.from, row.to)
            return (
              <div key={list.start + i} className="flex" style={{ height: TEXT_ROW_HEIGHT }}>
                <span className="min-w-[60px] shrink-0 select-none pr-3 text-right font-mono text-[10px] leading-[18px] text-fg-3">
                  {row.from === 0 ? firstLine + row.line : ''}
                </span>
                <pre className="whitespace-pre pr-6 font-mono text-[11.5px] leading-[18px] text-fg-1">
                  {highlight ? highlight(text) : text}
                </pre>
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}

// ─── Markdown ───────────────────────────────────────────────────────

function MarkdownRenderer({ content }: { content: string }) {
  // Formatting a very long document draws all of it at once, which can hold
  // the window for a while. Show the text first, and format it on request.
  const [format, setFormat] = useState(content.length <= FORMAT_ALL_CHARS)
  const html = useMemo(() => (format ? renderMarkdown(content) : ''), [content, format])
  if (!format) {
    return (
      <div className="flex h-full flex-col">
        <PreviewNotice>
          long document, shown as plain text ·{' '}
          <button onClick={() => setFormat(true)} className="uppercase text-accent hover:underline">
            format it
          </button>
        </PreviewNotice>
        <WindowedText content={content} />
      </div>
    )
  }
  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="mx-auto max-w-[820px]">
        <div
          className="md selectable"
          // eslint-disable-next-line react/no-danger
          dangerouslySetInnerHTML={{ __html: html }}
        />
      </div>
    </div>
  )
}

/** A thin strip above a preview explaining what it is or why it is degraded. */
function PreviewNotice({
  children,
  tone = 'info',
}: {
  children: React.ReactNode
  tone?: 'info' | 'warn'
}) {
  return (
    <div
      className={`shrink-0 px-4 py-1 font-mono text-[9.5px] uppercase tracking-[0.08em] ${
        tone === 'warn' ? 'bg-warn/10 text-warn' : 'bg-white/[0.03] text-fg-3'
      }`}
    >
      {children}
    </div>
  )
}

// ─── Video / audio / PDF ────────────────────────────────────────────
//
// All three stream from the local preview origin. The alternative — the
// base64 payload `artifact:read` already returns — cannot seek, and would
// carry the entire file through the renderer's memory to play it.

function MediaUnavailable({ path, size, what }: { path: string; size: number; what: string }) {
  return (
    <div className="flex h-full items-center justify-center p-8 text-center">
      <div className="max-w-[440px]">
        <div className="mb-2 font-mono text-[10px] uppercase tracking-[0.1em] text-fg-3">
          {what} preview unavailable
        </div>
        <div className="mb-3 font-prose text-[12px] leading-relaxed text-fg-3">
          The preview server isn't running, so this can't be streamed in place.
        </div>
        <div className="mb-3 break-all font-mono text-[10px] text-fg-3">{path}</div>
        <button
          onClick={() => void openLocalFile(path)}
          className="rounded bg-white/[0.05] px-2 py-1 font-mono text-[10px] uppercase tracking-[0.08em] text-fg-1 ring-hairline hover:bg-white/[0.1]"
        >
          open externally ↗ · {formatBytes(size)}
        </button>
      </div>
    </div>
  )
}

function VideoRenderer({
  path,
  mimeType,
  size,
}: {
  path: string
  mimeType: string
  size: number
}) {
  const served = useServedUrl(path)
  if (served === undefined) return <LoadingPane />
  if (!served) return <MediaUnavailable path={path} size={size} what="Video" />
  return (
    <div className="flex h-full flex-col bg-black">
      <div className="flex min-h-0 flex-1 items-center justify-center">
        {/* Served with Range support, so the scrubber actually seeks. */}
        <video
          key={served}
          src={served}
          controls
          playsInline
          className="max-h-full max-w-full"
        />
      </div>
      <div className="shrink-0 bg-bg-0 px-4 py-1.5 font-mono text-[9.5px] text-fg-3">
        {mimeType} · {formatBytes(size)}
      </div>
    </div>
  )
}

function AudioRenderer({
  path,
  mimeType,
  size,
}: {
  path: string
  mimeType: string
  size: number
}) {
  const served = useServedUrl(path)
  if (served === undefined) return <LoadingPane />
  if (!served) return <MediaUnavailable path={path} size={size} what="Audio" />
  return (
    <div className="flex h-full items-center justify-center p-8">
      <div className="w-full max-w-[520px]">
        <div className="mb-3 truncate font-mono text-[11px] text-fg-1">
          {path.split('/').pop()}
        </div>
        <audio key={served} src={served} controls className="w-full" />
        <div className="mt-2 font-mono text-[9.5px] text-fg-3">
          {mimeType} · {formatBytes(size)}
        </div>
      </div>
    </div>
  )
}

function PdfRenderer({ path, size }: { path: string; size: number }) {
  const served = useServedUrl(path)
  if (served === undefined) return <LoadingPane />
  if (!served) return <MediaUnavailable path={path} size={size} what="PDF" />
  return (
    <iframe
      // Chromium's built-in PDF viewer — pages, search, zoom, print.
      src={served}
      className="h-full w-full border-0 bg-[#525659]"
      title="PDF preview"
    />
  )
}

// ─── SVG ────────────────────────────────────────────────────────────

function SvgRenderer({ content, path }: { content: string; path: string }) {
  // A generated SVG is never inserted into this window's DOM: its event
  // handlers would run here, next to the whole preload API. A static SVG is
  // drawn through <img>, where the browser runs no script. An SVG that draws
  // itself in JS gets a real document instead, in a sandboxed frame on the
  // preview origin, so its scripts run with an opaque origin.
  const scripted = /<script[\s>]/i.test(content)
  const served = useServedUrl(path)
  const src = useMemo(
    () => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(content)}`,
    [content],
  )

  if (scripted) {
    if (served === undefined) return <LoadingPane />
    if (served) {
      return (
        <div className="flex h-full flex-col bg-[#fafafa]">
          <PreviewNotice>
            live SVG — scripts run in a sandboxed frame
          </PreviewNotice>
          <iframe
            src={served}
            className="min-h-0 flex-1 border-0 bg-[#fff]"
            sandbox="allow-scripts"
            title="SVG preview"
          />
        </div>
      )
    }
  }

  return (
    <div className="flex h-full flex-col">
      <div className="flex-1 overflow-auto bg-[#fafafa] p-8">
        <div className="mx-auto max-w-[960px]">
          <div className="flex items-center justify-center rounded-xl bg-[#fff] p-8 shadow-sm ring-hairline">
            <img src={src} alt={path} className="block h-auto max-h-[80vh] w-full object-contain" draggable={false} />
          </div>
        </div>
      </div>
    </div>
  )
}

// ─── JSON ───────────────────────────────────────────────────────────

function JsonRenderer({ content }: { content: string }) {
  const { formatted, error } = useMemo(() => {
    try {
      const parsed = JSON.parse(content)
      return { formatted: JSON.stringify(parsed, null, 2), error: null }
    } catch (e) {
      return { formatted: content, error: String(e) }
    }
  }, [content])
  const parseError = error && (
    <div className="mb-3 rounded-md bg-warn/[0.08] p-2 font-mono text-[10px] text-warn ring-1 ring-warn/30">
      Parse error: {error}
    </div>
  )

  if (formatted.length > FORMAT_ALL_CHARS) {
    return (
      <div className="flex h-full flex-col">
        {parseError}
        <WindowedText content={formatted} highlight={highlightJson} />
      </div>
    )
  }

  return (
    <div className="h-full overflow-y-auto bg-bg-0 p-6">
      {parseError}
      <pre className="font-mono text-[11.5px] leading-[1.6] text-fg-1">
        <code>{highlightJson(formatted)}</code>
      </pre>
    </div>
  )
}

function highlightJson(src: string): JSX.Element[] {
  // Lightweight token-level highlighter — no regex catastrophes, just
  // walk character by character. Color strings, numbers, booleans, keys,
  // and punctuation differently.
  const out: JSX.Element[] = []
  let i = 0
  let key = 0
  const push = (text: string, cls: string) => {
    out.push(<span key={key++} className={cls}>{text}</span>)
  }
  while (i < src.length) {
    const ch = src[i]
    if (ch === '"') {
      let j = i + 1
      while (j < src.length && src[j] !== '"') {
        if (src[j] === '\\') j++
        j++
      }
      const str = src.slice(i, j + 1)
      // Look ahead: is this a key (followed by :)?
      let k = j + 1
      while (k < src.length && /\s/.test(src[k])) k++
      const isKey = src[k] === ':'
      push(str, isKey ? 'text-[var(--syn-key)]' : 'text-[var(--syn-str)]')
      i = j + 1
    } else if (/[-\d]/.test(ch) && (i === 0 || !/[a-zA-Z_]/.test(src[i - 1]))) {
      let j = i
      while (j < src.length && /[\d.eE+\-]/.test(src[j])) j++
      push(src.slice(i, j), 'text-[var(--syn-num)]')
      i = j
    } else if (src.slice(i, i + 4) === 'true' || src.slice(i, i + 5) === 'false') {
      const len = src.slice(i, i + 4) === 'true' ? 4 : 5
      push(src.slice(i, i + len), 'text-[var(--syn-num)]')
      i += len
    } else if (src.slice(i, i + 4) === 'null') {
      push('null', 'text-fg-3')
      i += 4
    } else {
      push(ch, 'text-fg-2')
      i++
    }
  }
  return out
}

// ─── CSV ────────────────────────────────────────────────────────────

function CsvRenderer({ content, separator }: { content: string; separator: string }) {
  const rows = useMemo(() => parseCsv(content, separator), [content, separator])
  const header = rows[0] ?? []
  const body = useMemo(() => rows.slice(1), [rows])

  if (header.length > CSV_MAX_COLUMNS) return <WindowedText content={content} />
  if (body.length > CSV_ALL_ROWS) return <WindowedCsv header={header} body={body} />

  return (
    <div className="h-full overflow-auto p-6">
      <div className="mx-auto max-w-[1200px] overflow-hidden rounded-xl bg-black/40 ring-hairline">
        <div className="border-b border-white/[0.06] px-4 py-2 font-mono text-[10px] uppercase tracking-[0.08em] text-fg-3">
          {body.length} row{body.length !== 1 ? 's' : ''} · {header.length} col{header.length !== 1 ? 's' : ''}
        </div>
        <div className="overflow-auto">
          <table className="min-w-full border-collapse text-[11.5px]">
            <thead>
              <tr>
                {header.map((cell, i) => (
                  <th
                    key={i}
                    className="sticky top-0 z-10 whitespace-nowrap border-b border-white/[0.08] bg-bg-2 px-3 py-2 text-left font-mono text-[10px] font-bold uppercase tracking-[0.04em] text-fg-2"
                  >
                    {cell}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {body.map((row, r) => (
                <tr key={r} className="odd:bg-white/[0.02]">
                  {row.map((cell, c) => (
                    <td
                      key={c}
                      className="max-w-[380px] truncate border-b border-white/[0.04] px-3 py-1.5 font-mono text-fg-1"
                      title={cell}
                    >
                      {cell}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  )
}

/** Above this many rows only the ones on screen are drawn. */
const CSV_ALL_ROWS = 1000
/** A file with more columns than this reads better as text. */
const CSV_MAX_COLUMNS = 500
const CSV_ROW_HEIGHT = 28

function WindowedCsv({ header, body }: { header: string[]; body: string[][] }) {
  const list = useVirtualList({ count: body.length, rowHeight: CSV_ROW_HEIGHT, overscan: 20 })
  // Fixed widths, from the header and rows spread over the file: a table that
  // sizes itself to the rows on screen would shift its columns on every scroll.
  const widths = useMemo(() => {
    const step = Math.max(1, Math.floor(body.length / 300))
    const sample = [header, ...body.filter((_, i) => i % step === 0), body[body.length - 1]]
    const columns = sample.reduce((n, row) => Math.max(n, row.length), 0)
    return Array.from({ length: columns }, (_, c) => {
      const longest = sample.reduce((n, row) => Math.max(n, row[c]?.length ?? 0), 0)
      return Math.min(380, Math.max(64, longest * 7.5 + 26))
    })
  }, [header, body])
  const width = widths.reduce((sum, w) => sum + w, 0)
  const cells = (row: string[], cls: string) =>
    widths.map((w, c) => (
      <div key={c} style={{ width: w }} className={`shrink-0 truncate px-3 ${cls}`} title={row[c]}>
        {row[c]}
      </div>
    ))
  return (
    <div className="flex h-full flex-col">
      <PreviewNotice>
        {body.length.toLocaleString()} rows · {header.length} col{header.length !== 1 ? 's' : ''}
      </PreviewNotice>
      <div ref={list.ref} onScroll={list.onScroll} data-windowed-csv className="min-h-0 flex-1 overflow-auto">
        <div
          style={{ minWidth: width, height: CSV_ROW_HEIGHT }}
          className="sticky top-0 z-10 flex items-center border-b border-white/[0.08] bg-bg-2 font-mono text-[10px] font-bold uppercase tracking-[0.04em] text-fg-2"
        >
          {cells(header, '')}
        </div>
        <div style={{ height: list.totalHeight, minWidth: width, position: 'relative' }}>
          <div className="selectable" style={{ transform: `translateY(${list.offsetY}px)` }}>
            {body.slice(list.start, list.end).map((row, i) => (
              <div
                key={list.start + i}
                style={{ height: CSV_ROW_HEIGHT }}
                className={`flex items-center border-b border-white/[0.04] font-mono text-[11.5px] text-fg-1 ${
                  (list.start + i) % 2 === 0 ? 'bg-white/[0.02]' : ''
                }`}
              >
                {cells(row, '')}
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  )
}

function parseCsv(src: string, sep: string): string[][] {
  // Minimal CSV parser — handles quoted cells with commas.
  const rows: string[][] = []
  let row: string[] = []
  let cell = ''
  let inQuotes = false
  for (let i = 0; i < src.length; i++) {
    const ch = src[i]
    if (inQuotes) {
      if (ch === '"') {
        if (src[i + 1] === '"') {
          cell += '"'
          i++
        } else {
          inQuotes = false
        }
      } else {
        cell += ch
      }
    } else {
      if (ch === '"') inQuotes = true
      else if (ch === sep) {
        row.push(cell)
        cell = ''
      } else if (ch === '\n') {
        row.push(cell)
        rows.push(row)
        row = []
        cell = ''
      } else if (ch !== '\r') {
        cell += ch
      }
    }
  }
  if (cell || row.length) {
    row.push(cell)
    rows.push(row)
  }
  return rows.filter((r) => r.length > 1 || (r.length === 1 && r[0].length > 0))
}

// ─── HTML ───────────────────────────────────────────────────────────

function HtmlRenderer({ path }: { path: string }) {
  const served = useServedUrl(path)

  if (served === undefined) return <LoadingPane />

  if (served) {
    return (
      <iframe
        src={served}
        className="h-full w-full border-0 bg-[#fff]"
        // `allow-scripts` WITHOUT `allow-same-origin`, deliberately.
        //
        // The page previously had `allow-same-origin` and no `allow-scripts`,
        // which is the exact inverse of what a preview wants: it could read
        // its own origin but could not run a line of JS, so every generated
        // page with a canvas, a chart or an animation rendered as an empty
        // box. Granting both would run the scripts but is the combination the
        // HTML spec warns about — the framed document can reach up and remove
        // its own sandbox attribute — and agent-authored HTML is untrusted.
        //
        // Serving over the local origin instead of file:// is what makes
        // `allow-scripts` alone sufficient: the frame gets an opaque origin it
        // cannot escape, while its own assets still load as ordinary HTTP
        // subresources, including the root-absolute paths (`/styles.css`) that
        // file:// resolves to the filesystem root and 404s.
        sandbox="allow-scripts"
        title="HTML preview"
      />
    )
  }

  // No preview origin. A file:// frame is outside the app's content policy,
  // so say so instead of showing a blank frame.
  return <MediaUnavailable path={path} size={0} what="HTML" />
}

// ─── Image ──────────────────────────────────────────────────────────

function ImageRenderer({
  mimeType,
  path,
  size,
  modifiedAt,
}: {
  mimeType: string
  path: string
  size: number
  modifiedAt?: number
}) {
  const served = useServedUrl(path)
  // The image that did not draw, by address: the next one gets its own try.
  const [failed, setFailed] = useState<string | null>(null)
  if (served === undefined) return <LoadingPane />
  if (!served) return <MediaUnavailable path={path} size={size} what="Image" />
  // The change time makes an edited image a new address, so it is drawn again.
  const src = modifiedAt ? `${served}?v=${Math.round(modifiedAt)}` : served
  if (failed === src) return <ErrorPane message="This image could not be drawn" path={path} />
  return (
    <div className="flex h-full flex-col">
      <div className="flex-1 overflow-auto bg-[url('data:image/svg+xml;utf8,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%20width=%2216%22%20height=%2216%22%3E%3Crect%20width=%228%22%20height=%228%22%20fill=%22%23111%22/%3E%3Crect%20x=%228%22%20y=%228%22%20width=%228%22%20height=%228%22%20fill=%22%23111%22/%3E%3C/svg%3E')] p-6">
        <img
          src={src}
          alt={path}
          onError={() => setFailed(src)}
          className="mx-auto max-w-full rounded-lg shadow-xl ring-1 ring-white/10"
          style={{ imageRendering: 'auto' }}
        />
      </div>
      <div className="border-t border-white/[0.06] px-5 py-1.5 font-mono text-[10px] text-fg-3">
        {mimeType} · {formatBytes(size)}
      </div>
    </div>
  )
}

// ─── Code ───────────────────────────────────────────────────────────

function CodeRenderer({ content, language }: { content: string; language: string }) {
  if (content.length > FORMAT_ALL_CHARS) {
    return <WindowedText content={content} highlight={(text) => highlightCode(text, language)} />
  }
  const lines = content.split('\n')
  return (
    <div className="h-full overflow-auto bg-bg-0">
      <div className="flex min-h-full">
        {/* Line numbers */}
        <div className="sticky left-0 select-none bg-bg-0 px-3 py-4 text-right font-mono text-[10.5px] leading-[1.6] text-fg-3">
          {lines.map((_, i) => (
            <div key={i}>{i + 1}</div>
          ))}
        </div>
        {/* Code */}
        <div className="flex-1 py-4 pr-6">
          <pre className="font-mono text-[11.5px] leading-[1.6] text-fg-1">
            <code>{highlightCode(content, language)}</code>
          </pre>
        </div>
      </div>
    </div>
  )
}

// Lightweight syntax highlighter — token-based, not perfect but good
// enough for a preview. Handles strings, numbers, keywords, comments,
// and punctuation. Covers the common languages we ship in artifacts.
function highlightCode(src: string, language: string): JSX.Element[] {
  const out: JSX.Element[] = []
  let key = 0
  const push = (text: string, cls: string) => {
    out.push(<span key={key++} className={cls}>{text}</span>)
  }

  // Language-specific keyword sets
  const KEYWORDS: Record<string, Set<string>> = {
    ts: new Set([
      'const', 'let', 'var', 'function', 'class', 'interface', 'type', 'enum',
      'export', 'import', 'from', 'as', 'default', 'return', 'if', 'else',
      'for', 'while', 'do', 'switch', 'case', 'break', 'continue', 'new',
      'async', 'await', 'try', 'catch', 'finally', 'throw', 'extends',
      'implements', 'public', 'private', 'protected', 'static', 'readonly',
      'void', 'null', 'undefined', 'true', 'false', 'this', 'super',
    ]),
    py: new Set([
      'def', 'class', 'if', 'elif', 'else', 'for', 'while', 'return',
      'import', 'from', 'as', 'try', 'except', 'finally', 'raise', 'with',
      'async', 'await', 'lambda', 'yield', 'global', 'nonlocal', 'pass',
      'break', 'continue', 'True', 'False', 'None', 'and', 'or', 'not', 'in', 'is',
    ]),
    rs: new Set([
      'fn', 'let', 'mut', 'const', 'static', 'struct', 'enum', 'trait',
      'impl', 'pub', 'use', 'mod', 'return', 'if', 'else', 'for', 'while',
      'loop', 'match', 'break', 'continue', 'async', 'await', 'true', 'false',
      'self', 'Self', 'Option', 'Result', 'Some', 'None', 'Ok', 'Err',
    ]),
    sh: new Set([
      'if', 'then', 'else', 'elif', 'fi', 'for', 'while', 'do', 'done',
      'case', 'esac', 'function', 'return', 'exit', 'echo', 'cd', 'export',
      'local', 'readonly', 'true', 'false',
    ]),
    css: new Set([
      '@media', '@keyframes', '@import', '@font-face', '@supports',
      '!important', 'inherit', 'initial', 'unset',
    ]),
  }
  KEYWORDS.tsx = KEYWORDS.ts
  KEYWORDS.js = KEYWORDS.ts
  KEYWORDS.jsx = KEYWORDS.ts
  KEYWORDS.go = KEYWORDS.ts
  KEYWORDS.java = KEYWORDS.ts
  KEYWORDS.c = KEYWORDS.ts
  KEYWORDS.cpp = KEYWORDS.ts
  KEYWORDS.bash = KEYWORDS.sh
  KEYWORDS.zsh = KEYWORDS.sh
  KEYWORDS.scss = KEYWORDS.css

  const keywords = KEYWORDS[language] ?? new Set<string>()
  const lineComment = language === 'py' || language === 'sh' || language === 'bash' || language === 'zsh' ? '#' : '//'

  let i = 0
  while (i < src.length) {
    const ch = src[i]
    // Line comment
    if (src.slice(i, i + lineComment.length) === lineComment) {
      let j = i
      while (j < src.length && src[j] !== '\n') j++
      push(src.slice(i, j), 'text-fg-3 italic')
      i = j
      continue
    }
    // Block comment for C-style languages
    if ((language === 'ts' || language === 'tsx' || language === 'js' || language === 'jsx' || language === 'rs' || language === 'go' || language === 'c' || language === 'cpp' || language === 'java' || language === 'css' || language === 'scss') && src.slice(i, i + 2) === '/*') {
      let j = i + 2
      while (j < src.length - 1 && src.slice(j, j + 2) !== '*/') j++
      push(src.slice(i, j + 2), 'text-fg-3 italic')
      i = j + 2
      continue
    }
    // String (single or double quote, or backtick)
    if (ch === '"' || ch === "'" || ch === '`') {
      const quote = ch
      let j = i + 1
      while (j < src.length && src[j] !== quote) {
        if (src[j] === '\\') j++
        j++
      }
      push(src.slice(i, j + 1), 'text-[var(--syn-str)]')
      i = j + 1
      continue
    }
    // Number
    if (/\d/.test(ch) && (i === 0 || !/[a-zA-Z_]/.test(src[i - 1]))) {
      let j = i
      while (j < src.length && /[\d.xXbBoOeE_a-fA-F]/.test(src[j])) j++
      push(src.slice(i, j), 'text-[var(--syn-num)]')
      i = j
      continue
    }
    // Identifier / keyword
    if (/[a-zA-Z_$]/.test(ch)) {
      let j = i
      while (j < src.length && /[a-zA-Z0-9_$]/.test(src[j])) j++
      const word = src.slice(i, j)
      if (keywords.has(word)) {
        push(word, 'text-[var(--syn-kw)] font-bold')
      } else {
        push(word, 'text-fg-1')
      }
      i = j
      continue
    }
    // Everything else
    push(ch, 'text-fg-2')
    i++
  }
  return out
}

// ─── Plain text ─────────────────────────────────────────────────────

function TextRenderer({ content }: { content: string }) {
  if (content.length > FORMAT_ALL_CHARS) return <WindowedText content={content} />
  return (
    <div className="h-full overflow-y-auto p-6">
      <div className="mx-auto max-w-[820px]">
        <pre className="whitespace-pre-wrap break-words font-mono text-[12px] leading-[1.7] text-fg-1">
          {content}
        </pre>
      </div>
    </div>
  )
}
