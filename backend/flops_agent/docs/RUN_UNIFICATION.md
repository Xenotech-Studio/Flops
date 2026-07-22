# 两套 Run 的统一 —— 决策表

写于 2026-07-22。生产的 `chat_stream` 走旧形态内核（`AgentLoop` + 钩子 + 产品自己的
`ChatV2Run`），新形态（`Runtime` → `Run` → `Runner`）已建好测过但没接进生产。
把生产迁过来，实质是**统一两套 run 生命周期**。

先把差异逐条定下来再动代码 —— 边改边发现的话，帧序一旦对不上，无从判断是哪一条错了。

---

## 1. 取消

**曾以为的差异（错的）**：内核靠外部推 `Runtime.stop()`，Flops 靠每步轮询 `cancel_check`。

**实际**：两者都是**协作式标志 + 检查点轮询**。`Run.stop()` 只置 `_stop_requested`，
执行方在下一个检查点读到后正常收尾（落库、发终止事件）——注释里写得很清楚：
「强杀会留下半截状态，那正是要避免的」。Flops 的 `cancel_check` 读的是
`is_conversation_cancelled(user_id, conversation_id)`。

**真正的差异是标志存在哪**：

| | 位置 | 能力 |
|---|---|---|
| 内核 | `Run._stop_requested`（进程内存） | 同进程内打断 |
| Flops | Redis 键（带 TTL） | **跨进程 + 跨重启**：多 worker 拓扑下 /cancel 可能落在别的进程（今天单 worker，属预留）；更要紧的是 **reload 窗口存活**——热重载间隙点的停，新进程续起的 run 依然看得到 |

（2026-07-23 勘误：旧文写"跨设备打断（手机上点停…）"是误导——loop 只在服务器上跑，
任何设备的停止都是打到同一服务器的 /cancel，设备维度与标志存哪无关。真·跨设备的
是**另一条独立通道**：/cancel 同时对执行端 WS 下发 `cancel_tool` 杀用户机器上的
在途子进程——那是「打断在途工具执行」，与本节的「打断步循环」分工互补。该通道
今天由产品在端点带外编排；内核化的正确形状是给 ToolExecutor seam 加可选 abort
通告（run.stop 传播到在途执行），WS 传输仍是产品的部署事实。）

**决策：内核保持内存标志，产品负责把 Redis 的意愿搬进来。**

理由：跨进程取消需要一个共享存储，而「用哪种共享存储」是宿主的事 —— 内核一旦规定
了它，就等于规定了部署形态。产品侧起一个轻量轮询把 Redis 标志转成 `run.stop()` 调用，
或在 `FlopsRunner` 的检查点里一并读 Redis，两种都行；前者更干净，因为它让「谁能打断」
这件事只有一个入口。

**不要做的**：给内核 `Run` 加一个 `cancel_check` 回调参数。那会让内核凭空知道
「打断意愿可能来自别处」这件宿主细节，而收益只是省掉产品侧十几行。

**2026-07-23 修订（用户定向）：上面这条也画保守了 —— 取消整套是运行监护的一部分，
应内核自带。** 与第 3 节修订同一逻辑：每个采用者都要手搓「跨进程打断 + 重启存活 +
传播到在途工具」，内核就退化成循环库。修订后的设计：

1. **打断意愿持久化进 RunStore 协议**：`request_stop(run_id)` /
   `stop_requested(run_id) -> bool`（或并进 run meta 字段）。跨进程与 reload
   窗口存活由 store 天然获得；Redis 键形态与 TTL 是产品 store 实现的部署事实。
2. **store → 内存的搬运上收内核**：`Runtime.start` 起 run 时自动起 watcher
   （即今天产品侧 cancel_bridge 的整个上收），poll store 意愿 → `run.stop()`。
   检查点仍逐 chunk 读**内存标志**（零成本、灵敏度不降）；打断入口仍只有
   `run.stop()` 一个 —— 原「不要加 cancel_check 回调」的判断保持成立，
   变的只是标志的权威源从进程内存升级为 store。
