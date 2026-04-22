import path from 'node:path'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
// - `assetsDir: 'fw-assets'`：静态资源不占用默认 `assets/`，减少与同域其它站点或反代规则撞路径的概率。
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
