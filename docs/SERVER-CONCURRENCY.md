# Flops 网站并发与事件循环

本文说明 Flops **Web API 进程**在多用户、多请求下的并发模型：哪些并行、哪些串行、事件循环怎么被保护，以及扩展时的注意点。
一次 chat 请求从入口到收尾的完整路径见 [chat_request_walkthrough.md](./chat_request_walkthrough.md)。

---

## 运行时模型

| 层级 | 说明 |
|------|------|
| 框架 | FastAPI + asyncio |
| 部署 | Uvicorn 单 worker 单进程：**每个进程只有一个事件循环线程** |
| 请求 | 每个 HTTP 请求在事件循环上是一个协程；不是「每个用户一个 OS 线程」 |

只要某段代码在 `async def` 里长时间占用 CPU 或做同步阻塞 I/O（没有 `await`、没丢线程池），该进程上所有其它协程
（别的用户的聊天、Admin、健康检查）一起挨饿。

---

## 聊天与 Agent：谁并行、谁串行

- 不同请求、不同对话互相独立，并发跑。
- 一个 run 内部串行：多步 LLM + 工具调用在内核 `Runner.loop` 里顺序执行（同一步的多个工具也是逐个派发）。
- 同一对话同一时刻只有一个活跃 run：`chat_v2` 入口对普通外部请求做 active-run 检查，已有活跃 run 返回 409；
  服务端内部自起的 run（后台任务触发、挂起回应续起、待发队列）不做这个检查，由各自的 spawner 先看
  `active_chat_v2_run_id` 决定要不要起。
- run 是进程内的 `asyncio.Task`（`Runtime.start`），与其它请求共享同一事件循环，不是独立进程。

---

## 主路径怎么避免拖死事件循环

1. **LLM 异步读流**：`FlopsRunner.consume_stream` 用 `runtime.llm.acompletion(stream=True)` + `async for chunk`；
   同步 `litellm.completion` 只剩记忆蒸馏 / dream / 压缩这些后台路径在用。
2. **工具流式走队列**：`_dispatch_streaming` 把工具执行放进 `asyncio.create_task`，主循环 `await q.get()` 逐 delta
   发帧，工具执行与 SSE 写出不绑死。工具实现内部仍须自己避免大块同步阻塞。
3. **落库丢线程池**：内核 `Runner.persist` 用 `asyncio.to_thread(sync_session, …)`，加密后端的重写不卡循环；
   `sync_session` 只写差异（追加几条写几条、等长只重写末条）。产品侧 `save_merged_conversation` 的全量重写只在
   非纯追加路径（截断 / meta-only）才发生。
4. **记忆蒸馏后台化**：一轮收尾后 `Agent.schedule_remember` 起后台 task，蒸馏本体按用户 + agent 粒度加锁串行，
   失败不影响本轮。
5. **短请求里的同步 Redis 用 `to_thread`**：`GET /api/conversations/{id}` 等读会话接口对同步 Redis 客户端的读写用
   `asyncio.to_thread`，避免被同域的长连接拖慢。
6. **Resource Node 流式**：经资源节点的 LLM 代理用 `asyncio.Queue` 搬字节块，多路请求靠 `req_id` 区分；hub 的连接表用
   `threading.RLock`（与 asyncio Future 共存），临界区要短。

---

## 已知的同步边角

- 主对话路径仍有同步 redis-py 调用（会话 meta 合并、挂起标记、各类 Redis 记录）。单次都很短，但**在循环里对全量对话
  逐个 `exists` / `get`** 曾把事件循环钉死（inbox SSE 事故），诊断方法见 `logs/stall_traceback.log`（`kill -USR1`）。
- 工具输出未在入口限长时，后处理的 O(n²) 归一化曾全站卡死；规则是入口当场限长。

---

## 锁与进程内状态

都是细粒度 `asyncio.Lock` 或数据结构锁，不是「全站只能跑一个 agent」：

- 本地执行器 WebSocket 登记：`_executor_ws_lock`；终端路由：`_terminal_routes_lock`；侧栏 SSE 订阅：`_inbox_sse_lock`。
- 运行中的 run 由内核 `RunPool` 持有；跨进程接流与恢复靠 `RunStore`（Redis）。
- Resource Node hub：`threading.RLock`。

---

## 桌面端 Local Executor（与 API 进程不同）

`FlopsDesktop/python_core/executor/remote.py`：WebSocket 收包在一条线程，收到 `run_tool` 后交 `ThreadPoolExecutor`
执行，避免单连接线程被长任务堵死。这与服务端的协程模型是两套。

---

## 扩展时的常见选项

| 方向 | 效果 | 注意 |
|------|------|------|
| 提高 LLM / Ollama 吞吐 | 多 Resource Node、多机 Ollama | Flops 只负责路由与代理；算力上限在推理侧 |
| Uvicorn `--workers N` | 多进程分担连接 | 每进程独立内存：Resource Node hub、RunPool 不跨进程共享，需粘性路由或外置状态 |
| 异步化更多 I/O | 减少同步客户端 | 审查剩余同步 Redis / HTTP |
| 队列化重任务 | API 只接请求，worker 进程跑 LLM | 架构改动大，适合明确瓶颈在非 API 时 |

---

## 相关文档

- [chat_request_walkthrough.md](./chat_request_walkthrough.md) —— 一次请求的完整路径
- [HOT-RELOAD-RESILIENCE.md](./HOT-RELOAD-RESILIENCE.md) —— 进程重启不打断对话
- [STREAMING-FORMAT.md](./STREAMING-FORMAT.md) —— SSE 事件协议
