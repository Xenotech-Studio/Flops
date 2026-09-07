# Chat v2：流式对话架构说明

本文描述 Flops **chat_v2** 的设计与行为：把 **agent 循环（LLM + 工具调用等）** 与 **单次 HTTP SSE 连接** 解耦，使多标签页共享同一次回复、连接断开后后台仍可继续输出，并在 **整页刷新** 后仍能回放已产生 chunk 并续上实时流。

**SSE 事件的 JSON 形状**与旧版一致，见 [STREAMING-FORMAT.md](./STREAMING-FORMAT.md)。

---

## 设计目标

| 目标 | 说明 |
|------|------|
| 解耦 | Agent 循环跑在独立 **worker**（asyncio Task）里，不随某个 `StreamingResponse` 的生命周期结束而中止。 |
| 可重放 | 每次 run 维护顺序 **buffer**，新连上的客户端先按序收到历史 chunk，再进入实时订阅。 |
| 多订阅 | 同一 `run_id` 允许多个 HTTP 连接同时订阅；新事件 **广播** 给所有当前订阅者。 |
| 可恢复 | 浏览器刷新后通过 Redis 中的「进行中」标记识别 run，再用 **subscribe_only** 重连。 |
| 兼容 | 旧接口 **`POST /api/conversations/{id}/chat`** 行为不变；未升级客户端继续走 v1。 |

---

## 核心概念

### 一次「回复任务」= 一个 run

- 每次用户发起一轮生成（发送消息或 regenerate），服务端创建一个 **`run_id`**（UUID hex）。
- **`buffer`**、**worker**、订阅队列均 **按 `(user_id, conversation_id, run_id)` 绑定**，不同对话、不同轮次互不干扰。
- run 把手为 `KernelChatV2Run`（`backend/conversation_system/kernel_chatv2.py`，`server.py` 内别名 `_ChatV2Run`）：`subscribers`（`asyncio.Queue` 集合）、`done` 标志等在进程内；**buffer 持久化在 Redis**——`chatv2:run:{run_id}:buffer`（List，每条为一段完整 SSE 帧，通常为 `data: {...}\n\n`）与 `chatv2:run:{run_id}:meta`（Hash），由 `ChatV2RunStore`（`backend/conversation_system/chatv2_state_impl.py`）负责落盘。

### Worker

- **`POST .../chat_v2`** 且带有效 `message` 或 `regenerate` 时：复用与 v1 相同的 `generate_response()` 异步生成器逻辑，但 **不向当前 Response 直接 `yield`**，而是把每个 chunk 经合并后 **append 到 run 的 Redis buffer**（进程内 log 同步保留，供本机订阅者低延迟读取），并 **推送到所有已挂上的 subscriber 队列**。
- Worker 在 **finally** 中：`done=True`、通知订阅者结束，并 **清除 Redis** 中该会话的「进行中」字段（见下文）。

### 订阅与回放

- **`_chat_v2_subscribe_stream(run, replay_from)`**：
  1. 从 `buffer[replay_from:]` **顺序 yield** 已有 chunk（可一次把历史「灌」给客户端）。
  2. 若 run 未结束：将当前连接登记为 subscriber，之后 worker **每 append 一次**，订阅队列收到相同 chunk，**实时 yield**。
- **`replay_from`** 表示 **buffer 下标**（从 0 开始），与「已消费的 SSE 事件条数」在实现上一致（每条 buffer 元素对应一条 `data:` 行所属的帧）。

---

## HTTP 接口行为

### `POST /api/conversations/{conversation_id}/chat_v2`

**1）启动一轮生成**（与 v1 相同请求体）

- Body：`{ "message": "..." }` 或 `{ "regenerate": true, "after_user_index": N }`。
- 可选 **`client_context`**（对象）：宿主场景（如 FlowDoc CoWriter、未来 FlopsWeb 手动 CoWriter）。校验通过后写入会话 **`conversation.client_context`**，并在每轮 LLM 的 **system 运行时简报** 中注入「【宿主与集成上下文】」段落（不进入用户气泡）。`schema_version` 当前仅 **`1`**；传 **`{}`** 可清除会话内已存上下文。字段与长度限制见 `prompts.normalize_client_context_payload`。
- 服务端完成对话预处理（写用户消息、Redis、取消键等）后：
  - 新建 `run`，写入 Redis **`active_chat_v2_run_id`**、**`active_chat_v2_run_started_at`**。
  - buffer 首帧通常为 **`type: "v2_run"`**，携带 **`run_id`**，供客户端后续重连。
  - 当前 HTTP 连接 **既可** 作为第一个订阅者（回放 0 + 实时），行为上对客户端仍是普通 SSE。

**2）仅订阅 / 恢复**（刷新或断线重连）

- Body：`{ "subscribe_only": true, "run_id": "<uuid>", "replay_from": <int> }`。
- 不要求带 `message`；根据 `run_id` 找到内存中的 run，返回 **`StreamingResponse`**，先回放再订阅。

**3）冲突**

- 同一会话 **已存在未结束的 v2 run** 时，再次发起「启动生成」可返回 **409**，避免两个 worker 写同一对话状态。

### `POST /api/conversations/{conversation_id}/chat`（v1）

- 仍在 **单次响应** 内直接迭代 `generate_response()`，无 run buffer、无 `v2_run` 事件；供桌面端等 **未改用 chat_v2** 的客户端使用。

