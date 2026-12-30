# CoBrowser 通行密钥（Passkeys）与系统 WebAuthn 架构

> 状态：后端 E2EE 凭据同步子系统、桌面端系统 WebAuthn 能力检测与可信选择器、Flops Passkeys 加密库/签名引擎/设备信任管理界面均已落地并通过隔离验收；第三方站点 Apple 密码（需 Apple 受管权限与 Electron Chromium iCloudKeychain 委托接线）及 Flops Passkeys 网页直连桥（需 OS Credential Provider Extension 或 Electron 自定义认证器接口）按边界默认关闭。
> 更新：2026-12-28。相关文档：[COBROWSER-PASSWORD-MANAGER.md](./COBROWSER-PASSWORD-MANAGER.md)、[ENCRYPTION.md](./ENCRYPTION.md)、[device-identity.md](../userdoc/device-identity.md)。

## 1. 两条独立路径与诚实边界

| 路径 | 涵盖范围 | 当前状态 | 明确边界 / 缺口 |
|---|---|---|---|
| **路径 1A：macOS Apple 密码 / iCloud 钥匙串（第三方站点如 npm）** | 官方 `AuthenticationServices` 浏览器授权 | **受权限与运行时限制，安全降级（默认关闭）** | 1) 需向 Apple 申请受管权限 `com.apple.developer.web-browser.public-key-credential` + 嵌入 Developer ID Provisioning Profile + `com.apple.application-identifier`；普通 `com.apple.developer.associated-domains` 需目标域名部署 AASA，**不能覆盖 npm 等第三方站点**。2) 标准 Electron 45.0.0 的 `app.configureWebAuthn({ platformPasskeys: true })` 走 `ASAuthorizationController`（关联域名路径），未将 Chromium `device/fido/mac/icloud_keychain` 浏览器委托接到公开 API。 |
| **路径 1B：macOS 本机 Touch ID（Secure Enclave）** | 仅绑定当前 Mac 的本机 WebAuthn 凭据（可覆盖任意第三方站点如 npm，不同步 iCloud） | **代码与选择器已接入；运行态按真实签名与描述文件自动判定** | 需要正式 Apple Developer 签名 + `Contents/embedded.provisionprofile` + `keychain-access-groups`（`9WLTK2DC27.studio.xenotech.flopsdesktop.webauthn`）+ Touch ID 硬件。未获授权或开发态未签名时安全降级，不破坏现有签名与公证流程。 |
| **路径 1C：Windows 原生 WebAuthn / Hello + 外置安全密钥 / 手机** | `webauthn.dll`（Windows 10 1903+ / Windows 11） | **保留原生默认流程** | Windows 站点触发 WebAuthn 时直接由系统安全弹窗提供 Windows Hello、USB/NFC 安全密钥（含 PIN）及手机混合通行密钥；CoBrowser 不劫持或覆盖原生流程，并接线 `select-webauthn-account` 处理多账号漫游凭据。macOS 上 Chromium 原生支持免 PIN USB/HID 安全密钥（Electron 45 尚未支持 FIDO2 PIN 输入框，见 electron#24573）。 |
| **路径 2：Flops Passkeys（自有 E2EE 跨设备同步）** | 按 Flops 账号隔离、按网站与账号独立新注册、可信设备端到端加密同步、管理界面与本地后端 | **存储/E2EE/设备信任/同步/WebAuthn 签名引擎/管理界面已落地；网页直连桥默认关闭** | Electron 45 未提供自定义软件/同步认证器注入接口。本仓严格禁止注入篡改网页 `navigator.credentials`、禁止伪造验证、禁止用 CDP 虚拟认证器顶替产品路径。后续打通网页自动调用需走 OS 原生凭据提供方扩展（macOS 14+ `ASCredentialProviderExtension` + 浏览器受管权限 / Windows 11 24H2 `webauthn.dll` Plugin Authenticator MSIX）或自编 Electron/Chromium 委托层。 |

## 2. 系统 WebAuthn（路径 1）实现细节

