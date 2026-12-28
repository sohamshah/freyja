import type { ArtifactReadResult } from '@shared/events'

/** Which part of a large text file to read: from a byte on, or up to one. */
export interface ArtifactPartRequest {
  from?: number
  before?: number
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

/** Moves through a text file that is too long to load whole. */
export function ArtifactPartBar({
  size,
  part,
  onPart,
}: {
  size: number
  part: NonNullable<ArtifactReadResult['part']>
  onPart: (request: ArtifactPartRequest) => void
}) {
  const atStart = part.start <= 0
  const atEnd = part.end >= size
  const step = (label: string, request: ArtifactPartRequest, off: boolean) => (
    <button
      onClick={() => onPart(request)}
      disabled={off}
      className="rounded bg-white/[0.04] px-2 py-[2px] uppercase text-fg-2 ring-hairline enabled:hover:bg-white/[0.08] enabled:hover:text-fg-0 disabled:opacity-40"
    >
      {label}
    </button>
  )
  return (
    <div className="flex shrink-0 items-center gap-1.5 border-b border-white/[0.06] px-4 py-1.5 font-mono text-[9.5px] tracking-[0.08em] text-fg-3">
      <span className="mr-auto">
        {formatBytes(part.start)} to {formatBytes(part.end)} of {formatBytes(size)}
      </span>
      {step('start', { from: 0 }, atStart)}
      {step('previous', { before: part.start }, atStart)}
      {step('next', { from: part.end }, atEnd)}
      {step('end', { before: size }, atEnd)}
    </div>
  )
}
