# 2. 核心概念：为什么需要 Run、Session、Runner 和 Runtime

一个“把 prompt 发给模型”的程序通常只有输入和输出。但服务中的 agent 有两条彼此独立的生命线：**工作有没有继续做**，以及**某个客户端是否正在观看**。把二者混成一个生成器时，页面断开会杀死工作，刷新后也没有可靠的接续点。

`flops_agent` 将它们拆开：Runner 驱动工作，Run 允许任意客户端观察工作。

```text
请求 → Query ─┐
已存历史 → Session ─┼→ Runner（这一轮的步骤机器）→ Run（事件与状态）→ 订阅者 / SSE
身份与记忆 → Agent ─┘                 │
                                      Database / RunStore
                    Runtime 在启动时把上述部件装配起来
```

## 六个需要先记住的名词

`Runtime` 是长生命周期的装配对象。它知道模型客户端、工具、数据库、执行器和 Runner 类，但不保存某个用户本轮的临时状态。

`Session` 是一场对话的历史与元数据。它可以被加载、保存、截断或继续；“重新生成”不是特殊 flag，而是先调整 Session，再以空 `Query` 继续。

`Query` 是这次对话**新增的贡献**。`Query.text("...")` 是用户消息；`Query.answer(...)` 是对挂起问题的回答；`Query.event(...)` 是外部系统触发的推进。没有新贡献时传 `None`，由现有会话状态决定是续写还是重答。

`Run` 是一轮正在进行的工作的把手。它有 `id`、状态、事件日志和 `stop()`；它不是“等待被迭代的生成器”。Runner 在后台任务中推进它，订阅者可以迟到、离开或并存。

`Runner` 是每一轮新建的状态机。默认 Runner 能调用 LLM、装配工具调用、执行工具、写回历史并结束；产品层只有需要策略时才继承它。

`Agent` 表示“这个助手是谁”：人设、模型偏好和记忆。它不同于 `Runtime`：同一套数据库、模型客户端和执行器可以服务多个不同的 Agent。`Event` 则是框架对外说话的类型化词汇；下一篇会用到它。

它们的生命周期不同，这正是它们拆成不同对象的理由：

| 对象 | 通常活多久 | 不该放进去的东西 |
|---|---|---|
| `Runtime` | 一个进程 / 一个应用实例 | 某位用户本轮的输入、临时 UI 状态 |
| `Agent` | 一个人设的配置存续期 | 数据库连接、某场对话的可变历史 |
| `Session` | 可跨请求、跨进程保存 | 后台 task、HTTP 连接 |
| `Query` | 一次入口调用 | 整段既有历史、重连游标 |
| `Run` / `Runner` | 一轮执行 | 作为下一轮的长期真相 |

当前一个 `Runtime` 在构造时接收一个 `agent`；如果产品要按请求选择人设，必须让产品层先选好 Agent，再显式用 `runtime.with_overrides(agent=chosen_agent)` 派生运行时，或为该人设装配 Runtime。不要把“当前 Agent”塞进全局变量或 Session 的临时字段。这个按请求选择入口还不够直接，设计观察中有记录。

## 最小的服务端生命周期

```python
session = await runtime.load_session("conv-42", owner_id="u-7")
run = runtime.start(session, Query.text("查一下上海天气"))

# HTTP/SSE 层：观察，而非驱动执行
async for delivery in run.subscribe():
    send_to_client(delivery)
```

`start()` 创建后台任务后立即返回。即使没有调用 `subscribe()`，Runner 也会完成模型和工具工作；即使这个订阅者断开，另一个订阅者仍可接入同一个 `Run`。

`Query` 只表示这次**新增**的内容。常见入口因此很少：

```python
runtime.start(session, Query.text("新的问题"))   # 用户说话
runtime.start(session, Query.answer({"approved": True}))  # 回答一个已挂起的交互
runtime.start(session, Query.event({"kind": "job_finished"}))  # 外部系统事件
runtime.start(session)  # 不加新内容：基于现有历史续写或重新生成
```

最后一种不是漏传参数。重新生成先修改 `Session`（例如截掉旧回答），再以空 Query 启动；框架从历史形状决定怎样落位，避免 `regenerate=True` 之类会和真实历史脱节的标志位。

## 一轮是如何前进的

默认 Runner 每一步大致做四件事：

1. 根据 Session、Query、Agent 和可见工具构建一次 LLM 请求；
2. 消费模型 chunk，立刻发出 `TextDelta`、工具调用增量等事件；
3. 将完整文本或工具调用写进会话；有工具时通过执行器运行，并把结果写回；
4. 没有后续工作就发出 `LoopFinished`，否则进入下一步再让模型查看工具结果。

所以“模型调用”只是一步；一轮 Run 可以有多个模型步骤和多个工具调用。

## 谁拥有哪一层

框架拥有通用的生命周期：Run 的后台推进和订阅、事件、会话写入、取消检查点、挂起、恢复编排、重连日志和标准 SSE。产品层注入部署事实：模型供应商、数据库实现、远程执行器、认证、HTTP 路由、工具文案与安全规则。

一个实用判断：若第三方做一个非 Flops agent 也需要“浏览器断开后工具仍继续”，这是框架能力；若它需要“Flops 的成员权限如何判”，这是产品层策略。

现在我们有了 Run。下一篇说明如何把它安全地送到浏览器。

下一篇：[流式输出与 SSE](03-streaming-and-sse.md)。
