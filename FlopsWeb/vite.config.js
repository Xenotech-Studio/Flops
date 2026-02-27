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
      '/api': {
        target: 'https://flops.xenotech.studio',
        changeOrigin: true,
        secure: true, // 如果是 https，需要设置为 true
        ws: true, // 如果需要支持 WebSocket，设置为 true
      },
    },
  },
})
