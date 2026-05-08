# Hot Reload Resilience：服务端热更新不打断对话

本文描述 Flops 在 `uvicorn --reload` 触发服务端进程重启时，如何**不打断**前端正在进行的 chat_v2 对话——agent 循环在新进程里自动续跑、SSE 流自动重连、UI 显示「服务器热更新中」短 banner 后无缝恢复。

适用范围：**FlopsWeb**。FlopsMobile / FlopsDesktop / 微信终端尚未适配（搁置）。本地工具执行被 reload 中断的彻底解决（resource_node outbox）也未做（详见末尾"已知边界"）。

> SSE 事件的通用形状参考 [STREAMING-FORMAT.md](./STREAMING-FORMAT.md)；chat_v2 的基础架构参考 [chat-v2-streaming.md](./chat-v2-streaming.md)。本文聚焦在 **进程重启场景** 下叠加的机制。

---

## 设计目标

| 目标 | 说明 |
|------|------|
| Agent 循环不丢 | reload 后新进程从 Redis messages 当前状态接着跑 step 循环，用户内容连续 |
| SSE 自动重连 | 前端 `fetch + ReadableStream` 在 server 重启窗口内自动多次 reconnect |
| 即时反馈 | reload 一开始（SIGTERM 收到的瞬间）前端就显示 banner，不依赖 TCP/TLS close 传播 |
| 内容不重复 | LLM 重跑当前 step 时前端清掉旧 partial assistant 内容，避免视觉重复 |
| 状态可观测 | server log + 前端 console 都有可 grep 的关键事件帮助 troubleshoot |
| 对用户透明 | reload **不**写「[用户手动打断回复]」标记；不动 messages；与「用户主动 cancel」严格区分 |

---

## 整体时序

```
T0  uvicorn watcher 检测到代码改动
        ↓
T0  SIGTERM 进入旧 worker 进程
        ↓
T0  signal.signal() 包装的 handler 跑（事件循环外的 sync handler）：
        - _chatv2_shutdown_event.set()
        - 调原 asyncio handler（写 wakeup-fd 让 uvicorn 进入 graceful shutdown）
        ↓
T0+ 事件循环 tick：subscribe_stream 在 q.get() vs shutdown_event 的 race 中
    看到 shutdown_event 已 set → yield "v2_reload_pending" → return
        ↓
T0+ ASGI 把 v2_reload_pending chunk 写 socket → nginx 转给 client
        ↓
T0+ 前端 reader.read() 拿到 chunk → consumeReader 识别 type → setReloadPending(true)
    + return → 外层 while 走 reconnect 分支
        ↓
T0..T3  uvicorn graceful shutdown：等连接关 → 超时 → cancel ASGI tasks
        ↓
T3  lifespan shutdown hook 跑：mark_interrupted Redis（active_runs 保留）
        ↓
T3+ 旧进程退出
        ↓
T3..T8  新进程启动 → 加载 native_skills / clawhub scheduler / etc
        ↓
T8  startup hook _startup_chatv2_recovery_sweep：
        - 扫 chatv2:active_runs
        - 对每个 run：mark_resuming（status: running, resume_count++）+
          asyncio.create_task(_chatv2_self_call_resume(meta))
        ↓
T8+ self-call 直接 await chat_stream(internal_resume_run_id=rid, ...)
    （绕开 FastAPI Depends 注入）→ endpoint 进 internal_resume 分支：
        - 复用旧 run_id（chat_run_id = internal_resume_run_id）
        - 从 Redis 读 messages，跳过 user-message 追加
        - 创建新 _ChatV2Run B → put 进 _chat_v2_runs
        - append "v2_step_rollback" 事件到 buffer
        - spawn _v2_worker → 跑 generate_response 续 step 循环
        ↓
T8+ 前端 reconnect fetch 200 OK：
        - setReloadPending(false)（banner 消失）
        - subscribe_only + replay_from=N 拿到新 buffer 内容（含 v2_step_rollback）
        - 收到 v2_step_rollback → 回滚本 step partial blocks
        - 收到新 LLM chunks → 续推
```

---

## 核心组件

### Server 端（[server.py](../server.py) + [backend/conversation_system/chatv2_state.py](../backend/conversation_system/chatv2_state.py)）

