import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

const api = 'http://127.0.0.1:' + (process.env.MOVIEMUSE_DEV_CONSOLE_PORT || '18180')

export default defineConfig(({ command }) => ({
  plugins: [vue(), tailwindcss()],
  base: command === 'serve' ? '/' : '/assets/',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    manifest: true,
    rollupOptions: {
      input: 'index.html'
    }
  },
  server: {
    proxy: {
      '/api': api,
      '/static': api,
      '/health': api,
      '/subtitles/jobs': api
    }
  }
}))