3. **传播到在途工具执行**：ToolExecutor 协议加可选 `abort(call, tctx)` /
   `abort_inflight(session_id)`；run 停止生效时内核通知 executor seam。产品实现
   = 对执行端 WS 下发 cancel_tool；/cancel 端点不再带外自己拼这一步。
4. **产品侧退役清单**：is_conversation_cancelled / get_conversation_cancel_key /
   cancel_bridge / FlopsRunner 的 cancel_check 注入 —— /cancel 端点收缩为
   「conversation → run 翻译 + runtime.stop(run_id)」。

**实施注意（golden 影响，动手前先想清楚）**：cancel_midstream 场景今天靠
「chunk 间设 Redis 键 → 下一 chunk 探测到」拿到确定性帧序；watcher 化后
store→内存有 tick 延迟，逐字节时序不再保证。对策：harness 的 __cancel__ 标记
改为直接 `run.stop()`（表达同一用户语义、保确定性），该场景 golden 有解释地
重录一次；生产路径的打断延迟特性 = watcher 间隔（可配，默认 0.5s）。

---

## 2. 游标

| | 谁发 | 形态 |
|---|---|---|
| 内核 | 服务端（`Delivery.cursor`） | 合并后日志的下标，`subscribe(from_cursor=N)` 续订 |
| Flops | 服务端（`replay_from`） | SSE 帧序号，前端断线重连回传 |

**决策：直接用内核游标，产品只做 HTTP 字段名的翻译。**

两者本就是同一个东西 —— 白皮书里那条「断线重连必须回传服务端发出的游标值，这一条
不写进契约第三方一定会踩」说的就是它。产品把 `replay_from` 映射成 `from_cursor` 即可。

**唯一要当心的**：内核游标是**合并后**日志的下标，实时事件与日志段数量不同（这正是
`Coalescer` 的作用）。Flops 现在的 `ChatV2StreamCoalescer` 已经在做合并，迁移时要让它
成为内核的 `Coalescer` 实现，而不是在它之外再合一次 —— 合两次的话游标会对不上，
表现为重连后重复或丢帧。

---

## 3. 跨进程恢复

Flops 有一套内核没有的东西：进程重启后接着跑。涉及

- Redis `active_chat_v2_run_id`（谁是这场对话当前的 run）
- keystash 续钥（加密对话的 K_conv 要跨进程传给新 worker）
- `internal_resume_run_id` 自调用（startup sweep 以旧 run_id 接管）
- shutdown 时 `mark_interrupted` + 唤醒所有订阅者

**决策：全部留在产品层，内核不碰。**

理由：这套东西的每一件都绑死在具体部署上 —— 用 Redis 还是别的、密钥怎么暂存、
重启由谁发起。内核该提供的是**让恢复成为可能的形状**（`Run` 有身份、日志可重放、
`RunPool.find` 能按会话找到在跑的那个），而不是恢复流程本身。

内核这三样都已具备。产品用它们拼出恢复流程即可。

**2026-07-22 修订（用户定向）：上面这条画保守了。** 服务式内核的本体就是运行
监护 —— 后台执行、优雅关停、打断标记、重启续跑、跨进程接流、半死检测；每个
采用者手搓一遍，内核就退化成循环库。修订后的边界：**编排机制进内核，部署事实
走协议注入**（与 Database 协议同构）。内核补四样：

1. ✅ `RunStore` 协议（`44d28a4`）—— ChatV2RunStore 形状升协议；Run 构造即
   create_run、emit 落段、finish 落标 + `_pre_sentinel_deliveries` seam；
   PersistingChatV2Coalescer 删除，KernelChatV2Run 只剩产品面；
2. ✅ `Runtime.shutdown()`（同 commit）—— `interrupt_for_shutdown` 打断不终结；
   with_overrides 派生共享基座 RunPool（**监护单池**）；server 清扫钩子已换；
