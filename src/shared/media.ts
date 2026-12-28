/**
 * Addresses of files in the content-addressed media store
 * (src/main/mediaStore.ts).
 *
 * The app window shows a stored picture by its address and never holds its
 * bytes. A chat that made many pictures once kept them all inline: its saves
 * grew to 1 GB and crashed the window (2026-12-28).
 */

/** Scheme the main process serves stored media on (src/main/mediaServer.ts). */
export const MEDIA_SCHEME = 'freyja-media'

const SHA256 = /^[0-9a-f]{64}$/
const MEDIA_TYPE = /^(image|video)\/[a-z0-9.+-]{1,40}$/

export function isStoredMediaRef(sha256: unknown, mimeType: unknown): boolean {
  return (
    typeof sha256 === 'string' && SHA256.test(sha256) &&
    typeof mimeType === 'string' && MEDIA_TYPE.test(mimeType)
  )
}

/** The address an <img> or <video> shows a stored file by. */
export function mediaUrl(sha256: string, mimeType: string): string {
  return `${MEDIA_SCHEME}://media/${sha256}?type=${encodeURIComponent(mimeType)}`
}

/** The file a media address names, or null for anything else. */
export function parseMediaUrl(url: string): { sha256: string; mimeType: string } | null {
  let u: URL
  try {
    u = new URL(url)
  } catch {
    return null
  }
  if (u.protocol !== `${MEDIA_SCHEME}:` || u.hostname !== 'media') return null
  const sha256 = u.pathname.slice(1)
  const mimeType = u.searchParams.get('type') ?? ''
  return isStoredMediaRef(sha256, mimeType) ? { sha256, mimeType } : null
}
