# Cobrowser 密码管理与自动填充

> 状态：本机功能闭环已接入，待小范围内测；私人登录模式降级为未来可选项，未实施。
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
                    └─ K_vault → K_data（记录数据密钥）→ 仅由密码管理模块使用，不提供给 Agent 的取钥 API
```

K_vault 必须保留：独立随机 256 位数据密钥，未来可换包裹方式或加独立口令，不必为单纯换包裹重加密全部条目。若旧 K_vault 已泄漏，重包不能撤销旧副本，需另行换数据密钥并重加密。

必须完成的本机迁移：当前 K_user 在 python_core 会话 JSON 与 renderer localStorage 中以 Base64 明文保存，Base64 不是加密。迁移到主进程/受限本机密钥模块的 safeStorage 包裹；解锁后不能把根密钥重新交给 renderer/通用 core。聊天只获得获授权的子密钥。此改造涉及现有聊天调用，不能通过删除 localStorage 一步完成。

当前本机库由 safeStorage 包裹 K_vault，K_vault 用 AES-GCM 包裹独立 K_data，K_data 加密条目。保留 key ID、版本与多包裹结构；未来用 K_user 增加跨设备包裹，不伪造已有账户 K_user 集成。现有聊天 K_user 的 JSON/localStorage 明文副本本轮不迁移，列为独立待办；此阶段不得宣称整个应用的密钥均已加固。

safeStorage 只提供本机静态保护，不保证对同用户恶意进程安全。Linux 无可用密钥库或 backend 为 basic_text 时拒绝持久保存，绝不静默降级；macOS Touch ID 可作操作确认，不等于自动对每次解密实施硬件访问控制。锁屏清理缓存，重启重新解锁。JS/IPC 无法承诺物理内存绝对擦除；避免日志、剪贴板、临时文件，控制明文存活时间并审查崩溃转储。

## 3. 对外安全边界（本机版）

> 网页没有读取或枚举密码库的接口，也不能请求其他站点的密码。填充按精确 origin 匹配，仅在用户从工具栏管理界面或字段候选中主动选择账号后执行。密码库文件中的账号、密码与记录数据密钥均以密文保存，不主动把明文凭据写入磁盘或日志。
>
> 本版本没有私人登录模式。用户登录期间，已有权限的 Agent 与远端查看方仍能看到并操作页面，包括输入过程；具备页面脚本读取能力的 Agent 可能读到填写值，即使屏幕显示的是密码圆点。本产品在这一点没有“防 AI 偷看”的额外优势，可类比 Chrome 加 Agent 插件的访问模型，但不代表两者整体安全性等同。
>
> 被填入的网站能够读取本次密码：隔离世界保护脚本变量和 IPC 接口，不保护共享 DOM。云端运行对话时能够取得 K_conv/K_agent，因此对话内容不是对服务端保密的端到端加密。官方保留 K_user 恢复能力，未来 K_user 包裹密码库后官方理论上可恢复密码库。

当前本机库仅有 safeStorage 包裹，没有上传或 K_user 包裹，不能把“理论官方恢复等级”误写成已实现远端恢复。库按本机浏览器 profile 保存，**不按 Flops 账号隔离**，同一系统账户使用同一 profile 可访问；UI 明示此范围。删除是应用层删除，不保证 SSD/备份中的历史密文物理擦除。

“明文不落盘”指密码库代码的主动持久化行为，不覆盖网站自行存储填入值、浏览器/系统崩溃转储、同用户恶意程序、用户主动导出或已有聊天 K_user 明文副本。精确 origin 匹配不防同 origin XSS。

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

1. 主进程 `PasswordService`：密码库加密存储、精确 origin 筛选、用户授权、文档/帧身份绑定与锁定。私人登录状态仅保留未接入的原型。主进程验证 IPC sender/senderFrame，不信任页面传来的 origin 或权限。
2. 网页专用 sandbox preload：contextIsolation=true、nodeIntegration=false；执行顶层表单识别、本站字段提示及一次性填充，不 exposeInMainWorld，不使用可伪造的 console/postMessage 作为权限通道，不提供枚举密码库 API。主进程通过 WebFrameMain.send 与 preload 的 ipcRenderer 私有收发通信。
3. 独立 chrome view：保存/更新专用确认、管理删除与工具栏填充兜底。字段候选由隔离 preload 的封闭 Shadow DOM 浮层展示；页面可检测/干扰它，不将它视为可信浏览器 chrome。凭据授权和精确 origin 校验仍在主进程。

数据格式 v1：vaultId、keyId、schemaVersion、包裹列表；每条 entryId/revision/nonce/ciphertext/tag。随机 96 位 nonce、AES-256-GCM；AAD 绑定 vaultId/entryId/schemaVersion/revision。origin、username、password、时间等业务内容放入密文。包裹项区分 safeStorage-local 与未来 kuser-aes-gcm，不把任意公钥包裹作为 IPC 能力。当前实现 PasswordVault：safeStorage-local 包裹 K_vault；dataKeyWrap 用 K_vault 包裹 K_data，AAD 为 `[1,vaultId,keyId,"data-key"]`；条目由 K_data 加密。写入临时文件仅含密文，0600 权限、fsync 后原子替换；损坏、认证失败、不可用 OS 密钥库均拒绝覆盖。

## 6. 识别、填充与保存

精确 origin = scheme + host + 有效 port；只接受 HTTPS（探针允许 loopback HTTP），eTLD+1 不授予填充权限；仅允许下述登录结果观察使用同注册域关系。显示规范化主机名/必要时 Punycode；不同子域、协议、端口不互填。

MVP：顶层可见、可编辑的 password 字段，加同表单相邻 username/email/text；拒绝隐藏、disabled、readonly、含多个密码字段的歧义表单、注册/new-password 和跨 origin action。字段提示绑定当前聚焦字段所属表单；工具栏填充目前要求唯一可识别表单。SPA 在聚焦/用户操作时重新扫描，MutationObserver 负责浮层生命周期。iframe（含同域）及 shadow DOM 首版不支持，不以顶层 origin 代替 frame origin。

填充交互：**字段级提示 + 工具栏兜底**。聚焦受支持的用户名/密码输入框时，只在精确 origin 有已保存账号的情况下显示候选及“管理密码…”入口。用户点击候选或方向键选择后回车才填充，不自动填写。失焦、Esc、点别处、字段删除/隐藏、窗口失焦、导航或 30 秒超时收起。滚动/缩放时重新定位，空间不足向字段上方展开。多账号完整列出，长列表内部滚动。

选择页内方案的理由：可直接使用字段 viewport rect、原生滚动/DOM 生命周期，无需改动跨设备帧管线或将坐标换算成主窗口/屏幕坐标。原生 view 在页面隔离上更强，但需处理 WebContentsView 偏移、缩放、遮挡、切标签和多屏；后续可替换展示层。

页内浮层采用随机名称的固定定位节点、封闭 Shadow DOM 和独立构造样式表，使用 popover 顶层以减少裁剪/普通网页遮挡，不占页面布局。**页面仍能检测、删除、移动浮层或伪造外观；Shadow DOM/随机名称不是安全边界，也不能承诺防点击劫持。** 仅把本站账号名及不透明条目 ID 发到隔离 preload，不发送密码列表；不公开主世界接口，不接受脚本合成点击。点击检查可信事件、当前聚焦字段与点击位置；主进程校验当前主 frame、文档 token、origin、导航 generation、候选 ID 集合及 30 秒一次性 focus 授权，再读取单条密码。不同 origin 永不互填。网站仍可读取最终填入的本次密码；Agent/远端访问边界不变。

填充前及用户名 input/change 回调后再次检查字段身份、可见可编辑状态、form action 和焦点；导航/销毁/DOM 替换使旧选择失效。密码框替换时拒填，用户可使用工具栏重新选择。页面可能拒绝合成 input/change，不保证全站兼容。iframe 与 shadow DOM 内的登录字段仍不支持。

保存（自动检测，仍需确认）：隔离 preload 在可信 submit、登录/继续按钮点击、输入框 Enter 的捕获阶段，先读取唯一受支持表单的值；主进程按实际主 frame、文档 token 与 HTTPS origin 验证，不接受网页声称的 origin。普通页面按 DOM/可见性事件合并扫描字段元数据（不轮询或读取密码值）；存在提交候选时每 300ms 采样一次布尔 DOM 信号。

- **导航型**：同 origin，或同注册域、同端口的 HTTPS 子域之间 URL 改变，页面加载完成，可见密码框消失、无可见错误/验证码字段，且目标路径没有 login/auth/verify/MFA/error/reset/register 等完整路径段，连续稳定 2.5 秒后提示。例如 `/console/login-redirect` 不再因包含 login 子串而被排除；`/user/verify` 仍需新的明确退出控件才可判成功。
- **SPA 型**（包括 URL 未变）：同样要求表单消失、没有错误/验证码，并出现提交前不存在的明确“Log out / Sign out / 退出登录 / 登出”控件，稳定 2.5 秒。仅头像、账号文字或表单消失不足以判成功。站内 URL 改变的 SPA 适用导航型规则。
- **人机校验/验证码**：识别到可见 challenge 时视为登录进行中，暂停普通 30 秒候选超时及密码框持续存在的清理计时，不产生成功提示。校验消失后重新开始最多 30 秒普通观察，密码框计时与成功稳定期重新开始；从首次提交起总保留上限 120 秒，同凭据重复提交不续期，反复开关校验也不突破上限。主进程轮询即使收不到 DOM 回复仍执行上限清理。
- **失败/清理**：校验外可识别的可见错误（role=alert、aria-invalid、常见 error 类）仍丢弃；校验容器内的说明/重试提示不作为账密失败，但明确的账号/密码错误和无效输入仍拦截。未处于校验时，导航后密码框持续存在 2.5 秒、原页面持续存在 8 秒丢弃；导航离开允许观察的范围立即丢弃（不同注册域、HTTPS 降级、跨子域端口变化、URL 内含用户名/密码等），返回原站不恢复已丢弃候选。没有校验的普通流程仍最多 30 秒。销毁、锁屏/挂起清空；JS 无法保证物理内存擦除。
- **多步登录**：只在账号步骤提交/继续时保留同 origin 的 autocomplete=username 或 email 值，最长两分钟；密码步骤提交才创建候选。跨站流程、未标注的用户名步骤可能漏检，手动入口兜底。
- **去重**：一次候选只产生一次提示；仅在确认窗口被接受展示后，才对同标签、同凭据启动两分钟去重（包括取消、关闭提示）。成功但因密码未变、永不询问或已有确认而跳过时，不记为“已询问”。短期缓存只保存 origin、随机会话 HMAC 凭据指纹与账号范围摘要，不保存密码/明文账号；到期清理。删除凭据后，清除所有本机标签中该 origin+username 的短期去重；管理页“重新询问”清除该 origin 的短期去重。删除不改变独立的“永不询问”持久偏好。成功后才在本机解锁密码库比较；同 origin+username 且密码未变不打扰，变更只提示更新，绝不自动覆盖。安全存储不可用时自动提示静默跳过，手动入口显示错误。其他标签已有确认时不覆盖该确认。
- **确认与兜底**：chrome view 专用保存/更新界面与管理列表分开展示，显示实际 HTTPS origin（不信任网页标题）、账号、默认固定打码密码；点击显示仅临时展示 15 秒，失焦重新打码。按钮为“保存/更新密码”“不保存”“此网站永不询问”；自动提示确认/拒绝后关闭，手动捕获后返回管理页。永不询问按精确 origin 持久保存，可在管理页恢复，不删除已有账号、不禁止主动填充；它只抑制自动保存提示，手动捕获仍可用。偏好使用数据密钥 AES-GCM 加密，AAD `[1,vaultId,keyId,"preferences"]`，旧 v1 无此可选字段时视为空列表。候选确认阶段最长两分钟，取消/关闭/锁屏清除；保留钥匙 → “保存当前输入…”，移除“下次提交时询问保存”开关。

这是启发式，**不是服务器认证成功证明**：自定义错误 DOM、没有密码框的失败中转页、延迟超过稳定窗口的错误仍可能误提示；慢登录、SSO、验证码、多 iframe、shadow DOM、非标准提交及非中英文退出控件可能漏提示。Cookie/session 变化不参与判定（失败/分析请求也会写 Cookie），也不读取 Cookie 内容。用户必须核对确认，不将“识别成功”作为任何访问授权。不向 Agent/中继上传捕获值、不写进对话；仍不阻断其独立读取页面。


登录结果跨子域观察（2026-10-13，后续修复）：

- 旧版探针实测：自动提交已捕获，但 `passport.compshare.cn/redirect` → `console.compshare.cn/home` 第二次 `did-start-navigation` 后候选立即消失，未轮到成功观察；同 origin `/console/login-redirect` 保留候选却不提示。两项修复后 prompt=true。以上为隔离 HTTPS fixture，不是真实账号认证；用户成功页 URL 尚待确认，不能把复刻的目标 URL 当作现场已证实事实。手动捕获可用本身也不证明自动 submit/click 入口一定触发。
- 保留候选只扩展到同注册域、同端口 HTTPS 子域，使用直接运行时依赖 `psl@1.15.0`（仓库已有的间接依赖版本）识别公共与私有后缀；拒绝 `a.github.io` → `b.github.io`、不同 co.uk 租户、未知后缀间跳转、IP 间跳转、同形字、伪后缀和 HTTP 降级。PSL 数据应随依赖维护更新；未知后缀跨主机默认拒绝。
- **观察范围不是凭据授权范围**：捕获来源 origin 从不改写，保存/更新/“永不询问”仍归原登录页；确认 UI 显示原站点，密码不发给跳转页。字段候选、工具栏填充、form action 和所有 IPC 授权继续精确 origin；探针验证可在 console 页确认保存 passport 凭据，但尝试将它填入 console 表单会拒绝。不同子域可能由不同主体控制，因此该调整可能增加保存询问误报，但不增加目标子域读取凭据的权限；用户仍须确认成功，绝不自动保存。
- 路径正则由子串改为完整路径段；未取消真正验证/登录/错误路径保护。`did-start-navigation` 已处理导航，`did-navigate-in-page` 已刷新私有通道，300ms 轮询每次取当前 `wc.getURL()`；探针证明 pushState 无需补监听。`loaded` 仍是 document.readyState=complete；延迟资源期间不提示，完成加载后再稳定 2.5 秒，不因慢资源而提前认定成功。超出既有候选期限仍可能漏提示，手动入口兜底。
- 新探针 `scripts/probe-password-redirects.js` 覆盖 CAPTCHA 后跨子域中间跳转、路径子串、SPA、慢加载、不相关站点与真 verify 路径；`--baseline` 仅记录旧行为，不将缺失提示当作断言成功。日志仅输出合成 URL/布尔状态，不记录真实凭据。未新增中继命令、未改帧管线。
- 验证：17 项单测通过；重定向探针的旧版与新版对照、CAPTCHA、普通导航、SPA、多步、错误登录、删除重登、字段浮层回归通过；webpack 与改动 JS 的 node --check 通过。后端全量测试仍有 30 项测试配置缺失收集错误，server golden 缺测试 transport key；steward golden 通过。

CAPTCHA 等待支持（2026-10-13）：

- 旧逻辑没有直接把 challenge=true 当作失败，但先执行“密码框还在 8 秒”清理；弹层下面的原登录表单仍可见，会导致用户完成滑块之前候选已丢失。`PasswordService` 还另有固定 30 秒清理，现统一使用 `LoginAttempt.expire`，避免只改状态机却仍被外层计时清理。
- preload 增加顶层可见 captcha/geetest/yidun 标记、相关 iframe src/title 和带明确人机/安全验证说明的 dialog 检测；不读取跨域 iframe 内容，不自动解题。校验容器内 role=alert 的说明不再误判为账密错误，明确密码错误仍优先。没有可识别外部标记的跨域组件、shadow DOM、自定义文本仍可能漏识别；不能宣称支持所有 CAPTCHA。
- `scripts/probe-password-captcha.js` 使用临时 profile、虚构凭据和真实隔离 preload/IPC/保存窗口，模拟弹层保留底层密码框、停留 10 秒（`--long` 为 32 秒）后同 origin 导航，另测校验弹层中的明确密码错误不得保存。`--no-alert` 可排除 alert 提示干扰，单独验证密码框 8 秒超时。单测覆盖超过 30 秒等待、完成后新稳定期、真实错误、取消、重复提交、跨 origin 和无 DOM 回复的两分钟硬上限。
- 修复前对照（`ac6f7c2`，临时目录运行相同探针）：alert 说明在约 934ms 导致 error=true 清理；去掉 alert 后在约 8239ms 因底层密码框仍在清理，两者 prompt=false。修复后 10 秒和 32 秒校验流程 prompt=true，明确密码错误不提示；14 项单测及导航/SPA/多步/删除重登/字段浮层/pane 回归通过，webpack 与改动 JS 语法检查通过。后端 pytest 仍有 30 项缺测试配置的收集错误，server golden 缺 transport key 配置，steward golden 通过；未接触生产密钥。
- 用户确认优云实际有 CAPTCHA 且登录后跳转，吻合上述丢失路径；本轮证明的是合成流程中的确定性缺陷，未用真实账号验证优云登录后的目的 origin。该轮仍按跨 origin 清理；后续同注册域观察调整见下节。

动态登录 pane 支持（2026-10-12）：

- 隔离 preload 监听 DOM 增删、class/style/hidden/inert/disabled/readonly/type/autocomplete/form/action 变化，以及 resize、transitionend、animationend，80ms 合并重新扫描。用户名已聚焦时，新出现的可用密码表单可以请求账号候选；不读取密码、不因 tab 切换产生保存提示。提交时仍同步扫描，不依赖异步观察器是否先执行。
- 未改变的字段组合保留 ID，避免观察器使已有填充授权失效；隐藏/移除/更换字段组合后撤销旧提示。填充或 Esc 收起后，普通 DOM 变化不重新弹出；再次聚焦或表单退出后重新出现才重新评估。
- 非 submit 的登录按钮使用可见文字并归一化空白，支持组件常见的“登 录”和嵌套 span。用户名步骤只检查可用密码框，其他隐藏 pane 中的密码框不再阻断用户名记忆。精确 origin、可信事件、单次选择授权和成功判定阈值保持不变；未新增中继命令。
- 真实优云站点 `https://passport.compshare.cn/login`：短信页识别 0 个密码表单，可信点击账号 tab 后识别 1 个；用户名 name=username，密码框可见，form action 同 origin，登录按钮为 type=button、文字“登录”。**旧版手动 inspect 也能识别切换后的表单，因此未证实“初始扫描一次”是该站登录后不提示的根因**；现有 submit/click/focus 本来就会重新扫描。缺失的是独立的 pane 变化观察，而按钮空白问题是另一个可复现的兼容盲点。真实站点只探测结构，未输入账号、未提交，不能宣称其认证后提示已经验证。
- `scripts/probe-password-tabs.js`（默认 SPA 无 submit、`--native` 原生 submit）覆盖：初始隐藏 → 显示 → 填入 → 提交 → 保存窗口；聚焦用户名后密码框出现而无需重新聚焦、Esc 后普通 DOM 变化不重开、隐藏 pane 撤销提示、变更只扫描元数据。`scripts/probe-password-tab-site.js` 使用临时 profile，只读真实站点结构并切换 tab，断言 0 → 1。