---

## Redis 与会话状态

存储在 **`conversation:{user_id}:{conversation_id}`** 对象上：

| 字段 | 含义 |
|------|------|
| `active_chat_v2_run_id` | 当前进行中的 v2 run；无则为空/不存在 |
| `active_chat_v2_run_started_at` | ISO 时间戳，可选排查用 |
| `client_context` | 可选；宿主传入并经规范化后的上下文，供 system 简报使用 |

**写入**：worker 启动前写入。  
**清除**：worker **正常/异常结束**时在 finally 里按 `run_id` 匹配后删除。  
**GET `/api/conversations/{id}` 时**：若 `run_id` 指向的 run 已结束、或在进程内与 Redis store 中均不存在，会 **整理（sanitize）** 并写回 Redis，避免进程重启后前端永远认为「仍在生成」。

**subscribe_only** 若返回 404 且 Redis 里仍是该 `run_id`，服务端可顺带清除上述字段（与 sanitize 目的一致）。

---

## Web 前端（FlopsWeb）约定

1. **默认请求** `chat_v2`；解析逻辑与 v1 相同，额外识别 **`type: "v2_run"`**（取 `run_id`，不参与渲染）。
2. **断线重连**：使用 `subscribe_only` + `run_id` + **`replay_from`**（已消费事件数 / buffer 下标）。
3. **整页刷新**：
   - `GET` 对话若含 `active_chat_v2_run_id`，先将消息列表 **截断到最后一条 user 之后**，避免 Redis 中半截 assistant/tool 与 buffer 全量回放 **叠成两行**。
   - 再自动 **`subscribe_only`，`replay_from: 0`**，回放完整 run 再续播。
4. **侧栏列表**：见下一节。

---

## 侧栏：对话列表与「进行中」同步

- **`GET /api/conversations`**：列表项可选字段 **`chat_v2_running`**、**`chat_v2_unread`**（bool）。前者表示是否仍有进行中的 v2 run；后者表示 **本轮 v2 已结束** 但 **任意客户端尚未通过 `GET /api/conversations/{id}` 打开过该会话**（侧栏用对勾代替原 loading 位）。旧客户端可忽略。
- **Redis**：会话对象上的 **`chat_v2_unread`** 在 v2 worker **`finally`** 与清除 `active_chat_v2_run_id` 时一并写入 `true`；**`GET /api/conversations/{id}`** 进入时若存在则 **移除并写回**，并 SSE 通知 **`conversation_unread`: false**。新开一轮 v2（写入新 `active_chat_v2_run_id`）时会 **去掉** 该标记并在曾有过 unread 时推送 **`unread`: false**。
- **`GET /api/conversations/inbox/stream`**：首帧 **`type: "inbox_snapshot"`** 含 **`running`** 与 **`unread`**（各为 `conversation_id -> true` 的映射，通常仅有进行中的会话出现在 `running`、仅有未打开过的会话出现在 `unread`）；之后有 **`conversation_run`**、**`conversation_unread`** 事件（均含 **`conversation_id`**；后者另有 **`unread`** bool）。认证与传输方式同前。
- **进程内广播**：inbox 事件的订阅者登记表（`_inbox_sse_subscribers`）在 API 进程内存中；多 API 副本时各副本只推送连到本机的侧栏客户端，跨副本转发（如 Redis pub/sub）**未实现**。**权威状态仍以 Redis + 列表字段为准**，客户端刷新列表即收敛。

---

## 限制与注意

1. **Worker 在 API 进程内**：buffer/meta 已持久化到 Redis（见上），进程重启后旧 `run_id` 可经 `KernelChatV2Run.from_redis` **只读重建**，完整回放已落盘 chunk（近完成 run 有约 30 分钟回放窗口）；但生成中的 worker 是进程内 asyncio Task，**重启不续跑**（meta 标记 `interrupted_by_reload`），客户端只能拿到重启前已持久化的部分。进行中 run 的 **实时订阅** 同样只在持有该 run 的副本上可用。
2. **多副本实时推送未打通**：inbox 侧栏广播是进程内的（见上节），跨副本转发需引入 Redis pub/sub 等机制——当前未实现。权威状态以 Redis + 列表字段为准，客户端刷新列表即收敛。
3. **事件顺序**：客户端应按收到顺序处理；`replay_from` 必须与服务端 buffer 下标一致，否则可能重复或跳过 chunk。
4. **事件循环与全站并发**：v2 的 worker 仍是 **同一进程内的 asyncio Task**，与其它请求 **共享一个事件循环**。主对话路径已优先使用 **`litellm.acompletion` + `async for`** 等进行异步 I/O；若在业务代码中引入 **长时间同步阻塞**（同步 LLM、同步 Redis、重 CPU），仍可能导致同 worker 上其它请求迟滞。总览见 [WEB-CONCURRENCY.md](./WEB-CONCURRENCY.md)。

---

## 相关文件（实现参考）

- 服务端：`server.py`（`chat_v2` 分支、`generate_response`、Redis 字段、sanitize；`_ChatV2Run` 为 `backend/conversation_system/kernel_chatv2.KernelChatV2Run` 的别名）、`backend/conversation_system/chatv2_state_impl.py`（Redis run 状态：meta / buffer / active-set）
- Web 前端：`FlopsWeb/src/pages/Chat.jsx`（`chat_v2`、重连、`subscribe_only`、刷新恢复与消息截断）
