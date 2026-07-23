# 缺口清单 —— 写示例产品照出的「本该内核提供，但还没有」

方法：写一个走全内核面的最小三层产品（server / local_executor / frontend），把
每一处「产品被迫手写机制」记下来。区别于「部署事实」（那些**应该**留给产品：用哪个
库、密钥从哪来、WS 怎么连）——这里只收**机制性**的缺口。

结论：**内核抽象整体是够的**——三个文件里产品写的绝大多数是事实（seam 实现、
Runner 覆写、工具目录），不是机制。剩下的缺口集中在**边界翻译**（内核对象 ↔ wire）
和几个**便捷面**。逐条如下。

---

## 确认的缺口（机制性，值得内核化）

### GAP-1 · SSE 序列化（server.py `_sse`）
内核事件是 Python 对象；「怎么变成 wire 字节」没有内核默认实现，每个采用者自写一遍
（Flops 的 `_sse_serialize` 上百行）。且事件类型名→wire type 的映射也各自定义，
于是 frontend 必须私下知道这套约定（见 GAP-5，同一枚硬币两面）。

**候选**：内核给一个默认 JSON 序列化器 + 规范的 wire type 表（`AgentEvent` →
`{type, ...}`），产品只覆写要改的字段。白皮书里这一条本就记为欠账。

### GAP-3 · 按会话取消（server.py `handle_cancel`）
内核只有 `run.stop()`（按 run 打断）。「这场对话当前的 run 是哪个」要产品自己
`runtime.runs.find(session_id)` 再 stop；跨进程时还要产品自己把 session→run 映射
（store latest 索引）后写 `store.request_stop`。没有 `runtime.stop_session(session_id)`
这样的便捷面把这两步收掉。

**候选**：`Runtime.stop_session(session_id)` —— 进程内 find→stop、找不到则经 store
写意愿，一个入口。

### GAP-5 · 客户端 wire 契约（frontend.html）
frontend 看到的是字节，wire 格式全由产品定义（GAP-1 的镜像）。于是每个采用者的
前端都要重新对齐一套「事件 type 表 + 断线重连回传哪个游标字段」。内核没有一份
规范的客户端契约文档或类型定义。

**候选**：内核发布一份 wire schema（事件 type 表 + 重连字段名约定），前后端共用；
配 GAP-1 的默认序列化器，前端就有稳定契约可依赖。

---

## 观察到、但**不应**内核化（记录以免复发误判）

### GAP-2 · 贡献分派层（server.py `handle_chat_request` 注释）
真实产品的聊天入口有「意图分派」（新消息/重答/继续/续跑…，Flops 六种写行为）。
最小示例只有新消息 → 一个 `Query` 就够。这层的**会话实体操作**（截断/续写/命名）
已经是内核词汇（`session.truncate_after` / `rewind_to_user_turn` / 标题自动命名），
但「把 HTTP 请求翻成哪种意图」是产品协议，不该内核化。**结论：边界正确。**

### GAP-4 · 恢复重起跑配方（server.py `on_startup`）
`Runtime.recover` 把枚举/断路器/调度都做了；「怎么重新起这个 run」（密钥来源、
session 重建）是部署事实，留在产品钩子里正确。但值得有一份**标准恢复配方**文档，
否则每个采用者从零推。**结论：不是代码缺口，是文档欠账。**

---

## 没有缺口的面（内核抽象够用的证据）

- **执行/订阅分离**：`runtime.start` + `run.subscribe(from_cursor)`——聊天端点无循环，
  断线重连一行游标搞定。
- **持久化**：`RunStore` / `Database` 协议——server 的 InMemory* 实现就几十行，
  换 Redis 只换实现不改机制。
- **打断传播到在途工具**：`Run.on_stop` → executor 适配器 → local_executor 的
  `cancel_tool`——三层链路各司其职，`ToolExecutor` seam + `stream_sink` 足够薄
  （local_executor.py 通篇是传输事实、纯 stdlib，不 import flops_agent —— 零机制）。
- **人设/记忆**：`Agent` + `Memory` 协议——NotebookMemory 十行，recall/remember
  的时机由内核规定，存储由产品定。
- **工具流式**：`ctx.stream_sink(delta)` → `ToolResultDelta`——增量出口清晰。

---

## 待办映射

- GAP-1 + GAP-5 是同一战役：内核默认 wire 序列化 + 契约表。优先级最高（每个采用者
  都要重写、且前后端要对齐）。
- GAP-3 是小刀：一个 `Runtime.stop_session` 便捷面。
- GAP-4 是文档任务：写「标准恢复配方」。
- 与 RUN_UNIFICATION 的 B 类审计不重叠——那些是「产品自铸了内核已有的东西」，
  这些是「内核还没有的东西」。两份台账互补。