旧版对照：用 `7b9579c` 的 preload 在独立临时目录运行同一探针，原生提交仍提示，但“已聚焦用户名后显示密码框”候选断言失败（0 个浮层）；带空白文字的 SPA button 流程 captures=0、prompt=false。新版两项通过。

本轮回归：12 项单测、字段浮层、自动保存、多步、删除后重登、隔离通道本地探针通过，webpack 与改动 JS 的 `node --check` 通过。优云真实站点结构断言通过；GitHub 本轮加载超时、GitLab 未识别到受支持顶层表单，记为 blocked，不宣称公网回归通过。仓库要求的 backend pytest 仍有 30 项配置缺失收集错误，server golden 缺测试 transport key 配置；steward golden 通过，未读取生产密钥。

删除后再次登录回归（2026-10-10）：

- `scripts/probe-password-delete-login.js` 用临时 profile 和虚构凭据复现：字段填充 → 已存密码登录成功（不提示）→ 管理页删除 → 两分钟内再次登录。修复前捕获收到，但短期去重拦截（successes=0、suppressedCaptures=1、prompt=false）；修复后 successes=1、suppressedCaptures=0、prompt=true。
- 根因是原 `LoginAttempt.observe` 在成功判定时就写去重，早于管理器“是否实际提示”的决定；删除路径没有失效这条缓存。不是字段浮层吞 submit 或专用确认窗口缺入口。`--control` 验证“只填充、未提交就删除”的旧代码正常提示，不能把所有未提示现象都归因于此缺陷。
- 新探针还覆盖“刚保存就删除再登录”可再提示、“不保存”仍抑制重复；单测覆盖跳过提示不去重、按账号清除不影响别的账号、按站点恢复。共 12 项单测通过；字段浮层、自动保存、管理 UI、隔离通道探针回归及 webpack/node --check 通过。未改成功信号/2.5 秒阈值。
- 现场只读核查 Mac 的 FlopsDesktop profile：当时库中 0 条凭据，无 preferences 字段（v1 定义为空），因此该 profile 无持久“永不询问”残留；未解密或输出真实账号、密码及密钥。若其他 profile/设备存在偏好，钥匙 → 不再询问的网站 → 重新询问。

