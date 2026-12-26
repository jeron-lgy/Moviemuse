import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({ command }) => ({
  plugins: [vue()],
  root: 'worker',
  base: command === 'serve' ? '/' : '/worker-assets/',
  cacheDir: '../node_modules/.vite-worker',
  build: {
    outDir: '../worker-dist',
    emptyOutDir: true
  },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:' + (process.env.MOVIEMUSE_DEV_WORKER_PORT || '18181')
    }
  }
}))
