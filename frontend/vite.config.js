import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 产物由 FastAPI 以 /shop/ 前缀托管；开发时把 /api 代理到本地服务。
export default defineConfig({
  plugins: [vue()],
  base: '/shop/',
  server: {
    // 显式绑定 IPv4：不写时 Vite 可能只监听 ::1，导致 127.0.0.1 打不开。
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
})
