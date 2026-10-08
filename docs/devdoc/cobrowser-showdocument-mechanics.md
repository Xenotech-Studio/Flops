# Flops「网页 → CoBrowser → Cocoder」互通机制调研报告

> 来源：Codex CLI 调研（session `01a119ce-47f8-7b40-829c-4a8e8979e0f0`，2026-10-08）
> 约束：只读调研，未修改任何文件。行号对应调研时工作区；本文作为历史调研归档，不代表后续代码的当前状态。

## 核心结论

`window.flops.showDocument` 是**网页向 Flops 提交"打开资源请求"的异步桥**。
浏览器所在设备的**主进程接收并挂起**请求 → **查看端 Flops UI 负责授权、选择执行端、核对路径、调用 Cocoder** → 结果送回原网页。

**授权和实际打开动作并不全部发生在浏览器主进程中。**

---

## 1. Flops 是什么

以云端 agent 为中心、通过多客户端与用户交互、调用各设备能力完成工作的产品。
云端负责持续推进对话与工具循环；设备提供文件、浏览器等执行能力。

| 概念 | 在本机制中的作用 |
|---|---|
| **执行端** | 路径/浏览器资源实际所在设备；通过设备 ID 路由 |
| **CoBrowser** | 桌面端内建浏览器；网页由 Electron `WebContentsView` 承载 |
| **查看端** | 用户当前观看浏览器、处理确认卡的 Flops 界面；**可以位于另一台设备** |
| **Cocoder** | 产品内代码工作区；管理目录根、文件标签、编辑器；文件操作走指定执行端 |
| **ref 系统** | 把文件/网页/文档作为结构化引用带入对话；本地文件引用含设备+路径 |

`showDocument` 与引用点击最终复用 `openCocoderRef`，但它**不是**发一条聊天消息、**也不需要**启动 LLM 回合。

---

## 2. 三个执行环境（关键区分）

| 环境 | 能拿到什么 | 依据 |
|---|---|---|
| **网页环境** | 只有注入的 `window.flops`；`contextIsolation`+`sandbox` 开、`nodeIntegration` 关 | `browserView.js:3649` |
| **Electron 主进程** | 创建网页视图、注入 API、处理自定义协议、保存挂起请求 | `browserView.js:3917` |
| **Flops 外壳渲染环境** | `CobrowserPane`/`ChatConversationPanel`/Cocoder；用 preload 的 `window.flopsCore` | `preload.js:33` |

**`window.flops` ≠ `window.flopsCore`**：
- 前者 = 给网页的**有限公开能力**；
- 后者 = 产品外壳使用的**内部桥**。

网页调 `showDocument` 第一跳是 **`fetch` 自定义协议**，不是 `ipcRenderer.invoke`。

---

## 3. `window.flops.showDocument` 机制

### 3.1 API 形状

```ts
window.flops.version === 1

window.flops.showDocument({
  uri?: string, path?: string, deviceId?: string,
  selection?: { start: {line,character}, end: {line,character} }
}): Promise<{ success: boolean, reason?: string, kind?: "file"|"dir" }>
```

| 项目 | 当前行为 |
|---|---|
| 注入位置 | 页面**主世界**；只给**顶层 frame** 安装（`browserView.js:4695`） |
| 注入时机 | CDP 注册新文档脚本 + 导航后补注入 |
| 冻结 | API 对象 `Object.freeze`；`window.flops` 属性不可写不可配置 |
| 路径优先级 | 非空 `uri` 优先，否则 `path` |
| 行号 | 接收零基，转 Cocoder 一基；忽略 `character` |
| 返回内容 | 只有结果和类型；**不返回文件内容** |

### 3.2 端到端时序（B=浏览器设备, V=查看端, F=文件设备）

```
网页按钮 → 网页脚本 showDocument()
        → fetch flops-dlg://show-document?n=nonce&u=路径&d=设备&s=选区
主进程(B) → 检查来源/限流/路径格式 → 建 requestId
         → dialogWaiters 保存 finish → pendingShowDocument
         → windowSummary 广播给查看端
查看端(V) → 读 V 本机授权表 → 确定 F → showdoc.resolve →
         ← 类型/真实路径/根匹配
         [未授权: 显示确认卡 | 已授权: 自动继续]
         → onShowDocument 回调
         → 根外: 用户选择加根
         → Cocoder stat/list 预检
         → 切换 V 的 Cocoder → 开文件/定位目录
主进程(B) ← showdoc.answer → finish + 清挂起
网页      ← JSON Response
```

### 3.3 跨设备命令通道（`showdoc.*`）

```
查看端 UI → POST /api/cobrowser/exec          (server.py:6328)
         → 服务端鉴权、执行端在线与能力检查
         → WebSocket run_tool(local_browser_relay)   (server.py:12518)
         → python_core 中继命令白名单          (runtime_service.py:7271)
         → 回环 HTTP POST /exec + X-Flops-Browser-Token  (browser_bridge.py:140)
         → Electron main.execCommand
```

