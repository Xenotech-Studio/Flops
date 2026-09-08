# Hot Reload Resilience：服务端热更新不打断对话

`uvicorn --reload` 触发进程重启时，正在进行的 chat_v2 对话不被打断：agent 循环在新进程续跑、SSE 流自动重连、
UI 显示「服务器热更新中」短 banner 后无缝恢复。

服务端续跑的编排在内核：`Runtime.shutdown()`（SIGTERM 时打断不终结）与 `Runtime.recover()`（启动时枚举被打断的
run、断路器、后台调度），宿主钩子的写法见 [flops_agent/docs/RECOVERY.md](../backend/flops_agent/docs/RECOVERY.md)；
run 在 Flops 里怎么起、怎么订阅见 [CHAT-REQUEST-WALKTHROUGH.md](./CHAT-REQUEST-WALKTHROUGH.md) 第二到第四站。本文只讲
别处没有的三件事：**SSE 协议上的两帧**、**FlopsWeb 的重连**、**执行端长工具不被切**。

适用范围：FlopsWeb。FlopsMobile / FlopsDesktop / 微信终端未适配 reload 重连。

---

## SSE 协议扩展

在 [STREAMING-FORMAT.md](./STREAMING-FORMAT.md) 的事件之上多两帧：

### `v2_reload_pending`

```json
{ "type": "v2_reload_pending", "message": "服务器热更新中，稍后将继续" }
```

- 由 SIGTERM 早期信号触发：startup 时用 `signal.signal()` 包装 uvicorn 装好的 SIGTERM handler，先 set 一个
  `asyncio.Event`，再调原 handler 让 uvicorn 正常 graceful shutdown；订阅流在 `q.get()` 与该 event 之间 race，
  event 先到就 yield 这一帧并返回。要这么早发，是因为 uvicorn 的顺序是「cancel ASGI task → lifespan shutdown」：
  等 lifespan 钩子跑时 SSE generator 已被 cancel，推什么都没人消费。
- **不带 `done=true`**：避免前端当作流结束退出重连循环。
- 前端：显示 banner，退出当前 reader 走重连。

### `v2_step_rollback`

```json
{ "type": "v2_step_rollback", "run_id": "...", "reason": "reload_resume" }
```

- 续起 run 的首帧（`FlopsRunner._prelude_frames`，`internal_resume` 时用它替代 `v2_run`）。
- 前端：清掉本 step 已显示的 partial blocks（自上一个 `step_complete` 以来累积的）—— 被打断的那一步会从零重跑，
  不清就会视觉重复。不识别此帧的旧前端退化为「内容重复一段」。
- LLM 流中途被打断时，那一步的 token 已消耗、messages 里还没落，续起后重跑一次 LLM 即重计费一次；这是接受的边界。

### `v2_resume_failed`

同一 run 续起超过 `_MAX_RESUME_COUNT`（`chatv2_state_impl.py`，10 次）视为毒丸：buffer 追加
`{"type": "v2_resume_failed", "done": true, "error": "..."}` 并 `mark_finished("resume_failed")`。前端按 `done=true`
标准收尾。run 取得真实进展时计数清零，长会话不会被误杀。

---

## FlopsWeb 重连（[Chat.jsx](../FlopsWeb/src/pages/Chat.jsx)）

- 三处 `consumeReader`（发送 / 重答 / 恢复）共享同一模式：`reader.read()` 的 `AbortError` 重抛（切对话 / 取消要正确
  处理），其它错误静默返回让外层 while 走重连；识别 `v2_reload_pending`（`setReloadPending(true)` + 返回）与
  `v2_step_rollback`（`localAssistantBlocks.slice(0, stepStartBlocksIdx)`）；`step_complete` 时记下
  `stepStartBlocksIdx` 作为下次回滚边界。
- 重连期间 fetch 直接 reject（server 还没起来）当作「再试一次」：`CHAT_V2_RECONNECT_MAX = 20`、
  `CHAT_V2_RECONNECT_DELAY_MS = 500`，约 10 秒兜底窗口（reload 实测 5~8 秒）。任一 fetch 200 后
  `setReloadPending(false)`，banner 消失。
- banner：`.chat-reload-pending-banner`（[Chat.css](../FlopsWeb/src/pages/Chat.css)），三跳动小点 + 「服务器热更新中，
  稍后将继续…」。

**用户主动取消 vs reload 打断**：取消会写 cancel 标记、messages 里留「[用户手动打断回复]」；reload 什么都不写，
run 只打 `interrupted` 标等 recovery，续跑后就像没发生过。

加密对话的 K_conv 只在请求 contextvar 里，SIGTERM 后由 `_inflight_run_keys` 在关停钩子 flush 进内核 keystash
（[flops_agent/crypto/keystash.py](../backend/flops_agent/crypto/keystash.py)），新进程 recovery 取回；设计与威胁模型见
[ENCRYPTION.md §7.1](./ENCRYPTION.md)。

