# Run 统一 —— 边界记录

2026-07-22 以「迁移决策表」起笔；两日内迁移全部完成，其间四条初始决策有两条被
用户定向推翻（§1 取消、§3 恢复——都朝「编排进内核」方向改）。为免正文陈述被
推翻的旧决策误导读者，2026-07-23 改写为**终态边界记录**：现行边界写在正文，
历史决策与迁移步骤看本文件的 git 历史。

---

## 现行边界（内核拥有 vs 宿主注入）

**总原则（用户定向，两次修订收敛出的）**：服务式内核的本体就是运行监护 ——
后台执行、优雅关停、打断、重启续跑、跨进程接流。**编排机制进内核，部署事实
走协议注入**（与 Database 协议同构）。

### 内核拥有

- **执行与投递分离**：`Runtime.start()` 起后台任务驱动 Runner；`run.subscribe(
  from_cursor)` 只读订阅，订阅者来去自如。产品 `replay_from` 就是内核游标的
  HTTP 字段名直译；合并单点在 Coalescer（`ChatV2StreamCoalescer` 即内核实现，
  绝不能在它之外再合一次——游标会错位）。
- **持久化**：`RunStore` 协议——Run 构造即 create_run、emit 落段、finish 落标；
  latest 索引承载「run_id 为空的回放定位」（进程 registry 已退役：运行中问
  内核池，回放问 store + from_redis 只读重建）。
- **打断**：入口唯一 `run.stop()`（幂等）。跨进程/跨重启意愿在 store
  （`request_stop`/`stop_requested` 协议成员）；`Runtime.start` 自动起 stop
  watcher 把 store 意愿搬成内存标志；检查点逐 chunk 读内存标志（零 IO）。
  `Run.on_stop` 监听器把打断当场传播给**在途**外部执行（检查点只能停在边界，
  正在跑的长工具需要有人当场喊停）。
- **关停与恢复**：`Runtime.shutdown()`（interrupt 打断不终结，订阅者全被唤醒）；
  `Runtime.recover(resume, on_gave_up)`（枚举待恢复 run / 孤儿清理 /
  mark_resuming 断路器熔断毒丸 run / 后台调度宿主钩子）。

### 宿主注入（部署事实）

- OS/进程层：uvicorn / reload / 信号接线；
- 密钥监护：keystash flush/take（零知识密钥不进通用内核）、每请求 K_conv/K_agent
  解包与 contextvar 透传；
- 存储客户端供给：Redis/SQLite 的 store 与 database 实现（取消意愿按会话存、
  TTL 口径都是 store 实现里的部署事实）；
- 在途工具喊停的传输：对执行端 WS 下发 `cancel_tool`（经
  `set_executor_inflight_cancel` 注入，Run.on_stop 触发）；
- 恢复重起跑：`_chatv2_self_call_resume`（endpoint 自调用含 keystash 取钥）与
  熔断清 `active_chat_v2_run_id` 指针，作为 `Runtime.recover` 的两个钩子。

### 已知的设计-实施偏差（有意保留）

- `/cancel` 端点仍**直接**下发 executor cancel_tool（覆盖无活跃 run 的后台任务
  场景；与 on_stop 监听的双发幂等）；
- `conversation_cancel_key` 未删除——它是产品 store stop 语义的存储事实，
  且新 run 起跑时端点清键的既有行为沿用；
- `run_events` 仍是 `loop()` 内的 pull 生成器（三层生成器链）。emit-native
  收敛是可选收尾，不是欠账。

---

## 请求级装配的消亡（2026-07-23 设计并实施完毕；第 4 步殿后）

**症状**：伪代码里没有 `_chatv2_runner_factory`，更没有 `_attach_kwargs`。
终态应是构建期 `runtime.runner = FlopsRunner`（配类，一次），请求期
`runtime.start(session, query)`（一行）。工厂与 attach 是重构途中「先把闭包
捕获显式化」的脚手架，现在到了拆脚手架的时候。

**attach 参数归宿（五类；取消相关参数已随 §打断 内核化先行退役）**：

