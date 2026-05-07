# Flops 网站并发与事件循环

本文说明 Flops **Web API 进程**在 **多用户、多请求** 下的并发模型：**哪些可以并行、哪些串行、事件循环如何被保护**，以及扩展时应注意的点。实现以仓库当前代码为准，行号可能随提交变化。

---

## 运行时模型

| 层级 | 说明 |
|------|------|
| 框架 | **FastAPI** + **asyncio** |
| 常见部署 | **Uvicorn**，默认 **单 worker 单进程** 时，**每个进程只有一个事件循环线程** |
| 请求 | 每个 HTTP 请求在主线程事件循环上调度为 **协程**；**不是**「每个用户一个 OS 线程」 |

**要点**：只要某段代码在 `async def` 里 **长时间占用 CPU** 或调用 **同步阻塞 I/O**（且没有 `await` / 没有把重活丢到线程池），**该 worker 上所有其它协程**（健康检查、别的用户的聊天、Admin 等）都可能一起挨饿。

---

## 聊天与 Agent：谁并行、谁串行

- **`POST .../chat` 与 `.../chat_v2` 的 docstring**（`server.py`）约定：**每个请求相互独立可并发**；**同一会话内**多轮 LLM + 工具调用在一次流式 run 里 **顺序执行**。
- **Chat v2**：同一 `conversation_id` 若已有 **未结束** 的 run，再次「启动生成」可返回 **409**，避免两个 worker 同时写同一对话。详见 [Chat v2：流式对话架构说明](./chat-v2-streaming.md)。
- **Chat v2 的 worker** 仍是进程内的 **`asyncio.create_task`**，**不是**独立 OS 进程；它与其它请求 **共享同一事件循环**。

---

## 为避免拖死事件循环，主路径做了哪些事

### 1. LLM：异步调用 + 异步读流

主对话路径使用 **`litellm.acompletion(..., stream=True)`**，并用 **`async for chunk in stream_response`** 消费流，避免同步 **`litellm.completion`** + **`for chunk in`** 整块占满循环（尤其在网关自连、首包与重试阶段）。代码中有对应注释说明「本机网关自锁」风险。

### 2. 流式输出中让出调度（`await asyncio.sleep(0)`）

在向前端 **yield SSE** 的过程中多处 **`await asyncio.sleep(0)`**，便于同进程内其它协程插入执行，减轻单条长连接独占感。

### 3. 工具流式：`create_task` + `asyncio.Queue`

部分工具需要边执行边向客户端推 chunk 时，用后台 **`asyncio.create_task`** 跑 **`async def execute_tool`**，主生成器 **`await stream_queue.get()`** 向外写 SSE，结构上避免把工具执行与 SSE 写出绑死在同步阻塞形态上（工具实现内部仍须避免大块同步阻塞）。

### 4. 读会话 API：同步 Redis 放到线程池

**`GET /api/conversations/{id}`** 对同步 Redis 客户端的读、写回使用 **`asyncio.to_thread(...)`**，避免「聊天长连接占着循环时，短 GET 被同步 Redis 拖慢」类问题。注释中说明了与 chat_v2 同域并发时的现象。

### 5. 记忆 steward：SSE 结束后再调度；重活用 `to_thread`

一轮对话结束后，记忆相关逻辑通过 **`asyncio.create_task`** **后台**跑，并尽量不把同步重逻辑直接堆在循环上（参见 `run_memory_steward_after_turn_sync` 与 **`asyncio.to_thread`** 的用法）。

### 6. Chat v2 回放：`snapshot` 缩短持锁时间

**`_ChatV2Run.snapshot`** 只在一小段锁内读 **完成标志**，**大 buffer 的 `list(slice)` 在锁外**做，避免长时间持锁阻塞其它需要短时进锁的逻辑。

### 7. Resource Node 流式

经 Resource Node 的 LLM 代理使用 **`asyncio.Queue`** 等异步原语搬运字节块；多路请求靠 **`req_id`** 区分会话表项。多节点路由见 `tools/resource_node_manager.py`。

---

## 仍为同步或需注意的边角

- **`server.py` 中仍有个别 `litellm.completion(...)`**（非主聊天热路径，具体行号以仓库为准）。若在 **高并发** 下频繁打到这些分支，理论上仍会占用事件循环；主聊天流以 **`acompletion`** 为主。
- **对话主路径里** 仍有大量 **`save_merged_conversation` / 同步 Redis** 调用：是否在您的负载下构成瓶颈，需结合实际 QPS 与 Redis 延迟观察。

---

## 锁与进程内状态（摘录）

以下均为 **细粒度 asyncio 锁** 或数据结构锁，**不是**「全站只能跑一个 agent」：

- 记忆 steward：按用户 + agent 粒度的锁表。
- 本地执行器 WebSocket 登记：**`_executor_ws_lock`** 等。
- Chat v2 run 表、侧栏 SSE 订阅：**`_chat_v2_lock`**、**`_inbox_sse_lock`**。

**Resource Node Hub** 使用 **`threading.RLock`** 保护连接列表等与 asyncio Future 共存的结构；与单进程事件循环配合时需注意：**临界区尽量短**。

---

## 桌面端 Local Executor（与 API 进程不同）

**`FlopsDesktop/python_core/executor/remote.py`** 里，WebSocket **recv** 在 **一条线程**；收到 **`run_tool`** 后用 **`ThreadPoolExecutor(max_workers=8)`** 执行工具，避免本机 **单连接线程** 被长任务堵死。这与 **服务端** agent 协程是两套模型。

---

## 扩展能力时的常见选项

| 方向 | 效果 | 注意 |
|------|------|------|
| 提高 LLM/Ollama 吞吐 | 多 Resource Node、多机 Ollama、调优下游并行度 | Flops 只负责路由与代理；算力上限在推理侧 |
| **Uvicorn `--workers N`** | 多进程分担连接 | **每进程独立内存**；Resource Node WebSocket hub、chat_v2 buffer 等 **不跨进程共享**，需粘性路由或外置状态 |
| 异步化更多 I/O | 减少同步客户端 | 审查剩余同步 Redis / HTTP |
| 队列化重任务 | API 只接请求，worker 进程跑 LLM | 架构改动大，适合明确瓶颈在非 API 时 |

---

## 相关文档

- [Chat v2：流式对话架构说明](./chat-v2-streaming.md)
- [STREAMING-FORMAT.md](./STREAMING-FORMAT.md)
