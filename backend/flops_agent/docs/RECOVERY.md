# 标准恢复配方 —— 进程重启后把被打断的 run 续起来

> 框架把**编排**做完了（枚举、断路器、调度）；产品层只需要实现两个钩子。
> 本文是那份"不必从零推导"的配方。生产参照：Flops `server.py` 的
> `_chatv2_self_call_resume` 与 startup 接线；最小参照：`sample_product/server.py`
> `on_startup`。

## 框架已经做的（`Runtime.recover(resume, on_gave_up=…)`）

1. **枚举**：`RunStore.list_active_run_ids()` 里状态为 interrupted 的 run；
2. **孤儿清理**：meta 已缺失的 run 直接 `delete_run`；
3. **断路器**：`mark_resuming` 递增 resume_count，超上限的"毒丸 run"不再重试，
   转而调用 `on_gave_up(meta)` 让产品层清外部指针（会话活跃标记等——若产品层用框架
   的 `clear_session_active_run`，传它即可）；`note_progress` 在 run 取得真实进展
   时清零计数，防止长会话被上限误杀；
4. **后台调度**：每个待恢复 run 异步调用产品层的 `resume(run_id)`，互不阻塞启动；
5. **步内续派**：派发前 `Runner.before_dispatch`（落库）+ `record_dispatches`（经
   `RunStore.record_dispatch` 登记「已派未收」）；续起 run 的首步 `Runner.resume_dispatch_plan`
   看到尾条 `assistant.tool_calls` 且登记还在，就 `StepPlan.dispatch` 接着派、不再问模型，
   并把登记经 `ToolContext.resume_of` 交给执行器。工具跑在远端时，执行器把 task_id 等
   派发事实 `ctx.record_dispatch()` 进同一条记录，续派时据此只等结果不重发
   （`flops_agent.executor.ExecutorLink.dispatch(resume=True)`，见 executor 包）。

SIGTERM 侧框架同样有位：`Runtime.shutdown()` 打断不终结、唤醒订阅者；
`Run.finish` 在 interrupted 情形落 `mark_interrupted`（区别于用户取消）。

## 产品层要实现的两个钩子

### `resume(run_id)` —— "怎么重新起这个 run"（部署事实）

标准形态是**自调用自己的聊天入口**，带 `internal_resume` 语义：

```python
async def my_resume(run_id: str) -> None:
    meta = run_store.get_meta(run_id)                  # owner / session 定位
    keys = my_key_custody.take(run_id)                 # ← 零知识部署的关键，见下
    await chat_entry(                                  # 复用生产入口，不造平行路径
        session_id=meta.session_id, owner_id=meta.owner_id,
        body={"internal_resume_run_id": run_id, **keys_as_wire(keys)},
    )
```

要点：

- **复用同一个 run_id**：客户端断线重连拿旧 run_id 就能 `subscribe(from_cursor)`
  续上原 buffer；给订阅者发一帧"当前 step 回滚"（Flops 的 `v2_step_rollback`），
  让前端丢弃上一进程没写完的 partial 段，避免重复拼接。
- **续起的第一步不要再调 LLM**：上一轮可能已把 tool_calls 发出去了 —— 框架默认
  `plan_step` 已经会判（`resume_dispatch_plan`），前提是 `RunStore` 实现了派发登记三个
  可选方法；覆写了 `plan_step` 的产品层记得调它。
- **失败要有终态**：自调用失败时 `mark_finished(status="resume_failed")` + 给
  buffer 补一帧失败事件 + 清理密钥登记，别让 run 卡在"既没跑也没死"。

### 密钥监护（零知识加密部署才需要）

服务端不持钥时，重启会丢掉内存里的 K_conv。配方（Flops 生产版）：

1. 运行期把每个在途 run 的密钥登记在**进程内存表**（不落任何持久层）；
2. **SIGTERM 钩子**把在途表 flush 进 OS 级 keystash（Linux framework keyring，
   `flops_agent.crypto.keystash`：session keyring + `@u` 链接保 possession）；
3. `resume(run_id)` 用 `keystash.take(run_id)` 取回、用完即清；
4. 客户端下次真实请求带 wire 密钥时回归常态。

明文部署跳过本节，`resume` 里不碰 keys 即可。

### `on_gave_up(meta)` —— 断路器放弃后的清理

至少要做：清掉会话上的活跃 run 指针（否则前端永远显示"运行中"、新消息 409）。
用框架入口一行即可：

```python
on_gave_up=lambda m: runtime.clear_session_active_run(
    m.session_id, owner_id=m.owner_id, run_id=m.run_id)
```

## 启动顺序（容易踩的一个坑）

```
接线 database / run_store / 各钩子  →  runtime.recover(...)  →  开始对外服务
```

`recover` 必须在存储接线**之后**；测试进程**绝不要**跑真实 recover ——
它会把生产里被打断的 run 抢过来续跑（Flops 的 golden harness 因此只复刻接线、
桩掉恢复步骤，见 `tests/server_golden_harness.py` 开头注释）。