字段提示与保存专用界面验证（2026-10-10）：

- `scripts/probe-password-fields.js`：独立临时 profile，真实 OS safeStorage、隔离 preload/IPC、CDP 可信鼠标/键盘输入。覆盖无凭据/跨 origin 不提示、多账号选择、input 事件、Esc/失焦/点外部、脚本 click 无效、删除字段/浮层及替换 body、管理入口、打码/显示/失焦隐藏、永不询问加密重启/抑制自动提示/恢复。截图人工检查通过。使用 CDP 焦点模拟避免探针抢占用户窗口。
- `scripts/test-password-vault.js` 与 `scripts/test-login-attempt.js` 共 10 项通过，包括新增偏好加密/重启/损坏拒绝测试；原自动保存及管理 UI 探针回归通过。
- webpack development、所有改动 JS 的 `node --check` 通过。本轮没有新增 browser 中继命令，没有修改帧管线；修改主进程/session preload，需重启 Electron。

自动检测验证（2026-10-10）：

- `node --test scripts/test-login-attempt.js scripts/test-password-vault.js`：9 项通过（判定稳定性、失败/跨站/验证码、用户名步骤、TTL/重复提交及加密库回归）。
- `npx electron scripts/probe-password-auto.js`：临时 profile + 实际隔离 preload/IPC/chrome view/OS safeStorage，导航成功、SPA 更新、未变密码不提示、取消后抑制、错误提示拒绝、回登录页拒绝、多步导航账号传递均通过。
- `npx electron scripts/probe-password-ui.js`：手动保存/确认/填充/删除、隔离通道、跨站拒填、锁屏回归通过。
- `--real-site` 尝试公开练习站点 the-internet.herokuapp.com（只用公开测试凭据）：Electron TLS 握手失败/20 秒加载超时，**未验证真实公网提交闭环**，不将本地 HTTPS fixture 视为全站兼容证明。另跑原有 `probe-password-manager.js --real-sites`，GitHub 真实登录页的识别与虚构凭据填入通过，未提交该站表单。
- webpack development 与所有改动 JS 的 `node --check` 通过。后端全量测试受既有测试配置影响（收集阶段 30 项错误）；server golden 缺测试 transport key 配置，steward golden 通过；本轮未改后端或读取真实密钥。

