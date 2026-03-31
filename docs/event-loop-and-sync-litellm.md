# 事件循环与同步 LiteLLM 调用（后端「整站卡住」说明）

## 现象

- 某次对话在调用上游 LLM（如 `flops/...` 经 OpenAI 兼容网关）时，出现 **长时间等待、超时、客户端自动重试**（日志中可见 `openai._base_client` 的 `Retrying request to /chat/completions`）。
- 在这段时间内，**同一 API 进程 / 同一 Uvicorn worker 上** 的其他请求（健康检查、Admin、其他用户的接口）也 **明显迟滞或像「卡死」**，直到该次 LLM 调用结束或最终抛错。

## 原因（结论）

Flops 服务端基于 **asyncio + FastAPI/Uvicorn**：通常 **每个 worker 进程内只有一个线程在执行事件循环**，所有 `async def` 路由和 `asyncio.create_task` 出来的任务 **共享这一条循环**。

主对话路径里，`generate_response()` 虽是 **async 生成器**，但在内部 **直接调用同步 API**：

- `litellm.completion(..., stream=True)` 以及随后的 **`for chunk in stream_response:`**  
  底层使用 **同步阻塞** 的 HTTP 客户端（连接、读首包、读流、超时与重试均在 **当前线程** 内完成）。

**只要执行到没有 `await` 的同步阻塞代码，事件循环就无法切换去处理其他协程。** 因此在：

- `litellm.completion(...)` **尚未返回**（含首次建连、等待首包、重试间隔），或  
- `for chunk in stream_response` 里 **`next()` 阻塞在 socket 上**、且尚未执行到后面的 `yield` / `await asyncio.sleep(0)`  

的整段窗口内，**该 worker 上的其他异步工作都会被拖住**。

这与 **chat_v2 把生成逻辑放进独立 `asyncio` Task** 并不矛盾：Task 仍在 **同一事件循环** 上调度；**循环一旦被同步 I/O 占满，所有 Task 一起挨饿**。

实现位置（随代码演进行号可能变化，以仓库内实际为准）：

- `server.py`：`generate_response` 内 `litellm.completion` 与 `for chunk in stream_response`。

## 常见误解

| 误解 | 实际情况 |
|------|----------|
| 「用了 `stream=True` 就不会长时间阻塞」 | 流式只在 **已开始迭代且频繁 yield** 时更容易穿插让出循环；**首次请求建立与重试** 仍可能长时间 **无 yield**。 |
| 「`async def` 会在别的线程跑」 | **不会**。`async def` 只在遇到 **`await` / `yield`（异步生成器）** 时把控制权交还事件循环；中间插入的同步阻塞调用 **仍占满该线程**。 |
| 「chat_v2 worker 是独立进程」 | worker 是 **asyncio Task**，**不是**独立进程；多进程需 **多个 Uvicorn worker** 或单独拆服务。 |

## 可选缓解与根治方向（实现状态以仓库为准）

以下为架构层面的选项，**未逐项表示当前仓库已落地**：

1. **异步调用链**：在可行且行为一致的前提下，改用 `litellm.acompletion`（及 `async for`），使网络 I/O 变为可 `await` 的异步操作。  
2. **线程隔离**：在线程池中执行同步 `litellm.completion` 与同步迭代流式结果，通过 `asyncio.Queue` 把 chunk 送回 async 侧再 `yield`（需注意取消、超时与异常传播）。  
3. **多 Uvicorn worker**：多进程分摊连接，**单 worker 内仍会互相阻塞**，但 **不同 worker 之间** 可继续服务。  
4. **LLM 独立服务 / 队列**：API 只做网关与 SSE，模型调用在独立进程或服务中执行。  
5. **收紧超时与重试**：减轻单次占用时长，**不能**从根上消除「同步调用占满事件循环」问题。

## 相关文档

- [Chat v2：流式对话架构说明](./chat-v2-streaming.md)（worker 与 SSE 设计；与本文所述「阻塞」正交）
- [STREAMING-FORMAT.md](./STREAMING-FORMAT.md)（SSE 载荷形状）
