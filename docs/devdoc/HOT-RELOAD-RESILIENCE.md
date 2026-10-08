# Hot Reload Resilience：服务端热更新不打断对话

`uvicorn --reload` 触发进程重启时，正在进行的 chat_v2 对话不被打断：agent 循环在新进程续跑、SSE 流自动重连、
UI 显示「服务器热更新中」短 banner 后无缝恢复。

服务端续跑的编排在框架：`Runtime.shutdown()`（SIGTERM 时打断不终结）与 `Runtime.recover()`（启动时枚举被打断的
run、断路器、后台调度），产品层钩子的写法见 [flops_agent/docs/06-recovery.md](../../backend/flops_agent/docs/06-recovery.md)；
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

## FlopsWeb 重连（[Chat.jsx](../../FlopsWeb/src/pages/Chat.jsx)）

- 三处 `consumeReader`（发送 / 重答 / 恢复）共享同一模式：`reader.read()` 的 `AbortError` 重抛（切对话 / 取消要正确
  处理），其它错误静默返回让外层 while 走重连；识别 `v2_reload_pending`（`setReloadPending(true)` + 返回）与
  `v2_step_rollback`（`localAssistantBlocks.slice(0, stepStartBlocksIdx)`）；`step_complete` 时记下
  `stepStartBlocksIdx` 作为下次回滚边界。
- 重连期间 fetch 直接 reject（server 还没起来）当作「再试一次」：`CHAT_V2_RECONNECT_MAX = 20`、
  `CHAT_V2_RECONNECT_DELAY_MS = 500`，约 10 秒兜底窗口（reload 实测 5~8 秒）。任一 fetch 200 后
  `setReloadPending(false)`，banner 消失。
- banner：`.chat-reload-pending-banner`（[Chat.css](../../FlopsWeb/src/pages/Chat.css)），三跳动小点 + 「服务器热更新中，
  稍后将继续…」。

**用户主动取消 vs reload 打断**：取消会写 cancel 标记、messages 里留「[用户手动打断回复]」；reload 什么都不写，
run 只打 `interrupted` 标等 recovery，续跑后就像没发生过。

加密对话的 K_conv 只在请求 contextvar 里，SIGTERM 后由 `_inflight_run_keys` 在关停钩子 flush 进内核 keystash
（[agent/crypto_system/keystash.py](../../backend/agent/crypto_system/keystash.py)），新进程 recovery 取回；设计与威胁模型见
[ENCRYPTION.md §7.1](./ENCRYPTION.md)。

---

## 执行端长工具不被切（Server ACK + Executor outbox + 步内续派）

reload 命中「已派发 tool_calls、结果未收齐」时，不能让新进程重新调 LLM 再发一遍工具（重复执行）。三段协议：

### A. Server ACK + 去重（框架 `ExecutorLink`，server.py `ws_executor` 只做 WS 接线）

```
Executor → Server   result {task_id, result} / failed {task_id, error}
Server → Executor   tool_result_ack {task_id}
```

消息词汇在 [flops_agent/executor/protocol.py](../../backend/flops_agent/src/flops_agent/executor/protocol.py)；收包逻辑在
[flops_agent/executor/link.py](../../backend/flops_agent/src/flops_agent/executor/link.py) `ExecutorLink.receive`：终态按 `task_id`
去重，首次则推给等待中的派发协程，没人等（worker 已退 / 续起的 run 还没重新登记）就暂存；不论重复与否都返回
ACK，`ws_executor` 原样发回让执行端删 outbox 条目。去重表与暂存区要跨进程存活，是 `DispatchLedger` 协议，
Flops 的 Redis 实现在 [executor_link.py](../../backend/agent/tools/executor_link.py)
（`executor_result_dedup:{task_id}` / `executor_result_park:{task_id}`，各 TTL 1h）。

### B. Executor outbox（[result_outbox.py](../../FlopsDesktop/python_core/executor/result_outbox.py)）

SQLite `~/.flops-desktop/executor_outbox.db`，单表 `outbox(task_id PK, payload_json, status, attempts, ...)`。
接入点在 [remote.py](../../FlopsDesktop/python_core/executor/remote.py)：工具跑完先 `outbox.put` 再 `ws.send`，发不出去
留着；收到 `tool_result_ack` 即 `outbox.ack`；每次重连 `auth_ok` 后先按 `created_at` 回放全部 pending，再接新
`run_tool`；`prune_old(24h)` 清死信。结果因此永远不丢。

### C. 服务端步内续派（框架 `Runner` 派发登记 + `ExecutorLink.dispatch(resume=True)`）

框架派发前先 `before_dispatch`（落库带 `assistant.tool_calls` 的那一轮；Flops 覆写为自己的胖保存）再
`record_dispatches`：经 `RunStore.record_dispatch` 登记 `tool_call_id → {tool_name, dispatched_at}`；执行端路由拿到
`task_id` / `device_id` 后经 `ToolContext.record_dispatch` 合并进同一条记录；step 末 `settle_dispatches` 清掉。
Flops 的 `ChatV2RunStore` 把登记落在 `pending_tool_calls:{run_id}` Redis hash（TTL 30min）。

续起 run 的 step 0：框架 `Runner.resume_dispatch_plan` 看尾条是 `assistant.tool_calls` 且登记还在 →
`StepPlan.dispatch(旧 tool_calls)` 跳过 LLM，并把每条登记挂到 `ToolContext.resume_of` 交给执行器。
`_execute_via_executor` 看到 `resume_of` 就跳过在线 / 能力检查（reload 后执行端还在重连，在线表是空的），拿记录里的
旧 `task_id + device_id` 调 `_send_run_tool_and_wait_stream(resume=True)` → `ExecutorLink.dispatch(resume=True)`：先取
暂存的终态，没有就登记等待、等 outbox 回放，**不再发 `run_tool`**。

两个 ID 别混：`tool_call_id` 是 LLM 生成、写进 messages 后跨 reload 稳定；`task_id` 是每次派发新生成、只在执行端与
outbox 里出现。把两者关联起来的只有那条派发记录。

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
| 派发记录里只有 tool_call_id 没 task_id（落库后、执行器登记前那一瞬 reload） | 回落正常派发（重新生成 task_id）；若旧 `run_tool` 其实已发出，执行端无客户端去重，可能重复执行 —— 已知边界 |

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
