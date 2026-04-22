import path from 'node:path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
// - 与 FlowDoc 等同域部署时勿共用默认 `assets/`，否则后部署会覆盖 pdf.worker 等文件，触发 PDF.js「fake worker / dynamic import」失败。
// - 若挂在子路径，构建前设置 VITE_FLOPS_WEB_BASE=/flops/（须带尾斜杠，见 Vite 文档）
function flopsWebBase() {
  const raw = (process.env.VITE_FLOPS_WEB_BASE || '/').trim()
  if (!raw || raw === '/') return '/'
  return raw.endsWith('/') ? raw : `${raw}/`
}

export default defineConfig({
  base: flopsWebBase(),
  build: {
    assetsDir: 'fw-assets',
  },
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
