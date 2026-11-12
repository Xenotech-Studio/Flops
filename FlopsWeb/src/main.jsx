import { createRoot } from 'react-dom/client'
import './index.css'
// 客户端最低支持版本网关：所有请求自动带 X-Client-Platform/Version；命中 426 弹强制升级遮罩
import { installClientCompat } from './utils/clientCompat.js'
installClientCompat()
import { getBeaconDeviceId } from './lib/deviceIdentity.js'
import { installOriginDeviceFetch, isFirstPartyApiUrl, setOriginDeviceIdProvider } from './flowdoc-editor-core/deviceAttribution.js'
setOriginDeviceIdProvider(getBeaconDeviceId)
installOriginDeviceFetch({
  getDeviceId: getBeaconDeviceId,
  isOwnApiUrl: (input) => isFirstPartyApiUrl(input, ['https://doc.xenotech.studio', 'https://task.xenotech.studio', 'https://flops.xenotech.studio']),
})
// 初始化用户系统（使用 FlopsWeb 配置）
import { initSync } from './userSystem/index.js'
initSync({
  apiBase: '/api',
  storagePrefix: 'flops',
  storageUserIdKey: 'flops_userId',
  storageTokenKey: 'flops_accessToken',
})
// 给 flowdoc-editor-core 注入鉴权（AttachmentPreviewModal 调 /api/preview/* 需要 Bearer）
import { getAuthHeaders } from './userSystem/app/utils.js'
import { setPreviewApiAuthHeadersFn } from './flowdoc-editor-core/previewApi.js'
setPreviewApiAuthHeadersFn(() => getAuthHeaders({ includeContentType: false }))
// 给 flowtask-core 注入鉴权 / upload / userCandidates；必须晚于 userSystem initSync
import './flowtaskCoreInit.js'
import App from './App.jsx'

// Static SEO links are replaced by the route's effects on client navigation.
document.querySelectorAll('[data-docs-static]').forEach((node) => node.remove())

// 禁用 StrictMode，避免开发态 effect 双跑导致重复请求与长连接被 abort 再连。
createRoot(document.getElementById('root')).render(<App />)
