# 分叉首条消息前的上下文用量

桌面入口是 `ChatTab.handleContinueConversation` → `coreApi.continueConversation`
→ `POST /api/conversations/{id}/continue` → 打开子对话并 GET。
桌面进度环消费 `context_usage`；`context_projection_snapshot` 不是它的数字源。

父 `context_usage_snapshot` 的 scope、消息边界和实测输入锚点属于父请求；复制后会被
`context_usage_for_api` 拒绝。父投影快照也可能包含后来追加的尾部、已淘汰摘要及旧模型开销。
fork 因此丢弃两类快照及公开衍生字段，不把父 provider usage 当作子会话的历史观测。

fork 完成历史截断、重新分配消息 ID、重加密及摘要 checkpoint 验证后，端点调用
`initialize_fork_usage`。它在 K_child / K_agent 的临时作用域内加载子历史与绑定人设，复用 Runner 的
system/tools 构建入口和正式投影/wire 转换，写入子身份下的 `wire_estimate`。
不创建 Run、不调用模型、不追加消息、不复用父输入锚点。返回消息另行在密钥作用域外加载，
只公开 allowlist 数字；首次请求的正常快照会取代这份预览。

GET/meta GET 仍校验 scope、消息数量、尾 ID、摘要 ID、历史 revision；分叉预览另外校验
模型和窗口/投影/估算配置。配置变化后拒绝旧快照；Desktop 可通过只读预览重新估算。数字是 `as_of`
时刻现有历史的估算，不含尚未输入的第一条消息，也不承诺未来动态工具、人设、记忆不变。

缺少绑定人设、加密人设的 K_agent 不可用、未能可靠还原媒体输入或估算失败时保留未知。
会话与人设的加密状态独立；Desktop continue 无论会话是否加密都解析并包装 K_agent。
服务端逐字段认证密文，不能把解密失败占位符当作完整 system 或历史。
摘要选择仍由 fork 的已验证 checkpoint 决定，预算展示不能扩大摘要覆盖范围。

验证入口：`test_fork_usage.py`、`test_fork_checkpoints.py` 中真实 continue/GET 测试、
`test_context_usage.py` 的真实 Runner 更新测试；桌面 `scripts/test-context-usage.mjs`
及 `scripts/test-context-usage-dom.cjs` 覆盖进度环、模型切换和流式更新。

## 已创建分叉的只读恢复

Desktop 的完整 GET 与 metadata GET 在闲置分叉缺少可信数字时，通过 Core 调用
`POST /api/conversations/{id}/context-usage`，按需携带传输公钥包装的会话、人设密钥。
端点检查归属，只返回数字；不落快照、不创建人设、不更新摘要、不创建 Run。
复用投影前只 refresh 既有 generation；缺失/不可信的摘要仍保留未知。
计算后重核模型、绑定人设、消息数量/尾 ID、摘要、revision 和运行状态。
客户端还核对返回值与本次 GET 的身份、模型和完整边界，过期响应不覆盖 UI。
这是重新打开旧分叉即可触发的恢复，不要求发送消息或重新分叉。

2026-11-26 反馈的原因已由只读元数据确认：子分叉在 12:29 创建，晚于 12:06
服务端部署；会话明文，但绑定 default 人设加密，未持久化 usage snapshot。
原修复只测试了会话加密组合，没有覆盖独立人设加密与 Desktop 实际密钥传递。
本机运行的是开发实例，Python Core 启动于 11:51；它不会热加载 Python 文件。
服务端更新后仍需在任务结束后完全退出并重开 Desktop；只刷新 renderer 不够。

`test_fork_usage_desktop.py` 使用隔离数据库、临时身份/密钥，通过真实 RuntimeService、
ClientRemote、传输加密和 ASGI continue/GET/preview 路径验证明文/加密会话 + 加密人设。
覆盖旧分叉补算、metadata 刷新、错误密钥、零会话/人设写入和无消息发送。
Desktop `test_fork_context_usage.py` 验证身份/模型/完整边界竞争和运行中跳过。

## 非文本输入的部分展示估算

非文本保护仍保持 `basis=unknown`、`current_tokens=null`、
`reason=final_wire_unavailable`。另一个可选字段 `display_estimate` 只供 UI：
`version=1, kind=partial, source=text_tools_projection, tokens, omitted`。
它从已验证的子投影复制出文本、system、摘要与工具结构，整块剔除非文本后调用
现有估算器；不下载图片，不读取其 URL/base64 作为文本，不更换 tokenizer。
遗漏只输出 image/audio/video/file/other 的数量，不输出内容或地址。
没有可用文本/工具时仍无值。此字段不参与发送预算、压缩规划或安全闸。

API 仅在原有身份、历史、模型及配置校验通过时公开它；旧客户端仍读到未知。
Desktop 数据层保留实测、整体估算、部分估算和未知的区别；按用户要求，显示统一为普通对话既有的
「上下文、模型窗口、占用率」三行，不展示额外估算括注、说明或小字。进度环、点击区域、
压缩条数和按钮保持原样。部分值仍仅用于展示，不能进入发送预算。
模型切换、窗口配置变动或历史失效时不能继续显示旧部分值。正常请求快照取代分叉预览。
既有分叉通过原先的只读补算路由取得新字段，不需要修改其持久化快照。

对应反馈的类型核查仅聚合了活跃历史块类型：1 个 image_url 图片块；未取图片地址、正文或密钥。
测试使用独立的文本＋1 个图片块及加密人设，验证 continue、Core GET、metadata GET、
只读恢复和真实 HTTP 数字响应到前端 formatter/DOM 的传递。另覆盖音频、未知块、
长 base64 不计入文本、无可用部分值、模型/历史失效和安全字段仍为未知。
