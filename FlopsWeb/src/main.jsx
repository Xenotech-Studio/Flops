import { createRoot } from 'react-dom/client'
import './index.css'
// 初始化用户系统（使用 FlopsWeb 配置）
import { initSync } from './userSystem/index.js'
initSync({
  apiBase: '/api',
  storagePrefix: 'flops',
  storageUserIdKey: 'flops_userId',
  storageTokenKey: 'flops_accessToken',
})
import App from './App.jsx'

// 禁用 StrictMode，避免开发态 effect 双跑导致重复请求与长连接被 abort 再连。
createRoot(document.getElementById('root')).render(<App />)
