import path from 'node:path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src'),
    },
  },
  server: {
    proxy: {
      // 子路径必须写在 `/api` 之前，否则泛匹配先命中、部分环境下 WS 升级不稳定
      '/api/flowdoc/ws': {
        target: 'https://flops.xenotech.studio',
        changeOrigin: true,
        secure: true,
        ws: true,
      },
      '/api/ws': {
        target: 'https://flops.xenotech.studio',
        changeOrigin: true,
        secure: true,
        ws: true,
      },
      '/api': {
        target: 'https://flops.xenotech.studio',
        changeOrigin: true,
        secure: true,
        ws: true,
      },
    },
  },
})
