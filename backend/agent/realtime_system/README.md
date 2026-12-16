# realtime_system —— 既有会话的实时模型通话接入

产品层（Layer 3）将框架 `flops_agent.realtime.RealtimeSessionBridge` 接入既有 Flops
对话生命周期，提供后端 WebSocket 中继、历史/摘要导入、实时幂等写回、加密与 BYOK
校验、工具隔离执行以及普通对话与通话互斥。

## 依赖关系

- 框架（Layer 0）：`flops_agent.realtime`、`flops_agent.providers`、`flops_agent.crypto`
- 基础设施（Layer 1）：`infra.redis_clients`
- 子系统（Layer 2）：`subsystems.auth_system`、`subsystems.user_system`
- 同层（Layer 3）：`agent.conversation_system`、`agent.crypto_system`、`agent.identity_system`、`agent.llm_system`、`agent.tools`
- 装配（Layer 4）：`server.py` 注册 `router`、注入运行期依赖并在 `chat_v2` / `send_queue` / `cancel` 做互斥检查

## 端点与客户端契约（`realtime-relay-v1`）

1. `GET /api/conversations/{conversation_id}/realtime/status`
   - Bearer / SSO Cookie 鉴权 + 会话归属校验。
   - 返回当前活跃通话状态、普通文本 run 状态、用户 BYOK 供应商就绪状态（仅 `configured` + 末 4 位掩码，不返回明文 key）以及 `stores_raw_audio: false` / `media_topology: "backend_ws_relay"`。
2. `POST /api/conversations/{conversation_id}/realtime/calls/{call_id}/end`
   - 外部/跨标签页优雅挂断活跃通话，落库全部剩余写回并返回 `RealtimeCallSummary`。
3. `WS /api/ws/realtime/{conversation_id}`
   - 握手鉴权：支持 `Authorization: Bearer`、`?access_token=` 或 HttpOnly SSO Cookie `estore_access_token`（Cookie 鉴权时强制校验同源 `Origin` 防 CSWSH，跨源关闭 `1008`；未鉴权关闭 `4401`）。
   - 首帧（15s 超时）必须为 `{"type": "call.start", "provider": "openai"|"qwen_omni", ...}`；加密对话在首帧携带 `k_conv_wire`（RSA-OAEP 包装，不走 URL query）并经服务端验密（缺钥 `4400`，错钥 `4403`，未知加密态 `1011`）。
   - 客户端上行帧：二进制 PCM 音频块（上限 256 KiB）或 JSON `audio.append` / `audio.commit` / `audio.clear` / `text.send` / `image.append` / `response.interrupt` / `response.create` / `call.end` / `ping`（控制帧上限 64 KiB）。
   - 服务端下行帧：`call.ready`、`history.seeded`、`speech.started/stopped`、`transcript.user.*`、`transcript.assistant.*`、`text.assistant.*`、`audio.delta`（JSON base64 或 `binary_audio_out=true` 时二进制帧）、`audio.done`、`response.started/done/interrupted`、`tool.requested`、`tool.recorded`、`tool.delivery_uncertain`、`session.write_back`、`error`、`session.ended`、`call.ended`、`pong`。加密对话可选 `encrypt_events: true` 以 `K_conv` AES-GCM 封装事件帧。

## 关键不变量

- **不落盘原始音频**：仅内存实时中继，写回会话的只有转写文本、结构化工具调用/结果与保真元数据。
- **按稳定身份原子定位与严格 FIFO 串行写回**：`data.py` 封装 SQLite `BEGIN IMMEDIATE` 查找+替换（按 `_msg_id` / `metadata.realtime.external_id` / `current_successor` 严格验真，绝不使用跨事务 `before_count + offset`，绝不触碰 `task-event-*` 或并发消息）；`persistence.py` 以 `threading.Lock` + 不可取消 FIFO 链串行写回，并在挂断前 `drain()` 全部在途与终态写回后才释放互斥锁。
- **权威压缩摘要与 `isMeta` 索引对齐**：通过 `context_policy_data.load` 读取有效压缩摘要，绝不透传 `flops:protected-agent-summary:v1:` 密文信封或已清除的陈旧摘要，并按过滤掉的 `isMeta` 行数重算 `covers_exclusive_end`。
- **跨进程互斥、租约熔断与崩溃自愈**：内存态 + Redis TTL 租约（`realtime:call:lock:{uid}:{cid}`，30s TTL / 10s 心跳 + 0.25s 跨进程 stop 轮询）与 `AdmissionGate` 联合互斥；租约心跳在抢占槽位后立即启动（覆盖 `bridge.start()` 阶段），续租返回 `False` 或连续 Redis 异常立即触发熔断并封禁写回防脑裂；跨进程 `/end` 与 `/cancel` 短轮询等待租约释放，超时返回 `202`（`still_stopping=true`）而非谎报完成；写门禁在 Redis 故障时 `503 fail-closed`；正确 `await` `KernelChatV2Run.is_active()` 并带 `owner_id` 查跨进程活跃文本 run（不误判半死 run）；拒绝 `purpose="x_research"`、待发 `send_queue` 及运行中压缩；保护 `chat_v2` / `send_queue` / `drain` / `continue` / `compact` / `upgrade_*` / `agent` / `DELETE`；进程异常崩溃后租约自动过期并自愈陈旧根 meta。
- **强制加密边界与工具安全**：加密对话服务端强制封密全部下行 WS 帧（`encrypt_events=True`）；加密绑定 Agent 强制 `K_agent` 密码学验真，明文对话绑定加密 Agent 显式 fail-closed；禁用 `open_tool_packages`/`close_tool_packages` 等动态开包/交互挂起工具，强制执行 `MAX_CONCURRENT_REALTIME_TOOLS=16` 并发上限，落库前与执行前双重剥离 `__` 内部参数；`requires_double_check` 绝不静默自批准；说话打断与挂断绝不取消真实后台工具任务；加密会话下的写回与工具日志仅记录脱敏异常类型。
- **分类型帧大小上限与安全日志**：控制帧上限 `64 KiB`，JSON `audio.append` / `image.append` 分别独立套用 `256 KiB` / `512 KiB`（base64 对应上限），Cookie 鉴权校验同源及配置的受信任跨子域 `Origin`（通配域强制 `https://`，本地回环除外），`/api/ws/realtime/` 不进 uvicorn 访问日志且未捕获异常不向客户端泄露内部堆栈/正文。
