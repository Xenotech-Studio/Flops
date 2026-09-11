# 从文档整理得到的设计观察

本文只记录“难以向新读者线性解释”的 API 或边界；它不是待办列表，也不替代 [TODO.md](TODO.md) 的唯一待办地位。

1. `Runtime.stop()` 与 `Runtime.stop_session()` 的职责重叠且命名容易误导。两者都按 `session_id` 操作；前者只查进程内池并返回 `bool`，后者还处理 RunStore 的跨进程停止意愿并返回 `run_id | None`。新用户很难仅从名字推断应选哪一个，公开面值得收敛或明确一个为低层兼容 API。
2. `WireCodec.delivery_to_sse()` 对回放段不注入 `cursor`，而实时段会注入；同时它明确允许合并后的回放与原始实时事件不同粒度。语义本身合理，但客户端如何在“回放结束、还未收到新实时帧”时确认保存哪个 cursor 不够直接，接口若能提供回放完成位置或统一的 cursor 载体会更容易安全使用。
3. `RunStore` 的协议将核心方法和大量可选能力放在同一个 `Protocol` 中，再以 `getattr` 做能力探测。文档必须反复说明哪些恢复、跨进程取消、日志预热和续派能力会静默降级；拆成基础日志协议与可选的停止/恢复/派发 capability 协议，会使部署所需能力更可见、也更易类型检查。
4. 人在回路有两套相近入口：工具返回 `InteractionRequest`（自动形成可回答的持久化交互），Runner 的 `after_execute()` 返回 `Interaction`（可继续、原地等待或挂起）。两者服务不同层级，但对初学者而言“工具要等人”应选择哪个不够一眼可知；可考虑提供一个更明确的决策表或以名称区分“请求用户回答”和“执行后控制流”。
5. `Agent` 被设计为可独立于 Runtime 的身份实体，但当前 `Runtime` 只接收单个 `agent`，而文档所需的“一个进程可服务多个人设”需要产品层使用 `with_overrides(agent=...)` 或自行构造 Runtime 派生体。这个多 agent 主路径没有一个直接、显名的按请求选择入口，概念承诺与最短用法之间仍有距离。
6. `Query` 的定位很清晰（只表达新增贡献），但 `Query.answer()` 的语义取决于 Session 中已有挂起标记；没有标记时它静默以 `LoopFinished(reason="no_pending_interaction")` 收束。对 HTTP 产品而言，这个正常但空的结果需要额外翻译成用户可理解的冲突/过期回应，框架若提供显式结果或事件会更好接入。
7. 框架的上下文压缩组件（`ProjectionConfig`、`CompactionPolicy`、`CompactionStore`）已具备大量通用机制，但未由 `Runtime` 或默认 `Runner` 接线。文档无法给出“打开压缩”的最短正确路径，只能要求产品自行组合窗口解析、摘要 LLM 路由、存储和 `project_messages()`；这使一个应属于框架主能力的采用路径仍显得过长。
8. `sample_product` 名义上展示 server、执行端和前端三角色，但只有 server 与执行端是可运行 self-demo；没有实际 HTTP/WS 接线，HTML 不能直接连到 `server.py`。它很适合作为 seam 形状参考，却无法充当“复制即得三进程产品”的 Quick Start，示例边界应更明确或补一个真正可启动的传输适配层。
9. `Runtime.with_overrides()` 的派生配置没有默认保留原 Runtime 的 `agent`、`inbox`、`wire` 和部分运行策略。它可以显式传 `agent=...`，但在已有 Agent 的 Runtime 上仅覆写模型会静默丢失身份；这与“仅改少数配置”的命名承诺不一致。
10. SSE 教程需要先解决“凭什么找到同一个 Run”才能谈 cursor：`Runtime.sse_stream()` 接受的是活的 `Run`，虽然本进程可经公开的 `runtime.runs.get(run_id)` 取得它，但没有一个公开的、由 `RunStore` 按 `run_id` 水合只读回放 Run 的门面。因此跨 worker/已结束 run 的重连主路径只能留在产品层，框架难以给出完整且安全的端点教程。
11. 默认 `WireCodec` 为实时 Delivery 注入 `cursor`，但回放 Delivery 不携带位置字段；同时 Run 结束也没有默认的“已回放至 cursor N”帧。客户端在只收到回放且连接立即结束时无法只凭标准 wire 持久化可靠游标，必须自行改 codec 或加产品帧。将游标作为每种 Delivery 的统一协议字段会让重连契约更完整。
12. `Runtime.recover()` 中重新使用旧 `run_id` 是正确恢复的关键，但 `Run` 构造同时调用 `RunStore.create_run()`；存储实现必须自行让同 id 创建保持日志与派发记录。这个隐含的幂等要求没有进入类型或方法命名，容易让新的持久化实现为了“创建”而覆盖正待恢复的证据。