- **运行时能力与签名检查**：[`FlopsDesktop/main/webauthn/platformCapabilities.js`](../../FlopsDesktop/main/webauthn/platformCapabilities.js)
  - 只读检查当前 `.app` 包的 `codesign` 签名与 `Contents/embedded.provisionprofile`，解析 `com.apple.developer.web-browser.public-key-credential`、`keychain-access-groups`、`com.apple.developer.associated-domains` 与 `com.apple.application-identifier`；Windows 上检测 `System32/webauthn.dll` 与系统版本。
  - 仅在运行二进制**真实具备**对应签名与描述文件时才构造 `app.configureWebAuthn(...)` 参数，绝不修改默认 `FlopsDesktop/secrets/entitlements.mac.plist` 或破坏现有签名公证链。
  - 提供只读排查脚本：[`FlopsDesktop/scripts/check-webauthn-entitlements.cjs`](../../FlopsDesktop/scripts/check-webauthn-entitlements.cjs)。
- **可信系统选择器与生命周期绑定**：
  - [`FlopsDesktop/main/webauthn/systemWebAuthnManager.js`](../../FlopsDesktop/main/webauthn/systemWebAuthnManager.js)
  - [`FlopsDesktop/main/webauthn/webauthnPrompt.js`](../../FlopsDesktop/main/webauthn/webauthnPrompt.js) 与独立沙箱视图 `FlopsDesktop/bridge/cobrowser-webauthn-prompt.{html,css,js}`
  - 监听 CoBrowser 持久分区上的 `select-webauthn-authenticator` 与 `select-webauthn-account`，在独立隔离主进程确认窗中呈现可选方式、账号列表、取消按钮与不可用原因。
  - 严格保证每次原生回调只触发一次；切标签页（`applyBounds`）、跨文档导航（`did-start-navigation`）、frame 销毁、渲染进程异常、关窗、锁屏/挂起或登出时立即取消并清理等待提示。
  - 等待确认期间通过只读事件 `browser:webauthnWaiting` 在 CoBrowser 顶栏展示非敏感等待提示，**不向渲染层、AI 或远端中继暴露任何审批接口或凭据内容**。

### Apple `com.apple.developer.web-browser.public-key-credential` 申请前置清单（供人工在 Apple Developer Portal 操作）

#### 已落地的本地产品侧浏览器适配（申请前必需项）
1. **macOS 正式包 `Info.plist` 声明 `http` / `https`**：`FlopsDesktop/package.json` 的 `build.mac.extendInfo.CFBundleURLTypes` 已声明 `http` 与 `https` scheme（仅 macOS，不改 Windows 协议注册，不调用 `setAsDefaultProtocolClient`，不自动设为默认浏览器或修改系统关联）。
2. **macOS 正常模式冷/热启动 `open-url` 直接导航与渲染**：
   - 主进程 [`FlopsDesktop/main/macosBrowserOpenUrl.js`](../../FlopsDesktop/main/macosBrowserOpenUrl.js) 仅在 `darwin && !IS_TRAY_STARTUP_MODE` 下接管有效 `http:`/`https:` 链接（冷启动先入队、渲染层就绪后原子排空；热启动直接拉起主窗并投递；拒绝 `javascript:`/`file:`/`data:`/`flops:` 等非 HTTP(S) 协议；不记录 URL 日志；不转为 AI 指令、不进对话、不跨设备同步；保护托盘模式与非 Mac 行为）。
   - 主进程 `app:openExternal` 增加 macOS 自循环防护：仅当用户主动把 FlopsDesktop 设为系统默认 HTTP(S) 处理器时（`app.isDefaultProtocolClient`），才回落到本地 CoBrowser 避免 `shell.openExternal` 自循环；默认浏览器为 Safari/Chrome 等时行为不变。