3. ✅ 恢复编排非 HTTP 化（`3ba2457`，`f9f9714` 合回单函数）—— 恢复续跑/
   后台触发/挂起续起三处直接调 `chat_stream(http_request=None)`，假 Request
   构造器删除；传输层事实（path/client_ip/Authorization/device）None-guard
   取内部默认。内核形态的 `Runtime.recover()` 待产品 sweep 稳定后再上收
   （现 sweep = 枚举 store interrupted → keystash peek → chat_stream 直呼）；
4. 🔶 `runs.find`：内核池已是运行中 run 的权威源（`8d2c4f0`）；registry 彻底
   退役需 store 侧 "latest by conversation" 索引。

宿主只剩三样：OS/进程层（uvicorn/reload/信号接线）、密钥监护（keystash
flush/take，零知识密钥不进通用内核）、存储客户端供给。

---

## 4. 执行与订阅的关系

| | |
|---|---|
| 旧 | `AgentLoop.run()` 是异步生成器，**在调用者的 SSE 生成器里跑** |
| 新 | `Runtime.start()` 起后台任务，`run.subscribe()` 只读 |

**这条是迁移的实质。** 旧形态下订阅者断线 = 执行中断（生成器没人 next 了）；
新形态下执行在后台继续，订阅者来去自如。Flops 现在靠 `ChatV2Run` 的 buffer +
subscribers 自己实现了这个分离 —— 换句话说**产品已经把内核该做的事做了一遍**。

迁移后这部分产品代码整个消失。

---

## 迁移步骤

1. ✅ `FlopsRunner` 接上 13 个覆写点，原样委托给现有钩子（`bc4e60b`）
2. ✅ Flops 专用 run 实现搬出内核包（`46d3ba3`）
3. ✅ 产品实现内核的 `Database` 协议（`c46aaa3`，`conversation_system/flops_database.py`
   + store.py 细粒度写原语），`Runtime` 可装载 `Session`
4. ✅ `ChatV2StreamCoalescer` 即内核 `Coalescer`（`2d57fd0`，零改码 + 协议/游标回归钉）
5. ✅ 产品侧 Redis 取消轮询 → `run.stop()`（`5bf796a`，`cancel_bridge.py`）
6. ✅ `chat_stream` 换 `runtime.start()` + `run.subscribe(from_cursor=replay_from)`
   （`7ab9675`）—— 执行/投递由内核 Run 承载；过渡期管道 Runner 把
   generate_response 的序列化帧 emit 进 run（内层 AgentLoop 原样，第 8 步再换）；
   `KernelChatV2Run` + `PersistingChatV2Coalescer`（conversation_system/
   kernel_chatv2.py）补产品外围；内核 Runtime 新增 `run_class` 注入点
7. ✅ golden 11 场景逐帧一致 + 新旧 Run 四路逐字节对拍
   （`test_kernel_chatv2_run.py`：store 批次 / buffer=log / 实时流含游标 / 任意游标回放）
8. 钩子方法体逐条搬进 `FlopsRunner`，每搬一条验一次；管道 Runner 换真内核步循环
   （届时补齐：ToolCallReady 全前置时序、ToolGate 契约、llm_messages 双列表镜像、
   流式工具 sink、on_loop_end 先于 LoopFinished —— 这些是 Runner 基类循环与
   AgentLoop 的既知差异，换循环前逐条对齐）
9. 删掉 `_FlopsAgentHooks` / `_FlopsRunHooks` / `_build_chatv2_driver` / `ChatV2Run`
   —— 2026-07-22：钩子类已删、工厂已消亡（闭包全转正为方法）、emit 已翻转
   （`120fbef`：generate_response 消亡、管道壳消亡、FlopsRunner 由内核 drive()
   直驱、双点 golden 一致）；剩 `ChatV2Run` 类本体（已不在服务路径）与
   run_events 内层循环收敛。

第 3~5 步各自独立可验证；第 6 步是唯一不可分割的切换。

---

## 5. 请求级装配的消亡（设计，2026-07-23，未实施）

**症状**：伪代码里没有 `_chatv2_runner_factory`，更没有 34 个参数的
`_attach_kwargs`。终态应是构建期 `runtime.runner = FlopsRunner`（配类，一次），
请求期 `runtime.start(session, query)`（一行）。工厂与 attach 是重构途中
「先把闭包捕获显式化」的脚手架，现在到了拆脚手架的时候。