## 7. 跨机与未来可选私人登录模式

当前：密码只在页面所在设备解密，只填本机页面。远端标签仍禁用查看端工具栏的本机密码按钮，不通过浏览器中继增加密码/根密钥传输 API。页内浮层属于执行端页面，会进入现有远端帧；已有 Agent/远端输入权限也可能选择候选，届时在页面所在设备解密填入，不能声称只允许本地物理用户触发。**不改变现有 Agent/远端页面访问权限。**

私人登录模式为未来可选项，未实施、不阻塞本轮交付。将来若用户需要“授权 AI 代办但不让 AI 读取登录凭据”，再考虑它。保留的 guard 原型不构成生产保护。

未来设计：进入时阻止新的外部操作，停帧流/监听、清缓存、排空进行中的操作，再允许填入；返回时校验 generation 丢弃旧结果。必须覆盖 execCommand、持续帧回调、读取/eval/CDP、输入、DevTools、共享窗口与其他捕获路径；不能只判断 ctx.origin=agent，因为远端可能归为 user。通用 shell/桌面捕获另需权限隔离。

未来保护跨导航保持；退出前清理或重建实体并撤销旧任务，保留的登录 Cookie 仍代表账号权限。OS 级录屏与同用户恶意进程不能靠页面 guard 完全防住。