#### 1. `ChatV2RunStore` — Redis 持久化

| 键 | 类型 | 用途 |
|------|------|------|
| `chatv2:run:{run_id}:meta` | Hash | run_id, user_id, conversation_id, status, created_at, finished_at, resume_count |
| `chatv2:run:{run_id}:buffer` | List | 合并后的 SSE chunk 字符串，每条 `data: {...}\n\n` |
| `chatv2:active_runs` | Set | 所有未 done 的 run_id（recovery sweep 扫这个） |

`status` 取值：`running` / `done` / `interrupted_by_reload` / `resume_failed`

关键方法：
- **`create_run`**：幂等。已存在 meta 时**保留** `created_at` / `resume_count`，仅切回 `status="running"`，并 `PERSIST` 抵消上一轮 `mark_finished` 设的 30min TTL
- **`mark_resuming`**：`status: interrupted_by_reload → running`，`resume_count += 1`，并调 `_trim_trailing_done()` 清掉 buffer 末尾连续的 `done=true` / `cancelled` 残留事件（避免 reconnect 后 replay 触发前端 streamCompleted 退出 reconnect loop）
- **`mark_interrupted`**：仅打标 `status="interrupted_by_reload"`，**不**移除 active_runs，保留 buffer 等待下次 startup recovery 接管
- **`mark_finished`**：`status="done"`（或 `resume_failed`），从 active_runs SREM，meta + buffer 设 30min TTL

#### 2. `_ChatV2Run` — 进程内 + Redis 双写

`__init__` 时调 `_chatv2_store.create_run`。`append` / `finish` 同步双写 Redis（in-memory subscribers fan-out 仍在内存做以保实时）。

`from_redis(run_id)` 类方法：从 Redis 重建只读实例（buffer 一次性 `LRANGE` 读出）。**`done` 字段强制为 `True`**——避免 race 下 `subscribe_stream` 走到 `q.get()` 死等的悬挂（read-only 实例没人推送 subscribers）。

`interrupted: bool` 字段：shutdown hook 设 True 后，run.finish() 选择走 `mark_interrupted` 而非 `mark_finished("done")`。

#### 3. `_chatv2_shutdown_event` — SIGTERM 早期信号

`asyncio.Event`，在 startup 阶段创建。`subscribe_stream` 在内层 while 中 race `q.get()` 与 `shutdown_event.wait()`：

```python
get_task = asyncio.create_task(q.get())
shutdown_task = asyncio.create_task(shutdown_evt.wait())
done_set, _ = await asyncio.wait([get_task, shutdown_task], FIRST_COMPLETED)
if shutdown_task in done_set:
    yield _CHATV2_RELOAD_PENDING_CHUNK  # type: v2_reload_pending
    return
```

#### 4. SIGTERM signal wrapper — `_startup_chatv2_install_sigterm_early_event`

uvicorn 默认顺序是：
1. `Shutting down`
2. `Waiting for connections to close` + 3s timeout
3. **Cancel ASGI tasks**（含 SSE generator）
4. **Lifespan shutdown hooks**（我们的 `_shutdown_chatv2_mark_interrupted` 在这里）

这意味着 lifespan hook 跑时 SSE generator 已被 cancel，hook 把 chunk push 进 queue **没人 consume**——这是测试中"前端永久 pending"的根因。

修复：在 startup 时用 `signal.signal()` 包装当前已注册的 SIGTERM handler（asyncio 在 unix 用 wakeup-fd writer 装的），在原 handler 之前先 `_chatv2_shutdown_event.set()`，再调原 handler 让 uvicorn 走正常 graceful shutdown。

```python
prev_handler = signal.getsignal(signal.SIGTERM)  # asyncio 装的 wakeup-fd writer

def _wrapped_handler(signum, frame):
    _chatv2_shutdown_event.set()       # ← 早期通知
    if callable(prev_handler):
        prev_handler(signum, frame)    # ← 让 uvicorn 正常退出

signal.signal(signal.SIGTERM, _wrapped_handler)
```

`signal.signal()` 不依赖 asyncio 内部数据结构（`loop._signal_handlers`），跨 asyncio / uvloop 都 work。signal handler 跑在主线程里、与事件循环同 thread，`event.set()` 是非 await 的同步操作，安全。

