/**
 * The rows a windowed text view draws. A row is one line of the file, or a
 * piece of a very long one: a minified file can be one line of 20 MB, and
 * drawing that as a single element freezes the window.
 */

export const MAX_ROW_CHARS = 1000

export interface TextRow {
  /** Index of the line this row belongs to. */
  line: number
  /** Where the row starts and ends in that line. */
  from: number
  to: number
}

export function textRows(lines: string[]): TextRow[] {
  const rows: TextRow[] = []
  for (let line = 0; line < lines.length; line++) {
    const length = lines[line].length
    if (length <= MAX_ROW_CHARS) {
      rows.push({ line, from: 0, to: length })
      continue
    }
    for (let from = 0; from < length; from += MAX_ROW_CHARS) {
      rows.push({ line, from, to: Math.min(length, from + MAX_ROW_CHARS) })
    }
  }
  return rows
}