3. **本地独立浏览视图与系统外链渲染**：
   - [`FlopsDesktop/src/components/StandaloneCobrowserPane.jsx`](../../FlopsDesktop/src/components/StandaloneCobrowserPane.jsx) 复用既有 `browserView.js`（`GLOBAL_GROUP = "__global__"` + `localOnly: true`、`persist:flopsbrowser`、既有地址栏/搜索归一化、JS 对话框、权限与 WebAuthn 管理器）；已登录用户可通过顶部「设置」→「桌面偏好」→「工具与诊断」→「独立浏览器」进入并随时切回原工作区（顶栏主导航胶囊保持原有 `Chat` / `设置`，不增加常驻按钮），未登录时收到系统 `open-url` 外链也会直接进入该独立浏览视图渲染（登录页本身不展示独立浏览器入口，且不绕过 Flops 账号鉴权、对话与云端功能）。
4. **Electron 45 原生网页 WebAuthn 实测基线（本地隔离 `http://localhost` 安全上下文，无虚拟认证器、无篡改 `navigator.credentials`、未触发本人生物识别）**：
   - `window.isSecureContext === true`、`PublicKeyCredential` 与 `navigator.credentials.create/get` 均为 `[native code]`；`AbortSignal` 预中止返回标准 `AbortError`。
   - `PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable() === false`（`getClientCapabilities().userVerifyingPlatformAuthenticator === false`）；携带 `authenticatorAttachment: 'platform'` 的 `create()` 与 `get()` 在未配置受管权限与 `app.configureWebAuthn` 时均挂起等待认证器直至 `AbortSignal` 超时（`TimeoutError`），**证实当前尚未打通 macOS 原生平台/iCloud 钥匙串端到端注册与登录**。

#### 仍需人工在 Apple Developer Portal 与后续打包层完成的步骤
1. 使用组织账号 **Account Holder** 身份向 Apple 提交 **Web Browser Public Key Credential Requests** 受管权限申请，绑定显式 App ID `studio.xenotech.flopsdesktop`（Team ID `9WLTK2DC27`）。
2. 在 Apple Developer Portal 获批后，为 App ID 启用 **Keychain Sharing**（含 `9WLTK2DC27.studio.xenotech.flopsdesktop.webauthn`）与获批后的浏览器通行密钥受管权限，下载新的 **Developer ID Provisioning Profile**。
3. 打包时将该描述文件嵌入 `Contents/embedded.provisionprofile`，并在签名 entitlements 中补齐 `com.apple.application-identifier`、`keychain-access-groups` 与 `com.apple.developer.web-browser.public-key-credential`（未获批前勿改动默认签名文件，以免 AMFI 拒绝启动）。
4. 第三方站点 Apple 密码还需在 Electron/Chromium 层接线 `device::fido::mac::icloud_keychain`（替代仅支持关联域名的 `ElectronPlatformPasskeysAuthenticator`）。

## 3. Flops Passkeys（路径 2）加密与信任模型

- **后端子系统（Layer 2）**：`backend/subsystems/passkey_system/`（`data.py`、`service.py`、`api.py`），路由挂载在 `server.py` 的 `/api/passkeys/*`。
- **桌面端模块**：`FlopsDesktop/main/passkeys/`（`cbor.js`、`passkeyCrypto.js`、`FlopsPasskeyStore.js`、`FlopsPasskeySyncClient.js`、`FlopsPasskeyAuthenticator.js`、`passkeyManager.js`），管理入口统一接入隔离的 `flops://passwords` 标签页（「通行密钥与设备」分页）。

### 关键安全不变量
1. **密码学设备身份（不信任自报 `device_id`）**：每台设备在本机生成独立 Ed25519 签名密钥对与 X25519 密钥协商密钥对，私钥经 OS `safeStorage` 加密落盘（拒绝不可用安全存储及 Linux `basic_text`）。所有设备读写接口强制校验 `X-Flops-Passkey-*` Ed25519 请求签名、±300 秒时间戳窗口及一次性防重放 nonce（`passkey_auth_nonce`）。
2. **严格 E2EE 与新设备显式批准**：
   - 首台设备引导创建 256 位随机 `K_pk_vault`（epoch 1），不上传明文，**不做服务端或管理员（`steven.pub`）恢复包裹**。
   - 新设备登记后处于 `pending`，服务端拒绝其读写记录（`403 device_not_trusted`）；已信任设备在本地核对指纹与短校验码并完成本机人机确认后，使用临时 X25519 ECDH + HKDF-SHA256 + AES-256-GCM 包裹 `K_pk_vault`，附带批准设备的 Ed25519 签名上传。
