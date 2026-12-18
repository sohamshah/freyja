import { useHarness } from '../state/store'

/**
 * Open a file on disk in its default app.
 *
 * The main process rejects when the file is gone (a swept temp file, a
 * moved artifact) or no app opens it. The callers dropped that promise, so
 * the click did nothing and said nothing; a toast says so now.
 */
export async function openLocalFile(path: string): Promise<void> {
  const api = (window as any).harness
  if (!api?.openPath || !path) return
  try {
    // Main shows a file the OS would run (an app, a script) in Finder
    // instead of opening it.
    const res = await api.openPath(path)
    if (res && res.ok === false) throw new Error('not opened')
  } catch {
    const name = path.split('/').pop() || path
    useHarness.getState().showToast(`Could not open ${name}`, 'warn')
  }
}