---

## 执行端长工具不被切（Server ACK + Executor outbox + 步内续派）

reload 命中「已派发 tool_calls、结果未收齐」时，不能让新进程重新调 LLM 再发一遍工具（重复执行）。三段协议：

### A. Server ACK + 去重（server.py `ws_executor` handler）

```
Executor → Server   result {task_id, result} / failed {task_id, error}
Server → Executor   tool_result_ack {task_id}
```

每次收到 result：查 `executor_result_dedup:{task_id}`（TTL 1h），重复的只回 ACK；首次则记 dedup、推给等待中的
worker 队列，worker 不在（已退 / 未注册）就 park 到 `executor_result_park:{task_id}`（TTL 1h）。不论重复与否都回
ACK，让执行端删 outbox 条目。

### B. Executor outbox（[result_outbox.py](../FlopsDesktop/python_core/executor/result_outbox.py)）

SQLite `~/.flops-desktop/executor_outbox.db`，单表 `outbox(task_id PK, payload_json, status, attempts, ...)`。
接入点在 [remote.py](../FlopsDesktop/python_core/executor/remote.py)：工具跑完先 `outbox.put` 再 `ws.send`，发不出去
留着；收到 `tool_result_ack` 即 `outbox.ack`；每次重连 `auth_ok` 后先按 `created_at` 回放全部 pending，再接新
`run_tool`；`prune_old(24h)` 清死信。结果因此永远不丢。

### C. 服务端步内续派（[flops_runner.py](../backend/agent/conversation_system/flops_runner.py) `_plan_step_bridges`）

派发 tool_calls 前先把带 `assistant.tool_calls` 的 messages 落库，并写 `pending_tool_calls:{run_id}` Redis hash
（`tool_call_id → {tool_name, device_id, dispatched_at, task_id}`，`task_id` 在 `execute_tool` 生成后 merge 进去；
step 末收齐后 DEL）。续起 run 的 step 0：尾条是 `assistant.tool_calls` 且 hash 存在 → `StepPlan.dispatch(旧 tool_calls)`
跳过 LLM，同时把 `tool_call_id` 集合与 `task_id` 集合各设进一个 ContextVar（`_executor_resume_tool_call_ids` /
`_executor_resume_task_ids`）。

下游据此识别「续派不是新发」：`execute_tool` 命中旧 `tool_call_id` 时从 hash 反查旧 `task_id + device_id`，跳过在线 /
能力检查直接进 `_send_run_tool_and_wait_stream`（reload 后执行端还在重连，在线表是空的）；后者命中旧 `task_id`
时先 drain park，没有就登记队列等 outbox 回放，**不再发 `run_tool`**。

两个 ID 别混：`tool_call_id` 是 LLM 生成、写进 messages 后跨 reload 稳定；`task_id` 是每次派发新生成、只在执行端与
outbox 里出现。把两者关联起来的只有那个 hash。

### 协同时序

```
T0  SIGTERM
T1  执行端 ws 断 → 工具跑完 → outbox.put → 发送失败留在 outbox
T2  新进程 Runtime.recover → internal_resume 续起 run
T3  step 0 续派：复用旧 tool_call_id / task_id，等队列
T4  执行端重连 → auth_ok → 回放 outbox → server 去重 + 推队列 + ACK → 执行端删条目
T5  worker 拿到 result → 后续 step 正常
```

### 兜底

| 场景 | 行为 |
|---|---|
| 执行端长期不重连 | 等到工具超时（默认 24h）→ tool error → LLM 决定重试 |
| dedup TTL（1h）已过再回放 | 当新 result 处理；同一 task_id 不会有两个 worker 同时等 |
| park TTL（1h）已过 | 进队列等 outbox 回放；执行端 outbox 条目 24h 内会重发 |
| hash 里只有 tool_call_id 没 task_id（落库后、`execute_tool` 前那一瞬 reload） | 回落正常派发（重新生成 task_id）；若旧 `run_tool` 其实已发出，执行端无客户端去重，可能重复执行 —— 已知边界 |

---

## 观测点

reload 时按顺序 grep server log：

```
chatv2 SIGTERM wrapper installed ...          ← startup 装好了早期信号
WARNING: WatchFiles detected changes ... Reloading...
chatv2 shutdown: N run(s) interrupted_by_reload, woke 0 residual subscriber(s)
                                                ← woke=0 说明订阅者已被早期信号唤醒
chatv2 recovery: found N run(s) to resume from previous reload
chatv2 recovery: scheduling resume run_id=... resume_count=N
```

前端 console：`server reload pending, will reconnect` → `reader interrupted, will reconnect` →
`reconnect fetch failed (attempt N)`（server 起来前每 500ms 一次）→ 任一 fetch 200 后 banner 消失、新 chunk 流出。