| 类 | 参数 | 归宿 |
|---|---|---|
| A. 进程常量 | max_steps / sse_serialize / session_log_* | **构建期 runtime 一次配好**。max_steps 是内核既有字段；sse_serialize、session_log_opener、server_version 走注入。`with_overrides` 退役（coalescer/runner 本就不是每请求变的） |
| B. 身份事实 | user_id / conversation_id / chat_run_id / messages / key / conversation | **内核实体已有**：session.owner_id / session.session_id / run.id / session.messages；conv redis key 由 ids 派生；`conversation ≡ session.meta` 是最深一刀（第 4 步殿后） |
| C. 请求事实 | regenerate / continue_agent / resume_user_interaction / background_trigger / active_device_id / thinking_strength_request / request(body) | **ChatRequest 本来就承载**，整只传一次；client_ip / authorization 补进 ChatRequest（parse 时从传输层收） |
| D. 本轮衍生 | usage_stats_at_request_start / tts_synth / prelude_chunks / run_teardown | **runner 自算**：usage 快照起步取；tts 懒建（ids+keys 齐备）；prelude 由 run.id + req.internal_resume + server_version 生成；teardown 由 ids + keystash + 迁入 conversation_system 的 _inflight_run_keys 自理 |
| E. 本轮横切 | request 整体 / keys | `context` **就是 ChatRequest**（无需 ChatTurnContext dataclass）；K_conv/K_agent 走内核既有 `runner.keys` 槽位。~~stream_initial_title / inject_zwsp~~ 已消亡（标题内核化 + zwsp 自推导，`a5db4fa`）；~~timeline~~ 已内部化（Runner 内出生，`1fbfc73`） |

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

1. ✅ 常量上收（`c7e5cf4`）：runtime 构建期配 runner=FlopsRunner / coalescer /
   max_steps；with_overrides 退役；sse_serializer（lambda 晚绑定保 harness tee）
   / server_version / active_run_cleaner / session_log_opener 四注入；
2. ✅ 内核 start(keys/context)（`cc12541`）+ attach/工厂消亡（`c7e5cf4`）：
   context 就是 ChatRequest，Runner drive 时 _bind_request_facts 自取自算；
3. ✅ 衍生自算（同 `c7e5cf4`）：TTS 懒建 / prelude 帧 / teardown / usage 快照 /
   会话日志 / 计时器全入 Runner；inflight_run_keys 迁 flops_runner；
   conversation ≡ session.meta 先导别名（端点不再复制 meta）；
4. 🔶 conversation 名字彻底消灭（风险最大，殿后，用户已确认）：端点 meta patch
   与会话操作全部改 session 词汇。

**待用户拍板的点**（第 1、2 点已消解：title 内核化 + zwsp 自推导 `a5db4fa`；
计时器 Runner 内部化、pre-start 打点砍掉 `1fbfc73`——context 因此就是
ChatRequest 本身）：

3. 第 4 步（conversation≡session.meta）动到所有 meta patch 读写方，
   是否确认殿后单独打。

---

## 内核-产品对齐审计（2026-07-23）

普查「内核有架构、产品仍自铸」。两类：

### A. 纯死架构（已清，2026-07-23）

| 项 | 事实 | 处置 |
|---|---|---|
| product_hooks 委托机制 | `runtime.product_hooks` 无人设置 → `self.hooks` 产线恒 None：FlopsRunner 14 个委托覆写、`_HookContext`、`_to_step_plan`、hooks.py 的 `AgentHooks`/`NoOpHooks` 基类全为第 8 步迁移脚手架残骸 | ✅ 删除（hooks.py 的数据类型 ToolGate/StepPlan/InteractionPlan/TurnDecision 是 run_events 活契约，保留） |
| AgentLoop（loop.py 主体） | 生产走 run_events 移植版、steward 走 Runner 基循环、runtime.ask 走 start；唯一消费者是内核级 test_golden_frames | ✅ 删除（含 `_hook`；`_StreamAccumulator` 等五个共用件保留；test_golden_frames 随葬——生产由 server 双点 golden + steward 基准护航） |
| flops_agent/auth/ | 空目录 | ✅ 删除 |

### B. 内核有一等概念、产品仍自铸（对齐候选）

| # | 项 | 现状 | 状态 |
|---|---|---|---|
| B1 | `runtime.llm` 被 chat 旁路 | run_events 显式收 llm 参数，构建期 runtime.llm 空置（steward 已走 runtime.llm） | 待做（小刀） |
| B2 | `Session.ends_with_open_reply` | continue 尾部形态判定与 zwsp 推导手写 tail-walk | 待做（小刀） |
| B3 | interaction.py 与 hooks.py 双词汇 | `Interaction`/`StepPlan`（内核循环用）vs `InteractionPlan`/`StepPlan`（run_events 用）两套并存 | 待做（A1 清完后合并） |
| B4 | `Session.truncate_before` | 编辑后重答走 truncate_after+就地替换（保原消息 id）而非内核 truncate_before（换新消息）——语义差异可能有意 | **待用户裁定** |
| B5 | `Agent.compose_request`/`recall`/`tools`/`model` + `session.agent` | 人设与记忆注入由 prompts.py 手拼；FlopsMemory.recall 返空；多人设未挂 session.agent | 待做（大仗，先设计） |
| B6 | `notify_history_changed`/`HistoryChanged` | 产品 history_revision 帧自发，内核通知机制未用 | 记录 |

正常不算账：`Runtime.ask`/`model`/`completion_kwargs`（DX 面）；`ConversationStore`/
`LLMStreamClient`/tools 注册协议（产品实现在用）；crypto（shim 在用）。
