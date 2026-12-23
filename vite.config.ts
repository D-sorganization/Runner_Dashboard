import { defineConfig } from 'vite'
import { ramsStyleSheet } from './frontend/src/design/rams'
import { buildSync } from 'esbuild'
import type { Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import { execSync } from 'node:child_process'
import { resolveBuildId } from './frontend/src/lib/buildId'

function gitShortSha(): string | null {
  try {
    return execSync('git rev-parse --short HEAD', { stdio: ['ignore', 'pipe', 'ignore'] }).toString()
  } catch {
    return null
  }
}

// Distinct per build so the service worker updates after each deploy (#1740).
const buildId = resolveBuildId({ explicit: process.env.VITE_BUILD_ID, gitSha: gitShortSha(), now: Date.now() })

const backendProxyTarget =
  process.env.VITE_BACKEND_URL ?? `http://127.0.0.1:${process.env.DASHBOARD_PORT ?? '5001'}`

// Serve a parser-blocking script under the existing script-src 'self' policy.
const startupFile = 'assets/theme-start.js'
const startupSource = () => buildSync({
  entryPoints: ['frontend/src/design/themeStartup.ts'], bundle: true,
  platform: 'browser', format: 'iife', target: 'es2020', minify: true, write: false,
}).outputFiles[0].text
const themeStartup: Plugin = {
  name: 'fleet-theme-startup',
  configureServer(server) {
    server.middlewares.use('/' + startupFile, (_req, res) => {
      res.setHeader('Content-Type', 'application/javascript')
      res.end(startupSource())
    })
  },
  generateBundle() {
    this.emitFile({ type: 'asset', fileName: startupFile, source: startupSource() })
  },
}

const offlineDemoPlugin = {
  name: 'offline-demo-html',
  transformIndexHtml(html: string) {
    if (process.env.VITE_RUNNER_DASHBOARD_DEMO !== '1') return html
    return html.replace(/\s*<link rel="preconnect" href="https:\/\/fonts\.[^"]+"[^>]*\/?>(?:\s*)/g, '\n')
  },
}

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react(), themeStartup, offlineDemoPlugin, {
    name: 'rams-theme',
    transformIndexHtml() {
      return [{ tag: 'style', attrs: { id: 'rams-theme' }, children: ramsStyleSheet(), injectTo: 'head-prepend' }]
    },
  }],
  define: {
    'import.meta.env.VITE_BUILD_ID': JSON.stringify(buildId),
  },
  root: 'frontend',
  build: {
    outDir: '../dist',
    emptyOutDir: true,
    rollupOptions: {
      output: {
        manualChunks(id: string) {
          const normalizedId = id.replace(/\\/g, '/')
          if (id.includes('node_modules/react/') || id.includes('node_modules/react-dom/')) {
            return 'vendor-react'
          }
          if (id.includes('node_modules/marked')) {
            return 'vendor-marked'
          }
        if (id.includes('node_modules/dompurify')) {
          return 'vendor-dompurify'
        }
        if (
          normalizedId.includes('/frontend/src/lib/api') ||
          normalizedId.includes('/frontend/src/components/Stat')
        ) {
          return 'dashboard-runtime'
        }
        if (
          normalizedId.includes('/frontend/src/pages/decompIcons') ||
          normalizedId.includes('/frontend/src/pages/decompSort') ||
          normalizedId.includes('/frontend/src/pages/decompSortTh')
        ) {
          return 'dashboard-decomp'
        }
        if (normalizedId.includes('/frontend/src/pages/FleetOrchestration')) {
          return 'fleet-orchestration'
        }
      },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': backendProxyTarget,
    },
  },
})
