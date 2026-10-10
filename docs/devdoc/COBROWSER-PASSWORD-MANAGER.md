# Cobrowser 密码管理与自动填充

> 状态：架构决策已接受；第一阶段为独立可行性原型，尚未接入生产浏览器或开放真实密码保存。
> 更新：2026-10-10。本文持续维护现状、决策、边界、实现与验收记录；不得将目标能力写成已上线保证。
> 对话密钥现状见 [ENCRYPTION.md](./ENCRYPTION.md)；浏览器资源与中继见 [cobrowser 架构](../../FlopsDesktop/docs/cobrowser-architecture.md)。

## 1. 现状与架构决策

继续路线 A：Electron / Chromium 内容层 + 自建周边，不自研 Chromium 浏览器运行时。

前期用户提供的本机包调查记录指出 OpenAI OWL 含 `chrome/browser/` 与 profile importer，可借用浏览器层的密码管理、扩展和导入能力。这是前轮调查背景，本阶段未重新反查安装包，也不是公开 API 保证。

成本依据与估算分开：Chromium 官方构建文档称共享源码缓存约 30 GB（不是所有 checkout 固定 30 GB），Linux 构建至少需要 100 GB 空闲磁盘。Chrome 从 2026-09-08 的 M153 起每两周发布稳定版，Extended Stable 仍为八周。可发布的自研运行时按 3–5 人、6–12 个月，常规跟版按 2–5 人日/次做内部规划估算；这些不是官方统计，也不包括重大冲突和安全紧急修复。

现有 WebContentsView、CDP、代理、持久分区、跨机帧与输入均依赖 Electron 资源模型。替换底层需要重建这些集成和发布链。当前目标中的历史、清数据、书签/登录数据导入、本机密码库都不强制需要完整浏览器层；Cookie 导入的权限与解密仍是独立工程问题。

重新评估条件：cobrowser 独立成为浏览器产品；完整扩展生态成为核心卖点；能长期投入至少两名原生工程师。先验证 CEF 是否解决具体缺口，不把 CEF 当成现成 Chrome 密码管理器，也不直接跳到完整 fork。

