# 5. 取消、挂起与续答

服务型 agent 的控制流不能只有“完成”或“异常”。用户会点停止；工具会要求确认；工作进行时还会有新消息到来。框架把这三种情况分别建模，避免产品层在 HTTP handler 里另写一套循环。

## 取消：停止 Run，不是关闭 SSE

关闭浏览器连接只是不再订阅，默认不会取消工作。真正的取消应调用 Run 或 Runtime：

```python
# 手里已有运行把手时
await run.stop()

# 按会话取消；本进程优先，接有 RunStore 时也会写共享停止意愿
stopped_run_id = await runtime.stop_session("conv-42", owner_id="u-7")
```

Runner 会在 chunk 和工具边界检查停止请求，随后发出 `Cancelled` 并以 `RunStatus.STOPPED` 收束。远程执行器还要把停止传播给自己的任务系统：可在产品的调度代码中用 `runtime.runs.get(ctx.run_id).on_stop(...)` 为已派发任务登记取消回调（先确认该 run 存在）。不要把 HTTP disconnect 当作唯一取消信号。

新代码优先使用 `stop_session()`：它既能命中本进程的 Run，也会在支持停止意愿的 `RunStore` 中请求另一个 worker 停止。较早的 `runtime.stop(session_id)` 只查本进程，适合确实已持有本地运行态的低层调用。`Run.stop()` 也是请求而不是强杀：它让框架在检查点整理历史、发终止事件并唤醒订阅者；外部执行器需要利用 `Run.on_stop()` 主动终止正在跑的远端任务。

## 挂起：工具需要人来决定

有些工具不应立即返回结果。例如 `ask_user_question` 让模型提出选项，框架会发 `InteractionRequested`，保存挂起标记，再发 `Suspended`。这轮状态是 `RunStatus.SUSPENDED`，不是失败。

先将内置工具注册到你的私有注册表：

```python
from flops_agent import Runtime, ToolRegistry, register_ask_user_question

registry = ToolRegistry()
register_ask_user_question(registry)
runtime = Runtime(llm=my_llm, database=my_database, registry=registry)
```

客户端收到 `InteractionRequested` 后显示问题和选项。用户回答时，重新加载 Session 并带 `Query.answer(...)` 启动新 Run：

```python
session = await runtime.load_session("conv-42", owner_id="u-7")
answers = [{"question": "要继续吗？", "answer": "是"}]
run = runtime.start(session, Query.answer(answers))
```

框架把这份回答变成先前工具调用的工具结果，再让模型继续。回答本身不会伪装成一条普通 user 消息。对于自定义交互类型，继承 `Runner.resolve_interaction(pending, query)`，把产品的“批准/拒绝”语义变成该工具的结果；返回 `None` 表示现在还不能解决，挂起标记保留。

如果这时没有待答交互，或同一回答被重复提交，框架不会调用模型，而是以 `LoopFinished(reason="no_pending_interaction")` 正常收束。HTTP 产品应把这种技术上正常的空结果翻译成“该确认已过期或已处理”的用户可读响应；不要把它当作模型故障重试。

如果决策只会等待数秒、你确实希望保持连接，`Runner.after_execute()` 可以返回 `Interaction.wait_for(waiter)`；长期等待应选择 `Interaction.suspend(...)` 或 `InteractionRequest`，释放这轮连接与 worker。两者的区别是：`InteractionRequest` 是工具 handler 的“请用户回答”结果，会自动建立可续答的标记；`Interaction` 是 Runner 在工具已执行后作出的流程决定。

## 工作中收到的新输入

`runtime.deliver()` 将消息投进 Inbox，而不是打断当前步骤：

```python
runtime.deliver(
    "conv-42",
    {"role": "user", "content": "另外也看看明天。"},
    when="step",
)
```

`when="step"` 在最近的循环间隔点插入；`when="turn"`（默认）等当前回合收束后再作为新用户消息继续同一 Run。默认 `MemoryInbox` 只在进程内有效；多 worker 服务应注入共享 Inbox 实现。没有活跃 Run 时消息仍留在队列，直到下一轮的第一个边界。

下一篇：[重启恢复](06-recovery.md)。
