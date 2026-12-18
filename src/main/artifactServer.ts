import fs from 'node:fs'
import fsp from 'node:fs/promises'
import http from 'node:http'
import path from 'node:path'
import crypto from 'node:crypto'
import { AddressInfo } from 'node:net'

import { isStreamableType, mimeTypeForPath } from '../shared/mime.js'

/**
 * Localhost HTTP origin for artifact previews.
 *
 * Why an origin at all, when the files are right there on disk
 * ───────────────────────────────────────────────────────────
 * Previewing an artifact from `file://` fails three different ways:
 *
 *  1. SCRIPTS. A `file://` iframe can only run scripts if it is granted
 *     `allow-scripts`, and to also read its own directory it would need
 *     `allow-same-origin`. Those two together are the combination the HTML
 *     spec explicitly warns about — the framed page can reach up and remove
 *     its own sandbox attribute — and on a `file://` origin it additionally
 *     means agent-authored HTML can read the operator's filesystem. Over HTTP
 *     the page has a real URL, so `allow-scripts` alone is enough and the
 *     frame stays in an opaque origin it cannot escape.
 *
 *  2. ASSET PATHS. Generated pages routinely reference `/styles.css` or
 *     `/favicon/favicon-32x32.png`. Under `file://` a root-absolute path
 *     resolves to the filesystem root and 404s, so the preview renders
 *     unstyled. Serving each artifact from a document root makes those
 *     resolve the way they would in a browser.
 *
 *  3. SEEKING. `<video>` needs HTTP Range to scrub. Base64-ing a video
 *     through the existing `artifact:read` IPC cannot seek at all, and would
 *     move the whole file through the renderer's memory to do it.
 *
 * Scope
 * ─────
 * A token names one document root — the directory the artifact lives in.
 * Requests are resolved against that root and refused if they escape it, so
 * a preview can reach its own sibling assets and nothing else. Containment
 * is checked on the real path, so a symlink inside the root cannot point out
 * of it. An artifact that sits directly in the home directory gets a token
 * for that one file: home itself is never a root. Tokens are random and
 * expire after a day unused; the port is ephemeral and bound to 127.0.0.1
 * only, and a request must name that host, so a web page that rebinds its
 * own domain to 127.0.0.1 cannot read from it.
 */

export interface ArtifactServer {
  url: string
  /** Register a file and get a URL that serves it, rooted at its directory. */
  serve(filePath: string): { url: string; token: string } | null
  close(): void
}

/** One entry per directory previewed (or per file, for a file directly in
 *  home). A preview reopened later calls serve() again, which renews it. */
interface Grant {
  root: string
  /** Set when the grant covers one file only. */
  only: string | null
  lastUsed: number
}
const grants = new Map<string, Grant>()
const tokensByKey = new Map<string, string>()
/** A grant nobody used for this long is dropped. */
const GRANT_IDLE_MS = 24 * 60 * 60 * 1000

function isInside(child: string, root: string): boolean {
  return child === root || child.startsWith(root + path.sep)
}


