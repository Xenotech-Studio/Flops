import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import './theme-dark-flops-chat-ui.css'
// 初始化用户系统（使用 FlopsWeb 配置）
import { initSync } from './userSystem/index.js'
initSync({
  apiBase: '/api',
  storagePrefix: 'flops',
  storageUserIdKey: 'flops_userId',
  storageTokenKey: 'flops_accessToken',
})
import App from './App.jsx'

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
