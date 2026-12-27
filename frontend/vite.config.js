import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { fileURLToPath, URL } from 'node:url'

// Link previews need full https:// addresses. SITE_URL wins if set (e.g. a custom domain); on Vercel the
// project's production address is used automatically. Local builds fall back to relative paths.
const vercelHost = process.env.VERCEL_PROJECT_PRODUCTION_URL
const siteUrl = (process.env.SITE_URL || (vercelHost ? `https://${vercelHost}` : '')).replace(/\/+$/, '')

const siteUrlInHtml = {
  name: 'site-url-in-html',
  transformIndexHtml: {
    order: 'pre',
    handler: (html) => html.replaceAll('%SITE_URL%', siteUrl),
  },
}

export default defineConfig({
  plugins: [react(), siteUrlInHtml],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    host: true, // also reachable from a phone on the same Wi-Fi
  },
})