来源：[Chromium 构建](https://chromium.googlesource.com/chromium/src/+/main/docs/linux/build_instructions.md)、[Chrome 两周发布](https://developer.chrome.com/blog/chrome-two-week-release)。

## 2. 保护等级与密钥决策

采用与 Google Password Manager **标准加密模式相同的信任等级**：官方理论上具备恢复能力，因此理论上可以解密密码库；这不代表已经达到 Google 的整体安全成熟度。Google 也提供设备端加密，不能把所有 Google 用户都描述成标准模式。参考 [Google 官方说明](https://support.google.com/accounts/answer/11350823?hl=en)。服务商不可读是部分端到端产品的重要卖点，不作为本次交付目标。

不新建 `K_user_private`，不新增独立口令，不在本次删除官方恢复体系。减少第二套解锁、配对、恢复和账号迁移的成本；接受官方恢复权限的风险并明确告知。

目标层级（现有 K_user 的算法、生成与服务器包裹格式以 ENCRYPTION.md 为准）：

```text
登录密码 → KDK → K_user（本机 safeStorage 保护，不再明文落盘）
                    ├─ K_conv / K_agent → 按需交给云端运行
                    └─ K_vault → 仅由密码管理模块使用，永不给 Agent
```

K_vault 必须保留：独立随机 256 位数据密钥，未来可换包裹方式或加独立口令，不必为单纯换包裹重加密全部条目。若旧 K_vault 已泄漏，重包不能撤销旧副本，需另行换数据密钥并重加密。

必须完成的本机迁移：当前 K_user 在 python_core 会话 JSON 与 renderer localStorage 中以 Base64 明文保存，Base64 不是加密。迁移到主进程/受限本机密钥模块的 safeStorage 包裹；解锁后不能把根密钥重新交给 renderer/通用 core。聊天只获得获授权的子密钥。此改造涉及现有聊天调用，不能通过删除 localStorage 一步完成。

首版本机库可先由 safeStorage 包裹 K_vault，保留 key ID、版本与多包裹结构；根密钥迁移及同步接入完成后再增加 K_user 包裹。此阶段不得宣称 K_user 已完成加固。

safeStorage 只提供本机静态保护，不保证对同用户恶意进程安全。Linux 无可用密钥库或 backend 为 basic_text 时拒绝持久保存，绝不静默降级；macOS Touch ID 可作操作确认，不等于自动对每次解密实施硬件访问控制。锁屏清理缓存，重启重新解锁。JS/IPC 无法承诺物理内存绝对擦除；避免日志、剪贴板、临时文件，控制明文存活时间并审查崩溃转储。

## 3. 对外安全边界（上线验收通过后适用）

可引用的目标说明：

> 网页不能枚举或读取密码库，也不能请求其他站点的密码。密码按精确 origin 匹配，只有用户在可信界面选择并确认后才填入。私人登录期间，产品内的 Agent 和远端浏览器通道无法读取、截图或操作受保护页面。密码库在本机加密保存。
>
> 填入的网站能够读取本次填入的密码；隔离世界隔离脚本变量和接口，不隔离共享 DOM。云端运行对话时可以取得 K_conv/K_agent，因此对话内容不是对服务端保密的端到端加密。官方保留 K_user 恢复能力，因此理论上可恢复并解密密码库。我们不承诺抵御已攻破的本机、恶意客户端更新或用户主动将凭据交给第三方。

**目前上述为目标，原型不是已上线的私人登录保护。** 同 origin 的恶意脚本/XSS 仍可读已填密码；精确 origin 匹配不是识别站点善恶的机制。

## 4. 已核实风险登记（本次不修复）

| 现状 | 代码入口 | 后续要求 |
|---|---|---|
| 官方恢复两条腿：K_user 信封与原始登录密码信封 | `FlopsDesktop/python_core/client/srp_client.py` 的 `_encrypt_envelope` / `srp_login`；`backend/subsystems/user_system/srp_apis.py` | 保留并对外说明，不称零知识 |
| 旧注册兼容分支保存明文 password | `backend/subsystems/auth_system/api.py` 注册分支（审查时约 229 行） | 单独退役旧协议；管理员建号、旧 login/change_user_password 也需审计 |
| 邮件恢复接收明文 recovery_secret；DummyNotifier 输出日志/stdout | `backend/subsystems/auth_system/api.py` 的 `email_recovery_secret`；`notifier.py` 的 `send_recovery_secret`（约 118 行） | 禁止敏感日志；未来用户自持恢复应仅在客户端处理 |
| K_user 本机明文副本 | `FlopsDesktop/python_core/shared/storage/storage.py`；`FlopsDesktop/src/index.js` | 必须规划 safeStorage + 根密钥进程隔离；本次骨架不改变现有登录 |
| 历史信封可能存在备份/导出/工单 | [Tier 3 SOP](./tier3-recovery-sop.md) | 将来若升格旧账号，不能靠清在线字段作保证；轮换根密钥与未托管的新密码。历史旧密文无法撤销已获权限 |
| 通用本机 shell/读文件能接触会话文件 | `FlopsDesktop/python_core/shared/service/runtime_service.py` | safeStorage 不是完整沙箱；私人登录不能仅拦浏览器一个命令入口 |

## 5. 三层实现与数据格式

1. 主进程 `PasswordService`：密码库加密存储、精确 origin 筛选、用户授权、文档/帧身份绑定、私人登录状态、锁定及审计。主进程验证 IPC sender/senderFrame，不信任页面传来的 origin 或权限。
2. 网页专用 sandbox preload：contextIsolation=true、nodeIntegration=false；只做顶层表单识别及一次性填充，不 exposeInMainWorld，不使用可伪造的 console/postMessage 作为权限通道，不提供枚举密码库 API。主进程通过 WebFrameMain.send 与 preload 的 ipcRenderer 私有收发通信。
3. 独立 chrome view：可信账号选择、保存/更新确认、管理删除 UI。页面内 DOM 浮层可被网站观察与干扰，MVP 不用它承载凭据选择或授权。

数据格式 v1：vaultId、keyId、schemaVersion、包裹列表；每条 entryId/revision/nonce/ciphertext/tag。随机 96 位 nonce、AES-256-GCM；AAD 绑定 vaultId/entryId/schemaVersion/revision。origin、username、password、时间等业务内容放入密文。包裹项区分 safeStorage-local 与未来 kuser-aes-gcm，不把任意公钥包裹作为 IPC 能力。schema 骨架不代表已实现加密存储。

## 6. 识别、填充与保存

精确 origin = scheme + host + 有效 port；只接受 HTTPS（探针允许 loopback HTTP），eTLD+1 仅分组不授权。显示规范化主机名/必要时 Punycode；不同子域、协议、端口不互填。

MVP：顶层可见、可编辑的 password 字段，加同表单相邻 username/email/text；拒绝隐藏、disabled、readonly、含多个密码字段的歧义表单、注册/new-password 和跨 origin action。多表单交由可信 UI 明确选择；SPA 在用户操作时重新扫描，DOM ready/MutationObserver/focus 可用于后续提示。iframe（含同域）及 shadow DOM 首版不支持，不以顶层 origin 代替 frame origin。

聚焦仅提示，不自动填；用户点击账号才授权。每次绑定实际 WebContents、主 frame、文档随机 token、origin 和导航 generation；导航/销毁使未完成授权失效，填充前重新校验，DOM 目标被替换则重新选择。程序化设置原生 value setter 后派发 input/change；网站可能拒绝合成事件，不能保证全站兼容。

保存：仅在私人登录且用户授权的捕获窗口观察 submit/input；不能把 form.submit 事件等同登录成功。导航、表单消失、页面变化仅作为建议保存的启发式，最后由用户确认。登录失败不得覆盖原记录；更新须明确确认。无上传页面脚本字符串、无凭据 console 日志、不记录密码到对话。

## 7. 私人登录与跨机

进入保护必须先封锁新 Agent/远端任务，停帧流与监听、清缓存、取消/排空进行中的操作，确认停稳后才允许填充。结果返回前复核 generation，丢弃保护前启动、保护后返回的结果。已发送的旧帧无法撤回，所以保护生效之前禁止注入凭据。

不能仅检查 ctx.origin=agent：当前远端也可能被归成 user；需在可信入口标明本机用户/Agent/远端来源，默认拒绝未知来源。逐项接入：execCommand、frame.next/grab/start、推送帧回调、read/query/eval/CDP、input、DevTools、窗口捕获、其他会话共享同一实体、诊断/录屏与通用 shell 访问。生产接入前必须完成入口审计；仅模块 guard 的测试通过不等于这些通道已接入。

保护跨导航保持，导航只撤销填充授权，不能自动解除保护。结束前清除敏感 DOM/销毁并重建页面实体，撤销旧 CDP 会话与残留任务，再开放受控通道；保留的登录 Cookie 仍代表账号权限，恢复 Agent 操作需用户明确授权。OS 级录屏/同权限恶意进程不在浏览器 guard 可保证的范围。

密码在页面所在设备解密，只填该设备本机页面。MVP 不通过中继传密码，也不允许远端替用户发出填充授权；远端标签提示在页面所在设备完成登录。

## 8. MVP、计划与验收

范围：本机库、工具栏选择账号填充、保存/更新确认、管理删除、私人登录保护。

不做：iframe、跨设备同步、远端填充、密码生成、泄露检测、Passkey、OTP、Chrome 导入。

规划估算：可行性验证 2–3 天 → 功能闭环约 1 周 → 交付加固 1–2 周；2–3 周内测、3–4 周小范围。生产私密模式入口审计与本机密钥隔离是放量门槛，不用日历取代验收。

验收：伪造 IPC/子 frame/其他 WebContents；同形字、子域与跨 origin form action；隐藏/替换字段；填充中导航/重定向/SPA；错误密码不覆盖；锁屏/重启/删除；Linux basic_text；Agent 和远端读写/帧/在途请求拿不到凭据；无真实秘密出现在磁盘、日志、对话、错误上报中。

## 9. 第一阶段实现与证据

实现入口：[PasswordService](../../FlopsDesktop/main/passwords/PasswordService.js)、[sandbox preload](../../FlopsDesktop/bridge/cobrowserPasswordPreload.js)、[格式草案](../../FlopsDesktop/main/passwords/vault-format.schema.json)、[Electron 探针](../../FlopsDesktop/scripts/probe-password-manager.js)。

复现：在 FlopsDesktop 运行 `npx electron scripts/probe-password-manager.js --real-sites`。独立临时 userData，不使用用户 Cookie；只填虚构凭据，不提交表单；探针输出结果不输出凭据。结束后输出临时 profile 路径，可删除该探针目录。真实站点失败会记 blocked，不将联网失败伪装为实现通过。

2026-10-10，macOS / Electron 40：10 组本地断言通过，GitHub 登录页识别并填入通过，GitLab 未检测到支持的顶层表单（blocked，未证明 SPA 兼容性）。本地 SPA 使用 history.pushState + 替换字段 fixture 通过，真实 React/Vue 受控组件仍需后续专项测试。

| 已验证 | 结果 |
|---|---|
| executeJavaScriptInIsolatedWorld 自定义 world、sandbox preload 私有 IPC | 网页读不到隔离变量、require、ipcRenderer 或文档 token；未向网页公开 bridge |
| origin / 单次授权 / sender 验证 | 不同子域/端口/同形字不匹配；其他 WebContents 伪造回复被拒；授权不可重放 |
| 页面行为 | 顶层识别、隐藏字段排除、input/change、SPA 重新扫描；页面能读取已填密码（预期边界） |
| 导航 / 表单变化 | 导航前授权失效、隐藏目标拒填、跨 origin action 拒绝；导航不解除私人状态 |
| 私人 guard 原型 | 拒绝经 guard 的 JS 读取、capturePage、sendInputEvent；进入保护等待在途操作排空，拒绝旧结果 |

尚未验证/实现：生产 execCommand 与帧管线接入、持续推流缓存清除、通用 shell/桌面捕获隔离、真实点击 chrome UI 授权、子 frame 伪造、React/Vue、Windows/Linux、保存/更新/加密落盘、safeStorage/K_user 迁移、锁屏。**本阶段没有修改 browserView，也没有给真实用户页面开启保护或密码管理。** 后续必须在所有读取与输入入口接入，不得把原型的 guard 单测当成端到端保护完成。

构建检查：`npx webpack --config config/webpack.config.js --mode development` 成功，现有 ChatTab 的 conversationReferences 导出不匹配产生 2 条警告（本阶段未改这些文件）。三个新增 JS 的 `node --check` 通过。主仓数据库隔离门禁在 Homebrew Python 下 25 项通过（系统 Python 缺 pytest/redis）。完整 backend/tests 尝试后出现 43 个 collection errors；server golden 缺 FLOPS_TRANSPORT_PRIVATE_KEY_PATH 测试配置，steward golden 的 user_apis 导入失败。未读取生产密钥补齐环境，不能宣称后端回归通过；本次无后端实现改动。

原型文件独立于生产 browserView，默认不加载；不新增 browser 中继命令，因此本阶段不改变 runtime_service 白名单。后续若新增中继命令，必须同步白名单，但密码明文与根密钥不允许进入中继。

## 10. 未来升级

若将来改为官方不可读，用独立口令包裹 K_vault，取消该库的 K_user 包裹；未泄漏 K_vault 时只重包，不重加密条目。若官方已恢复旧 K_user 并取得旧 K_vault，或旧包裹与密文仍在备份里，该步骤不能收回旧权限；要获得新的保密边界必须轮换 K_vault 并重加密，旧副本依旧不具追溯保密。

## API 参考

- [Electron webContents](https://www.electronjs.org/docs/latest/api/web-contents)：executeJavaScriptInIsolatedWorld；world 0 为网页、999 为 contextIsolation preload；自定义 world 不自动拥有 preload 的 IPC。
- [Sandbox](https://www.electronjs.org/docs/latest/tutorial/sandbox)：sandbox preload 仅有受限 require，不能像普通 Node 模块随意 require 本地文件；生产需打包或使用单文件 preload。
- [safeStorage](https://www.electronjs.org/docs/latest/api/safe-storage)：本机 OS 保护及 Linux backend 差异。