export async function startArtifactServer(homeDir: string): Promise<ArtifactServer> {
  const realHome = (() => {
    try {
      return fs.realpathSync(homeDir)
    } catch {
      return homeDir
    }
  })()

  let expectedHost = ''
  const server = http.createServer(async (req, res) => {
    const fail = (code: number, msg: string) => {
      res.writeHead(code, { 'Content-Type': 'text/plain; charset=utf-8' })
      res.end(msg)
    }

    try {
      if (!req.url) return fail(400, 'no url')
      // Parsed against a dummy origin purely to get pathname + decoding.
      const parsed = new URL(req.url, 'http://127.0.0.1')
      const parts = parsed.pathname.split('/').filter(Boolean)
      if (parts[0] !== 'a' || parts.length < 2) return fail(404, 'not found')

      // A page on another domain that rebinds its name to 127.0.0.1 sends
      // its own name here. Only requests addressed to this server pass.
      if (req.headers.host !== expectedHost) return fail(403, 'wrong host')

      const token = parts[1]
      const grant = grants.get(token)
      if (!grant) return fail(404, 'unknown artifact')
      if (Date.now() - grant.lastUsed > GRANT_IDLE_MS) {
        grants.delete(token)
        tokensByKey.delete(`${grant.root}\0${grant.only ?? ''}`)
        return fail(404, 'unknown artifact')
      }
      grant.lastUsed = Date.now()
      const root = grant.root

      const rel = parts.slice(2).map(decodeURIComponent).join('/')
      const lexical = path.resolve(root, rel || '')

      // Containment: the request must land inside the token's own root. This
      // is what stops `../../.ssh/id_rsa`. It is checked again on the real
      // path, so a symlink in the root cannot lead out of it.
      if (!isInside(lexical, root)) return fail(403, 'outside artifact root')
      let target: string
      try {
        target = await fsp.realpath(lexical)
      } catch {
        return fail(404, 'not found')
      }
      if (!isInside(target, root) || !target.startsWith(realHome + path.sep)) {
        return fail(403, 'outside artifact root')
      }
      if (grant.only && target !== grant.only) return fail(403, 'outside artifact root')

      let stat: fs.Stats
      try {
        stat = await fsp.stat(target)
      } catch {
        return fail(404, 'not found')
      }
      if (!stat.isFile()) return fail(404, 'not a file')

      const type = mimeTypeForPath(target)
      const range = req.headers.range

      if (range && isStreamableType(type)) {
        // Byte-range: this is what makes a <video> scrubbable rather than a
        // play-from-the-start-only blob.
        const m = /^bytes=(\d*)-(\d*)$/.exec(range.trim())
        if (m) {
          const startRaw = m[1]
          const endRaw = m[2]
          let start: number
          let end: number
          if (startRaw === '') {
            // Suffix range: the last N bytes.
            const suffix = Number(endRaw || 0)
            start = Math.max(0, stat.size - suffix)
            end = stat.size - 1
          } else {
            start = Number(startRaw)
            end = endRaw === '' ? stat.size - 1 : Math.min(Number(endRaw), stat.size - 1)
          }
          if (!Number.isFinite(start) || !Number.isFinite(end) || start > end || start >= stat.size) {
            res.writeHead(416, { 'Content-Range': `bytes */${stat.size}` })
            return res.end()
          }
          res.writeHead(206, {
            'Content-Type': type,
            'Content-Length': String(end - start + 1),
            'Content-Range': `bytes ${start}-${end}/${stat.size}`,
            'Accept-Ranges': 'bytes',
            'Cache-Control': 'no-store',
          })
          if (req.method === 'HEAD') return res.end()
          return void fs.createReadStream(target, { start, end }).pipe(res)
        }
      }

      res.writeHead(200, {
        'Content-Type': type,
        'Content-Length': String(stat.size),
        // Artifacts are edited in place, so a cached copy goes stale the
        // moment the operator saves.
        'Cache-Control': 'no-store',
        ...(isStreamableType(type) ? { 'Accept-Ranges': 'bytes' } : {}),
      })
      if (req.method === 'HEAD') return res.end()
      fs.createReadStream(target).pipe(res)
    } catch (err) {
      try {
        fail(500, String(err))
      } catch {
        /* response already gone */
      }
    }
  })

  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  const port = (server.address() as AddressInfo).port
  const base = `http://127.0.0.1:${port}`
  expectedHost = `127.0.0.1:${port}`

  return {
    url: base,
    serve(filePath: string) {
      let real: string
      try {
        real = fs.realpathSync(path.resolve(filePath))
      } catch {
        return null
      }
      if (!real.startsWith(realHome + path.sep)) return null

      const root = path.dirname(real)
      // Home itself is never a root: a file there is served alone.
      const only = root === realHome ? real : null
      const key = `${root}\0${only ?? ''}`
      let token = tokensByKey.get(key)
      const existing = token ? grants.get(token) : undefined
      if (!token || !existing) {
        token = crypto.randomBytes(16).toString('hex')
        tokensByKey.set(key, token)
        grants.set(token, { root, only, lastUsed: Date.now() })
      } else {
        existing.lastUsed = Date.now()
      }
      const rel = path.relative(root, real).split(path.sep).map(encodeURIComponent).join('/')
      return { url: `${base}/a/${token}/${rel}`, token }
    },
    close() {
      server.close()
    },
  }
}