#### 5. `internal_resume_run_id` 分支 — endpoint 内复用现有路径

不重构 `generate_response`（1500 行 nested 函数，闭包依赖太多），而是在 chat_v2 endpoint 加一个新分支：

| 分支 | 触发条件 | 动作 |
|------|----------|------|
| `subscribe_only` | client 带 `subscribe_only=true` | 不创建新 run，仅订阅现有 run |
| `regenerate` | client 带 `regenerate=true` | 截断 messages，重新跑 |
| `continue_agent` | client 带 `continue_agent=true` | 从 messages 末尾续跑（要求 last_role ∈ {assistant, tool}） |
| **`internal_resume`** | request body `internal_resume_run_id` 非空 | 复用旧 run_id；不追加 user message；不发 v2_run；先发 `v2_step_rollback` |
| 普通新消息 | 无以上 flag | 追加 user message + 跑 |

`internal_resume` 路径与 `continue_agent` 类似但**不**要求 last_role——LLM 还没产出 assistant 时被 SIGTERM，messages 末尾可能仍是 user。

入口校验放宽：`internal_resume` 与所有其他 flag 互斥；不参与"Message required"校验。

#### 6. ASGI self-call — `_chatv2_self_call_resume`

startup recovery sweep 不通过 HTTP 调用 endpoint（lifespan startup 期间还没接受外部连接），而是构造最小 `Request` 并**直接 await** endpoint async 函数：

```python
fake_req = _build_internal_request("POST", f"/api/conversations/{cid}/chat_v2")
await chat_stream(
    conversation_id=cid,
    request={"internal_resume_run_id": rid},
    http_request=fake_req,
    user_id=meta.user_id,        # ← 关键字传入，绕过 FastAPI Depends
    x_flops_device_id=None,
)
```

worker 通过 `asyncio.create_task` spawn，**不需要消费返回的 StreamingResponse**——任务已经在事件循环里跑了。

如果 endpoint 抛 `HTTPException` 或其他异常：写 `v2_resume_failed` 事件 + `mark_finished("resume_failed")` 兜底，避免 active_runs 永远残留。

#### 7. Lifespan shutdown hook — `_shutdown_chatv2_mark_interrupted`

简化版：
- 主要是兜底（v2_reload_pending 已由 SIGTERM wrapper 提前推送）
- 给所有 `_chat_v2_runs` 中未 done 的 run 推 `None` 关 subscribe_stream（如果 wrapper 失败的边界情况）
- `mark_interrupted` 所有 run_id 到 Redis
- 整个 hook 包在 try-finally，保证 `chatv2 shutdown: ...` log 一定打出来便于观测

### Client 端（[FlopsWeb/src/pages/Chat.jsx](../FlopsWeb/src/pages/Chat.jsx)）

#### 1. 三处 `consumeReader` 共享重连模式

每处 `consumeReader` 内：
- `await reader.read()` 用 try-catch 包裹：`AbortError` 重抛（让外层正确处理 cancel/切对话）；其他错误（NetworkError）静默 `return` → 让外层 while 走 reconnect
- 三处都识别新协议事件：
  - **`v2_reload_pending`** → `setReloadPending(true)` + `setStreamingFromResume(true)` + `return`
  - **`v2_step_rollback`** → `localAssistantBlocks.slice(0, stepStartBlocksIdx)` 回滚本 step 已显示 partial blocks
- `step_complete` 处理时记录 `stepStartBlocksIdx = localAssistantBlocks.length`，作为下次 rollback 的边界

#### 2. 三处 fetch 调用的 reconnect 韧性

每个 fetch 加 try-catch：`AbortError` 重抛；reconnect 期间 NetworkError 当作"重试一次"（reconnectAttempt++ + sleep + continue），覆盖"server 还在重启时新 fetch 直接 reject"窗口。

`CHAT_V2_RECONNECT_MAX = 20, CHAT_V2_RECONNECT_DELAY_MS = 500ms` ≈ 10s 兜底窗口（reload 实测 5-8s）。

每处 fetch 200 OK 后立即 `setReloadPending(false)`——server 已恢复在线，banner 消失。

#### 3. UI banner