## 8. MVP、计划与验收

范围：本机库、工具栏选择账号填充、保存/更新确认、管理显示/隐藏/删除。私人登录保护移出 MVP。

不做：iframe、跨设备同步、远端填充、密码生成、泄露检测、Passkey、OTP、Chrome 导入。

调整后规划估算：可行性已完成；功能闭环约 3–5 个工作日；跨平台及交付加固约 3–5 个工作日，约 1–2 周内测、2–3 周小范围。省去最重的外部访问入口审计与帧管线隔离，不代表省去 IPC、密码库和导航测试。现有聊天 K_user 迁移另估，不计入本机库功能闭环。

验收：伪造 IPC/子 frame/其他 WebContents；同形字、子域与跨 origin form action；隐藏/替换字段；填充中导航/重定向/SPA；错误密码不覆盖；锁屏/重启/删除；Linux basic_text；网页不能通过密码管理 IPC 读取库/其他 origin；用户知悉 Agent/远端页面访问未阻断；密码管理模块不主动将明文凭据写入磁盘、日志、对话或错误上报（不承诺阻断 Agent 自行读取页面后产生的记录）。

## 9. 实施与证据

### 第二阶段：本机功能闭环

实现：`FlopsDesktop/main/passwords/PasswordVault.js`、`passwordManager.js`，以及 `bridge/cobrowser-passwords.*` 可信管理 UI。browserView 通过 Electron 40 session.registerPreloadScript 注册隔离 preload，与已有 reference preload 共存；工具栏经专用本机 IPC 打开独立 chrome WebContentsView。未增加中继命令。

