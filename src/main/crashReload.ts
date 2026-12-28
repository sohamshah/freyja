/** How many times a crashed page comes back by itself within the window. */
const MAX_RELOADS = 2
const WINDOW_MS = 60_000

/** Says whether a page whose process died may reload by itself. A page that
 *  dies again and again within a minute would otherwise reload forever. */
export function createCrashReloader(now: () => number = Date.now): { mayReload(): boolean } {
  let reloads: number[] = []
  return {
    mayReload() {
      const at = now()
      reloads = reloads.filter((t) => at - t < WINDOW_MS)
      if (reloads.length >= MAX_RELOADS) return false
      reloads.push(at)
      return true
    },
  }
}