**34 个 attach 参数逐一归宿（五类）**：

| 类 | 参数 | 归宿 |
|---|---|---|
| A. 进程常量 | max_steps / sse_serialize / is_cancelled / session_log_* / (runner/coalescer/run_class/store/database) | **构建期 runtime 一次配好**。max_steps 是内核既有字段；sse_serialize、cancel_probe（`lambda session: is_conversation_cancelled(owner, sid)`，cancel_bridge 同形）、session_log_opener、server_version 走注入。`with_overrides` 退役 |
| B. 身份事实 | user_id / conversation_id / chat_run_id / messages / key / conversation | **内核实体已有**：session.owner_id / session.session_id / run.id / session.messages；conv redis key 由 ids 派生；`conversation ≡ session.meta` 是最深一刀（单列第 4 步） |
| C. 请求事实 | regenerate / continue_agent / resume_user_interaction / background_trigger / active_device_id / thinking_strength_request / request(body) | **ChatRequest 本来就承载**，整只传一次即可；client_ip / authorization 补进 ChatRequest（parse 时从传输层收） |
| D. 本轮衍生 | usage_stats_at_request_start / tts_synth / prelude_chunks / run_teardown / (primary_tok 死参) | **runner 自算**：usage 快照在 _generate_events 起步取（contribution 不改 usage_stats，值相同）；tts 懒建（ids+keys 齐备）；prelude 由 run.id + req.internal_resume + server_version 生成；teardown 由 ids + keystash + 迁入 conversation_system 的 _inflight_run_keys 自理 |
| E. 本轮横切 | request 整体 / timeline（六个 timing 参 + request_start_time 收敛为一个对象）/ stream_initial_title / inject_zwsp（贡献落位产物）/ keys | **一个小实体 `ChatTurnContext`** 经内核 start 透传；K_conv/K_agent 走内核 **既有** `runner.keys` 槽位 |

**内核改动（最小且正当）**：

    Runtime.start(session, query=None, *, run_id=None, keys=None, context=None)

- ``keys`` → ``runner.keys``（persist 已在用的槽位，只是今天没人从 start 喂）；
- ``context`` → ``runner.context``，内核**不解释**（与 Database 协议同款中立）。

**请求期终态**：

    session = runtime.load_session(cid, owner_id=user_id, keys=request_keys)
    …意图分派 + 会话实体操作（贡献落位）…
    run = runtime.start(session, query, run_id=…, keys=request_keys,
                        context=ChatTurnContext(request=_req, timeline=_tl,
                                                title=…, zwsp=…))
    return sse(run.subscribe(from_cursor=replay_from))

**实施四步（每步 golden 双点）**：

1. 常量上收：runtime 单例构建期配 runner=FlopsRunner / coalescer / max_steps；
   with_overrides 退役；四个进程服务走注入。工厂只剩 attach；
2. 内核 start 加 keys/context；定义 ChatTurnContext；attach_chat_request 消亡
   （runner 在 drive 前从 self.context / self.keys / self.session 自取）；
   工厂消亡；
3. 衍生自算入 runner；_inflight_run_keys 迁 conversation_system；
4. conversation ≡ session.meta 统一（风险最大，殿后）：端点 meta patch 与
   贡献操作全部改 session 词汇，conversation 复制视图消失。

**待用户拍板的三个点**：

1. title / zwsp 放 ChatTurnContext 还是并进 Query.metadata？倾向前者——Query
   语义纯守「贡献」，续写口径的投影细节不该混进去；
2. timeline 的 pre-start 打点（kconv_ready / load_done / flowdoc_save_done）
   发生在 start 之前 → timeline 必须在端点出生、经 context 交接。接受，
   还是砍掉 pre-start 打点让 runner 全责计时？
3. 第 4 步（conversation≡session.meta）动到所有 meta patch 读写方，
   是否确认殿后单独打。