本机入口：工具栏钥匙图标 → 手动当前输入捕获（或登录成功自动提示） → 确认保存或更新；相同 origin 账号可点填充；管理支持显示 15 秒/隐藏/删除二次确认。锁屏或挂起关闭管理视图并清除解密缓存；重新打开按 OS safeStorage 解锁，不新增主密码。库文件：Electron userData/cobrowser-password-vault.json。

本轮证据（macOS / Electron 40）：

- `node --test scripts/test-password-vault.js`：4 组通过；加密落盘/实例重开、更新/删除、精确 origin、密文/AAD/包裹篡改拒绝、不可用 keyring/basic_text 拒绝、原子写失败保留旧文件。
- `npx electron scripts/probe-password-ui.js`：真实 safeStorage、session preload 与原有 reference preload 共存、可信 UI 捕获/确认/填充/显示/删除、网页无管理接口、未注册 sender IPC 拒绝、提交不自动覆盖、跨 origin 拒填、模拟 lock-screen 信号关闭 UI，通过。使用独立临时 profile 和虚构凭据，无真实登录。
- 原隔离/导航探针 10 组通过；其中私人 guard 测试仅保留原型研究价值，并非产品已实施。
- `npx webpack --config config/webpack.config.js --mode development` 成功；改动 JS 的 node --check 通过。UI 截图检查通过。
- 未进行 Windows/Linux 和真实 OS 锁屏/跨进程恢复测试；实例重开通过不能替代它们。