**同机的 `showdoc.*` 也优先走中继**；中继失败且目标就是本机时，才回退 preload → `browser:command` IPC → 同一个 `execCommand`。

### 3.4 幂等与超时

- 主进程保证等待请求**只应答一次**（`browserView.js:5318`）；
- 查看端用 `showDocSettledIds` 避免组件切走重挂后重复处理；
- **没有查看端处理时，即便站点已授权，也可能等到 180 秒超时**——因为授权判断和打开动作都在查看端。

---

## 4. 安全与授权

| 层 | 机制 |
|---|---|
| **origin 白名单** | `settings.js:104` 的授权表 `[{origin, scopes, at}]`；scope 目前只有 `showDocument`，`*` 为未来预留 |
| **永久授权** | `grant({origin, scope})` / `revoke({origin})`，落盘由 `ipcHandlers.js:173` |
| **限流** | 最近一分钟内的请求时间戳（`browserView.js:3694`） |
| **路径校验** | `showdoc.resolve` 走 realpath/stat + Cocoder 根匹配（`browserView.js:5378`） |
| **根外目录** | 用户显式选择"加根"（`ChatConversationPanel.jsx:8894`） |

---

## 5. 能否复用给其他产品功能

**可以复用这种设计，但当前不是"加个方法就自动接通"的通用能力总线。**
公开对象只有 `version` + `showDocument`；合法授权 scope 也只有 `showDocument`。

新增功能需要补齐：

| 部分 | 可参考 |
|---|---|
| 网页方法/参数/结果契约 | `WEB_API_JS` |
| 来源/参数/限流/生命周期检查 | `onShowDocumentRequest` |
| 挂起请求与状态投影 | `dialogWaiters`、`pendingShowDocument` |
| 授权 scope 与确认界面 | settings 授权表、`CobrowserPane` |
| 产品功能回调 | `onShowDocument` → `onCobrowserShowDocument` |
| 跨设备命令与回执 | `showdoc.resolve/answer` + 执行端白名单 |

---

## 6. ⚠️ 文档与代码不一致处（值得注意）

| 文档说法 | 代码实际 |
|---|---|
| 主进程核对 `Origin` 头 | **实际读 `req.referrer`**；无可解析来源时**只靠 nonce** |
| 路径检查统一防符号链接越根 | 正常分支如此；**降级分支没有 realpath** |
| `success:true` 保证文件已打开 | 文件分支**预检+建标签+投递定位后就返回**，没等编辑器读取完成 |
| 文件打开后一定在树中定位 | 受"自动定位"偏好控制；**失败不影响成功结果** |
| 所有失败都不抛异常 | fetch 链异常会转 `unavailable`；**链外参数转换无总 catch** |
| Cocoder 读文件总走 `local_read_file` | **旧注释**；现在用 `readFileForView`，404/501 才回退 |

**另**："仅顶层注入"是代码事实，但**来源校验没有独立检查发起 frame 身份**——不能扩大为"所有子 frame 场景都严格验证"。

---

## 7. 关键文件索引（建议阅读顺序）

| 文件:行 | 解决什么 |
|---|---|
| `FlopsDesktop/docs/cobrowser-web-api.md:48` | 对外 API 契约 |
| `FlopsDesktop/docs/cobrowser-architecture.md:7` | 浏览器资源与查看端模型 |
| `FlopsWeb/src/pages/Admin.jsx:2864` | **仓库内真实网页调用案例** |
| `FlopsDesktop/main/browserView.js:4695` | 注入脚本 + 自定义协议请求 |
| `FlopsDesktop/main/browserView.js:5295` | 接收/检查/挂起/超时/结果掩码 |
| `FlopsDesktop/main/browserView.js:5378` | 目标设备 realpath/stat + 根匹配 |
| `FlopsDesktop/src/components/CobrowserPane.jsx:2371` | 查看端完整编排 |
| `FlopsDesktop/main/settings.js:104` | origin/scope 授权模型 |
| `FlopsDesktop/main/ipcHandlers.js:173` | 授权读取/grant/revoke/落盘 |
| `FlopsDesktop/src/components/ChatConversationPanel.jsx:4734` | Cocoder 打开文件与目录落点 |
| `FlopsDesktop/src/components/ChatConversationPanel.jsx:8894` | 根外目标目录选择与加根 |
| `server.py:6305` | UI → 执行端浏览器中继入口 |
| `FlopsDesktop/python_core/shared/service/runtime_service.py:7219` | 执行端中继白名单 |
| `FlopsDesktop/python_core/shared/service/browser_bridge.py:119` | Python 执行端 → Electron 回环桥 |
| `FlopsDesktop/main/browserView.js:7135` | 结果回到原网页的最后一跳 |
