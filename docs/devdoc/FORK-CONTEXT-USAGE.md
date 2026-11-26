# 分叉首条消息前的上下文用量

桌面入口是 `ChatTab.handleContinueConversation` → `coreApi.continueConversation`
→ `POST /api/conversations/{id}/continue` → 打开子对话并 GET。
桌面进度环消费 `context_usage`；`context_projection_snapshot` 不是它的数字源。

父 `context_usage_snapshot` 的 scope、消息边界和实测输入锚点属于父请求；复制后会被
`context_usage_for_api` 拒绝。父投影快照也可能包含后来追加的尾部、已淘汰摘要及旧模型开销。
fork 因此丢弃两类快照及公开衍生字段，不把父 provider usage 当作子会话的历史观测。

fork 完成历史截断、重新分配消息 ID、重加密及摘要 checkpoint 验证后，端点调用
`initialize_fork_usage`。它在 K_child 的临时作用域内加载子历史，复用 Runner 的
system/tools 构建入口和正式投影/wire 转换，写入子身份下的 `wire_estimate`。
不创建 Run、不调用模型、不追加消息、不复用父输入锚点。返回消息另行在密钥作用域外加载，
只公开 allowlist 数字；首次请求的正常快照会取代这份预览。

GET/meta GET 仍校验 scope、消息数量、尾 ID、摘要 ID、历史 revision；分叉预览另外校验
模型和窗口/投影/估算配置。配置变化后显示未知，直到新请求形成新快照。数字是 `as_of`
时刻现有历史的估算，不含尚未输入的第一条消息，也不承诺未来动态工具、人设、记忆不变。

缺少绑定人设、加密人设的 K_agent 不可用、未能可靠还原媒体输入或估算失败时保留未知。
continue 目前只携带父/子会话密钥，因此不会把加密人设占位符算成完整 system。
摘要选择仍由 fork 的已验证 checkpoint 决定，预算展示不能扩大摘要覆盖范围。

验证入口：`test_fork_usage.py`、`test_fork_checkpoints.py` 中真实 continue/GET 测试、
`test_context_usage.py` 的真实 Runner 更新测试；桌面 `scripts/test-context-usage.mjs`
及 `scripts/test-context-usage-dom.cjs` 覆盖进度环、模型切换和流式更新。