待办：现有聊天 K_user 安全迁移；真正跨进程重启/锁屏交互实测；Windows DPAPI/Linux keyring 实测；多表单选择与 React/Vue 兼容；SPA 无 submit 自动成功识别；跨设备同步；独立口令。私人登录不再是必做门槛。

### 第一阶段历史记录（下文仅描述当时状态）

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

尚未验证/实现：生产 execCommand 与帧管线接入、持续推流缓存清除、通用 shell/桌面捕获隔离、真实点击 chrome UI 授权、子 frame 伪造、React/Vue、Windows/Linux、保存/更新/加密落盘、safeStorage/K_user 迁移、锁屏。**第一阶段当时没有修改 browserView，也没有开启密码管理；第二阶段接入见上文，仍没有私人登录保护。** 若未来启用私人登录，必须在所有读取与输入入口接入，不得把原型的 guard 单测当成端到端保护完成。

构建检查：`npx webpack --config config/webpack.config.js --mode development` 成功，现有 ChatTab 的 conversationReferences 导出不匹配产生 2 条警告（本阶段未改这些文件）。三个新增 JS 的 `node --check` 通过。主仓数据库隔离门禁在 Homebrew Python 下 25 项通过（系统 Python 缺 pytest/redis）。完整 backend/tests 尝试后出现 43 个 collection errors；server golden 缺 FLOPS_TRANSPORT_PRIVATE_KEY_PATH 测试配置，steward golden 的 user_apis 导入失败。未读取生产密钥补齐环境，不能宣称后端回归通过；本次无后端实现改动。