`reloadPending` state 由 v2_reload_pending 事件 set true、fetch 200 set false。

`chat-messages-inner` 末尾条件渲染：

```jsx
{reloadPending ? (
  <div className="chat-reload-pending-banner" aria-live="polite">
    <span className="chat-reload-pending-banner__dot" /> × 3
    <span className="chat-reload-pending-banner__text">服务器热更新中，稍后将继续…</span>
  </div>
) : null}
```

CSS 在 [Chat.css](../FlopsWeb/src/pages/Chat.css)（pill 圆角 + 三跳动小点 + 浅背景，暗黑主题适配）。

---

## SSE 协议扩展

在 [STREAMING-FORMAT.md](./STREAMING-FORMAT.md) 已有事件之上新增两个：

### `v2_reload_pending`

```json
{ "type": "v2_reload_pending", "message": "服务器热更新中，稍后将继续" }
```

- 由 server SIGTERM signal wrapper 触发，subscribe_stream 主动 yield
- **不带 `done=true`**：避免触发前端 streamCompleted 退出 reconnect loop
- 前端处理：UI 显示 banner + 退出当前 reader 走 reconnect

### `v2_step_rollback`

```json
{ "type": "v2_step_rollback", "run_id": "...", "reason": "reload_resume" }
```

- 由 internal_resume 分支创建 _ChatV2Run 后第一时间 append
- 前端处理：清掉本 step 已显示的 partial blocks（自上一个 `step_complete` 以来累积的）
- 不识别此事件的旧前端：退化为"内容重复一段"，可接受作为协议过渡期表现

---

## Redis 数据结构（汇总）

| Key | Type | TTL | 写入方 | 用途 |
|------|------|-----|--------|------|
| `chatv2:run:{run_id}:meta` | Hash | none → 30min after mark_finished | server | run 元数据 |
| `chatv2:run:{run_id}:buffer` | List | 同上 | server (`_ChatV2Run.append`) | SSE 历史，按序 RPUSH |
| `chatv2:active_runs` | Set | none | server | 未完成 run 的索引；recovery sweep 扫这个 |
| `conversation:{user_id}:{cid}` (含 `active_chat_v2_run_id`) | Hash | 长期 | server | 会话级活跃 run 标记，前端 GET conversation 时识别 |
| `cancel:{user_id}:{cid}` | str | 120s | server (`/cancel` API) | 用户主动 cancel 标记，与 reload 路径**无关** |

---

## 用户主动 cancel vs reload 中断（重要语义区分）

| 路径 | `cancel_key` Redis | `[用户手动打断回复]` 标记 | messages 改动 | active_runs |
|------|----------|----------|----------|-------------|
| 用户点 cancel | set | 写入 messages | 追加 cancel mark 行 | SREM |
| **reload SIGTERM** | **不动** | **不写** | **不动** | **保留**（等 recovery resume） |
| 进程崩溃 | 不动 | 不写 | 不动 | 保留 |

reload 路径**对用户透明**——重启后续跑就像没发生过。用户主动 cancel 才会留下永久痕迹（messages 里的 mark）。

---

## 关键观测点（troubleshoot）

reload 时按这个顺序 grep server log：

```
chatv2 SIGTERM wrapper installed (early SSE notification before task cancel; prev=...)
  ↑ startup 阶段：wrapper 装好了
... (chat 跑) ...
WARNING: WatchFiles detected changes in 'server.py'. Reloading...
INFO:     Shutting down
INFO:     Waiting for connections to close. (CTRL+C to force quit)
ERROR:    Cancel N running task(s), timeout graceful shutdown exceeded
INFO:     Waiting for application shutdown.
chatv2 shutdown: 1 run(s) interrupted_by_reload, woke 0 residual subscriber(s)
  ↑ woke=0 表示 SIGTERM wrapper 已经唤醒了 subscriber，没有残留要 hook 兜底
INFO:     Application shutdown complete.
... (新进程启动) ...
chatv2 SIGTERM wrapper installed ...
chatv2 recovery: found 1 run(s) to resume from previous reload
chatv2 recovery: scheduling resume run_id=... user=... conv=... resume_count=N
INFO:     Application startup complete.
```

