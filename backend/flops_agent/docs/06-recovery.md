# 6. 重启恢复：进程死后怎样继续

停止按钮是有意结束；进程重载、部署或崩溃则不是。若 agent 正在执行工具，丢掉运行既让用户无从得知，也可能在恢复时重复执行副作用。框架把恢复的编排放进 Runtime，把“这套部署如何重新取得会话、密钥和入口”的事实留给产品层。

## 关停时先标记，不要伪装成完成

在产品的 SIGTERM/应用关停钩子中调用：

```python
await runtime.shutdown()
```

它会将所有在途 Run 标为 `interrupted`，唤醒订阅者让客户端重连，但不把它们标为 done。进程生命周期随后收走后台任务；`RunStore` 中的 interrupted 状态成为下一进程的恢复线索。若产品有零知识密钥暂存等部署工作，也在同一个关停钩子完成。

## 启动时让 Runtime 编排

完成 `database`、`run_store` 和产品钩子的接线后、开始对外服务前调用：

```python
async def resume(meta) -> None:
    # meta 来自你的 RunStore，形态由实现定义。
    session = await runtime.load_session(meta.session_id, owner_id=meta.owner_id)
    runtime.start(session, run_id=meta.run_id)


await runtime.recover(
    resume,
    on_gave_up=lambda meta: runtime.clear_session_active_run(
        meta.session_id, owner_id=meta.owner_id, run_id=meta.run_id,
    ),
)
```

实际产品往往不是直接调用 `start()`，而是带内部 `run_id` 重新进入自己的聊天入口。这样认证、密钥接收、会话定位和正常请求走同一条路径。关键要求是**复用原来的 `run_id`**：旧客户端拿着这个 id 和游标才可接回原日志。

`Runtime.recover()` 会列举可恢复 run、清理缺失元数据的孤儿、调用 `mark_resuming()` 让存储的断路器计数，再异步调度 `resume(meta)`。连续失败超过产品存储设定的预算时，`mark_resuming()` 返回 0，框架调用 `on_gave_up(meta)`；该回调应清理产品维护的外部指针。

`recover()` 的返回值是“已安排多少个恢复任务”，不是“它们都已恢复成功”。`resume(meta)` 在后台运行，启动健康检查不能只因这个整数大于零就报告恢复完成；产品应记录恢复任务的成功/失败，并根据自身部署策略决定何时接收流量。

## 工具在半路时

RunStore 可实现 `record_dispatch()`、`pending_dispatches()` 和 `clear_dispatches()`。框架在派发前登记调用；恢复后的首步看到未完成登记和历史中的工具调用时，会直接续派而不是再次询问模型。远程执行器应把任务 id 等事实通过 `ToolContext.record_dispatch()` 记录，并在 `ctx.resume_of` 存在时复用旧任务或只等待旧结果，避免重复副作用。

恢复不是 `InMemoryRunStore` 的用途：内存存储在进程退出时已消失。生产 RunStore 需要跨进程的日志、状态、最新 run 索引和（如需跨进程取消）停止意愿。

恢复前最后检查一次副作用：能重试的纯读取工具和不可重试的“创建订单 / 执行命令”完全不同。框架用派发登记给执行器传递 `ctx.resume_of`，但只有执行器在首次派发时用 `ctx.record_dispatch(task_id=...)` 记录了远端事实，并在恢复时复用或查询该任务，才能真正做到不重复执行。没有这两步，恢复只是在正确地重启循环，不等于业务上幂等。

下一篇：[扩展框架](07-extending.md)。
