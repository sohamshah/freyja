import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'
import { appContentSecurityPolicy } from './src/shared/csp'

const DEV_ORIGIN = 'http://localhost:5179'

/** Put the app's content security policy first in both pages' <head>.
 *  The dev server's policy also allows vite's inline preamble and HMR. */
function contentSecurityPolicy(): Plugin {
  let dev = false
  return {
    name: 'freyja-csp',
    configResolved(config) {
      dev = config.command === 'serve'
    },
    transformIndexHtml(html) {
      const policy = appContentSecurityPolicy({ devOrigin: dev ? DEV_ORIGIN : null })
      const meta = `<meta http-equiv="Content-Security-Policy" content="${policy}" />`
      // Right after the charset, before any script or stylesheet it covers.
      const out = html.replace(/(<meta charset="[^"]*"\s*\/?>)/i, `$1\n    ${meta}`)
      if (out === html) throw new Error('freyja-csp: no <meta charset> to anchor the policy')
      return out
    },
  }
}

export default defineConfig({
  root: 'src/renderer',
  base: './',
  plugins: [react(), contentSecurityPolicy()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src/renderer'),
      '@shared': path.resolve(__dirname, 'src/shared'),
    },
  },
  build: {
    outDir: path.resolve(__dirname, 'dist-renderer'),
    emptyOutDir: true,
    target: 'esnext',
    sourcemap: true,
    // Two pages: the app and the island (the notch-hugging mini view).
    rollupOptions: {
      input: {
        main: path.resolve(__dirname, 'src/renderer/index.html'),
        island: path.resolve(__dirname, 'src/renderer/island.html'),
      },
    },
  },
  server: {
    port: 5179,
    strictPort: true,
  },
})
