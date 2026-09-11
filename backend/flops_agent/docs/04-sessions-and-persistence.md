# 4. 会话与持久化：把历史当作可演进的数据

一个短脚本可以把消息留在内存；服务不能。历史要在下一次请求仍可加载，重连日志要跨 worker 可见，重新生成不能整段覆写几千条记录。框架因此把“对话”与“一轮运行”的持久化分开。

## Database 保存 Session

`Database` 保存会话的元数据和消息。它不是 `load()/save()` 的胖对象，而是一组细粒度原语：读元数据、按范围读消息、计数、追加、截断、原地下标替换、局部更新元数据和创建会话。

```python
runtime = Runtime(llm=my_llm, database=my_database)

session = await runtime.load_session("conv-42", owner_id="u-7", keys=request_keys)
run = runtime.start(session, Query.text("继续"), keys=request_keys)
async for _ in run.subscribe():
    pass
```

默认 Runner 在合适的边界持久化历史；你通常不需要手工调用保存。若在框架外编辑了 `Session`，使用 `await runtime.save_session(session, keys=...)`。同步脚本场景才使用 `load_session_sync()` 与 `save_session_sync()`。

为什么这些 API 这么细？追加新消息不应重写旧历史；重新生成需要截断；续写需要替换尾消息；改标题不应读取或加密全部内容。`sync_session()` 会根据长度选择追加、截断或安全地重写最后一条；中段的特殊修改应当场调用 `replace_message()`，而不是寄望一次“保存整个 Session”。

`keys` 是透传槽。零知识加密的产品可以每次请求给后端自己的密钥形态；框架不解释、不缓存也不落盘。

`InMemoryDatabase` 是完整语义的参考实现，适合示例和测试；它随进程消失，不能作为生产存储。

## RunStore 保存 Run

`Database` 回答“这场对话说过什么”；`RunStore` 回答“这一轮跑到哪里、浏览器该补哪些输出”。接上 `Runtime(run_store=my_store)` 后，框架会在创建 Run 时登记元数据、在每次日志段完成时保存它、结束时标记终态。

```python
runtime = Runtime(
    llm=my_llm,
    database=my_database,
    run_store=my_run_store,
)
```

跨进程的重连、停止意愿和重启恢复都依赖 RunStore 的相应可选能力。`InMemoryRunStore` 适合单进程演示；生产实现通常用共享存储，并保证 `append_chunks()`、`buffer_range()` 和状态更新按同一 run id 工作。

## Session 的安全编辑

`Session` 提供按消息 id 的 `truncate_after()`、`truncate_before()` 与按用户回合的 `rewind_to_user_turn()`。可能丢掉另一个用户回合时，这些方法要求显式 `consent=True`，否则抛出 `TruncationNeedsConsent`。这是在产品层确认 UI 之前避免静默误删历史的护栏。

重新生成的一般顺序是：先按产品的用户意图定位并截断 Session，保存这次编辑，然后 `runtime.start(session)` 以空 Query 续跑。不要发明一个与会话状态重复的 `regenerate=True` 参数。

下一篇：[取消、挂起与续答](05-cancellation-and-suspension.md)。