第一阶段原型文件独立于生产 browserView，当时默认不加载；第二阶段已接入，仍不新增 browser 中继命令，因此本阶段不改变 runtime_service 白名单。后续若新增中继命令，必须同步白名单，但密码明文与根密钥不允许进入中继。

## 10. 未来升级

若将来改为官方不可读，用独立口令包裹 K_vault，取消该库的 K_user 包裹；未泄漏 K_vault 时只重包，不重加密条目。若官方已恢复旧 K_user 并取得旧 K_vault，或旧包裹与密文仍在备份里，该步骤不能收回旧权限；要获得新的保密边界必须轮换 K_vault 并重加密，旧副本依旧不具追溯保密。

## API 参考

- [Electron webContents](https://www.electronjs.org/docs/latest/api/web-contents)：executeJavaScriptInIsolatedWorld；world 0 为网页、999 为 contextIsolation preload；自定义 world 不自动拥有 preload 的 IPC。
- [Sandbox](https://www.electronjs.org/docs/latest/tutorial/sandbox)：sandbox preload 仅有受限 require，不能像普通 Node 模块随意 require 本地文件；生产需打包或使用单文件 preload。
- [safeStorage](https://www.electronjs.org/docs/latest/api/safe-storage)：本机 OS 保护及 Linux backend 差异。