如果某条没出现：
- 没 `SIGTERM wrapper installed` → startup 失败或 `signal.getsignal` 异常
- shutdown 时 `woke > 0` → SIGTERM wrapper 没成功 set event（可能 prev handler 不可用）
- 没 `chatv2 recovery: found N run(s)` → active_runs 集合空，可能是 mark_interrupted 没成功执行

前端 troubleshoot 应该有：
- console: `[chat_v2 send/regen/restore] server reload pending, will reconnect: ...`（最早出现）
- console: `[chat_v2 ...] reader interrupted, will reconnect: ...`（紧跟，TCP close 到达后）
- console: `[chat_v2 ...] reconnect fetch failed (attempt N): ...`（server 起来前每秒一次）
- 任意 fetch 200 后 banner 消失，新 chunk 流出来

---

## 已知边界

### resource_node 长工具被切

reload 时如果当前 step 在等 resource_node 跑工具，messages 已经写了 `assistant.tool_calls`，但 tool 结果还没回 server。resume 后 worker 继续 step 循环，发现 messages 末尾是 assistant + tool_calls 没对应 tool result——会怎么处理取决于 generate_response 内部逻辑（可能重新发起 tool 调用，导致工具被执行两次）。

彻底干净需要：
- resource_node 端 outbox（本地 SQLite + delivery_id）
- server WS 协议加 ACK
- server 重启后 resource_node 重连时回放未 ACK 的工具结果

阶段 5 工程，约 3-4 天。

### LLM streaming 中重计费

reload 命中 LLM 调用中间时，那一步的 partial assistant content 进了 buffer 但 messages 还没保存（messages 在 step 末尾才写）。resume 后从 messages 当前状态重新跑 LLM → 重计费一次。`v2_step_rollback` 让前端清旧 partial 防止视觉重复，但 token 已经被消耗了。

可接受的工程边界。如果模型支持 cache，重计费成本可控。

### `resume_count` 上限保护（已实现）

`chatv2_state._MAX_RESUME_COUNT = 10`。同一 run 第 11 次进入 `mark_resuming` 时：

- **不**升级 status（保持 `interrupted_by_reload` → 直接跳到 `resume_failed`）
- 给 buffer append 一条 `{"type": "v2_resume_failed", "done": true, "error": "reload resume exceeded 10 attempts"}`
- 调 `mark_finished("resume_failed")`：从 `active_runs` SREM + meta/buffer 设 30min TTL
- 返回 0 给调用方

Recovery sweep 看到 `mark_resuming` 返回 0：跳过 `_chatv2_self_call_resume`、清掉 conversation 上的 `active_chat_v2_run_id`、log warning。

前端 reader 收到 `v2_resume_failed` 时 `data.done === true` → `streamCompleted=true` 退出 reconnect loop（标准结束路径）。

### 仅 FlopsWeb

FlopsMobile / FlopsDesktop / 微信终端：
- 不识别 `v2_reload_pending` / `v2_step_rollback`
- 没有 reconnect loop（reader 抛 error 直接报错）
- reload 时仍旧表现为流断+不显示提示

照搬 FlopsWeb 的 consumeReader / fetch 模式 + UI banner 即可，每端约 2-3 小时。

---

## 文件索引

服务端：
- [server.py](../server.py) — `_chatv2_shutdown_event`、SIGTERM wrapper、`_chat_v2_subscribe_stream` race、`internal_resume` 分支、recovery sweep、shutdown hook、ASGI self-call
- [backend/conversation_system/chatv2_state.py](../backend/conversation_system/chatv2_state.py) — `ChatV2RunStore` Redis-backed store

客户端：
- [FlopsWeb/src/pages/Chat.jsx](../FlopsWeb/src/pages/Chat.jsx) — `reloadPending` state、三处 consumeReader / fetch reconnect、`v2_reload_pending` / `v2_step_rollback` 处理、banner UI
- [FlopsWeb/src/pages/Chat.css](../FlopsWeb/src/pages/Chat.css) — `.chat-reload-pending-banner` 样式

相关阅读：
- [chat-v2-streaming.md](./chat-v2-streaming.md) — chat_v2 基础架构（worker / buffer / subscribe）
- [STREAMING-FORMAT.md](./STREAMING-FORMAT.md) — SSE 事件协议
