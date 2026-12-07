import process from 'node:process'
import path from 'node:path'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 把 package.json#version 注入到打包产物（运行时通过 __WEB_VERSION__ 读取）。
// 让 UI 显示当前版本号 / API 请求带 X-Flops-Web-Version 都无需额外配置。
const __dirname = path.dirname(fileURLToPath(import.meta.url))
const pkg = JSON.parse(readFileSync(path.resolve(__dirname, 'package.json'), 'utf-8'))
const WEB_VERSION = JSON.stringify(pkg.version || '0.0.0')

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
    rollupOptions: {
      input: {
        app: path.resolve(__dirname, 'index.html'),
        plyPreview: path.resolve(__dirname, 'ply-preview.html'),
      },
    },
  },
  define: {
    __WEB_VERSION__: WEB_VERSION,
  },
  plugins: [react(), {
    name: 'holo-engine-runtime-license',
    apply: 'build',
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: 'fw-assets/holo-engine-runtime-MIT.txt',
        source: readFileSync(path.resolve(__dirname, 'src/holo-engine-runtime/LICENSE')),
      });
    },
  }],
  resolve: {
    alias: {
      '@flops/overlay-events': path.resolve(__dirname, 'src/flowtask-core/ui/overlay/overlayEvents.js'),
      '@': path.resolve(__dirname, 'src'),
    },
  },
  server: {
    host: true,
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