3. **撤销与密钥轮换**：撤销任意可信设备时，原可信设备生成 `key_epoch + 1` 的新 `K_pk_vault`，仅为其余存活可信设备重新包裹并重加密所有记录后原子提交；被撤销设备立即失去接口访问权且无法复用旧密钥重新登记。
4. **丢失恢复边界**：若全部可信设备遗失，服务端无法恢复 `K_pk_vault`；用户可通过显式两步确认的「重设通行密钥库」（`POST /api/passkeys/vault/reset`）清空旧密文库并在新设备重新建库，随后在第三方站点重新注册通行密钥。
5. **账号隔离、注销锁定、删除与冲突**：
   - 本地存储按 `sha256(user_id)` 分文件隔离；登出、切换账号、锁屏或挂起立即将内存中的 `K_pk_vault` 归零锁定并取消所有在途确认窗。
   - 删除采用软删除墓碑（`deleted: true`）跨设备同步，避免离线设备复活已删凭据；并发更新使用 CAS `revision`（冲突返回 `409` 及当前服务端密文），客户端解密后按「独立注册随机 `credentialId` 永不覆盖 + 同凭据 `signCount` 取最大值 + 删除墓碑按因果时间优先」合并重试。
6. **每次使用本机本人确认**：`FlopsPasskeyAuthenticator` 强制校验 RP ID / HTTPS origin / PSL 后缀、`excludeCredentials` / `allowCredentials`，拒绝非本机人类发起方（AI/远端），每次创建与断言均通过独立沙箱确认窗（macOS 支持 Touch ID 确认）；私钥仅在本地签发断言时解封，永不暴露给服务端、网页、模型或日志。

## 4. 验收区分（真实平台 / 编译 / 隔离模拟 / 待人工或权限）

- **真实平台与编译已验证**：
  - 后端 `backend/subsystems/passkey_system` 真实 FastAPI + SQLite + Ed25519 验签单测（`backend/tests/test_passkey_system.py`）、`pyright` strict（0 错误）、分层检查、覆写检查、数据库隔离门禁。
  - Electron 45.0.0 真实运行时静默探针（`FlopsDesktop/scripts/probe-passkeys-e2e.cjs`，独立 `--user-data-dir`、`show: false`）：验证真实 `app.configureWebAuthn` 存在与未授权安全降级、网页 `navigator.credentials` 保持 `[native code]` 未篡改、真实 `WebContents` / `WebFrameMain` 选择器与导航取消、真实双设备对本地隔离 FastAPI 后端 + 本地 RP 的注册/审批/第二设备断言验签/未授权拒绝/撤销轮换/跨账号锁库全闭环。
  - FlopsDesktop 26 项纯 Node 单测（新 8 项 + 既有密码库 18 项回归）、所有改动 JS 语法检查、Webpack 开发构建（0 错误）。
- **探针中隔离替代的环节**：探针使用内存临时 `safeStorage` 替代真实 macOS 钥匙串（遵守不触碰真实密钥库原则），并通过本地隔离 RP 与可注射的无弹窗确认回调验证流程。
- **仍需真人或外部权限的环节**：
  - 向 Apple 申请 `com.apple.developer.web-browser.public-key-credential` 及 `keychain-access-groups` 描述文件并做正式签名打包后，在真机验证 Apple 密码与 Touch ID 实站（如 npm）弹窗。
  - 在真实 Windows 10/11 机器上实测 `webauthn.dll` Windows Hello / 外置安全密钥 / 手机扫码弹窗。
  - 未来如要让第三方网页直接调用 Flops Passkeys，需另行落地 OS 级 Credential Provider Extension（macOS `.appex` / Windows 11 24H2 MSIX 插件）或定制 Electron/Chromium 认证器委托。
