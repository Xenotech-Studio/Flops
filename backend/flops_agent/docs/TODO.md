# TODO — flops_agent 待办（唯一来源）

框架演进的全部待办收在这一份。别处（ARCHITECTURE §6、sample_product 的 `# GAP:`
标记）只指向这里，不复列 —— 关一个缺口只改这一处。

分三类：**框架新增能力**（框架还没有）、**产品→框架对齐**（产品自铸了框架该有
的东西）、**文档欠账**。末尾附「非缺口」清单（确认留产品层，记录以免误判复发）。

---

## 一、框架新增能力（框架尚缺）

### SSE 序列化 + 客户端 wire 契约　`[✅ 2026-07-24]`
已升级为**注入槽 + 官方标准版**（用户拍板）：`Runtime(wire=…)` 槽，默认
`WireCodec` —— 定位区别于 InMemoryDatabase 类"最简可跑参考"，标准版直接用于生产；
子类覆写 `event_to_wire` 换单类帧、注入整套自有 codec 换协议。框架调用点
`runtime.sse_stream(run)`（标准端点体一行接流 + cursor 注入）。`WIRE_TYPES` 词汇表
前后端共用，契约测试守"新增事件必登表"；字符串直通保证与 Flops 生产 wire 共存
（字节锁不动）。见 `tests/test_kernel_wire.py`、sample_product。


### 按会话取消便捷面　`[✅ 2026-07-23]`
`Runtime.stop_session(session_id, owner_id=…)` 已落地：进程内 find→stop、跨进程经
`RunStore.get_latest_run_id`（协议新增）+ `request_stop`。产品 /cancel 的强杀流程
（cancel 信号 + task.cancel + executor cancel_tool）是产品部署事实，保留。

### 按会话查活跃 run 便捷面　`[✅ 2026-07-23]`
`Runtime.active_run(session_id, owner_id=…)` 已落地（池优先 → RunStore latest+status
判活）；落盘副本框架化同日完成（`Session.active_run_field`，框架单一 owner：start
写 / 终态守卫清 / patch_meta 手术写，None=删字段）。产品遗留写者已退役：
`_chat_v2_write_active_run_meta` / `_chat_v2_clear_redis_active_run` 已删，unread 语义
与 inbox 广播迁至 `runtime.on_session_run_marked/cleared` 产品层钩子，sanitize / abort /
recovery 全部改调 `Runtime.clear_session_active_run`（reason 区分 stale/finished）。
见 `tests/test_kernel_active_run.py`。阻断语义（409）仍留产品（排队 vs 拒绝是策略）。


### 身份组装（`Agent.persona` / `Runner.build_system_prompt`）/ 多人设 `session.agent`　`[P1~P3 ✅ 2026-09-07；余 P4]`
形状见 ARCHITECTURE §2.5 Agent 与 §3.1 Runner。形状已定型：Agent 是纯提供者
（`persona()` / `recall()` 两个覆写点 + tools/model 数据），Runner 从 Agent 读并经
可覆写的 `build_system_prompt()` 组织 system、`build_request` 装配请求 —— Agent 不吃
request。Flops 已走通：`FlopsAgent.persona` 动态读 SOUL（SOUL 属记忆命名空间，无静态
instructions）、`FlopsRunner.build_system_prompt` 逐字节复现旧 prompts 拼法（golden 12/12
md5 同干净 HEAD）。原 P5（运行时事实）收进 P3：它只是 `build_system_prompt` 的输入。
**余 P4**：bound_agent 解析结果挂 `session.agent`（现从 session.meta 自取，功能等价）。


### 工具包机制归框架　`[✅ 2026-09-08]`
注册表成为 `Runtime` 持有的 `ToolRegistry`（包声明 `register_package` 正式 API、`requires` /
`hidden_when` 能力标签，默认实例保旧写法）；已开包与叠加包成为 `Session` 字段（框架写权 +
patch_meta 落盘 + 从历史重放）；开关包导航工具框架自带；`Runner.available_capabilities()` +
`Runner.visible_tools()` 取代产品的可见工具推导（180 组合逐字节同旧实现）；`Agent.tools` 删除；
扁平 `Runtime(tools=…)` 是登记进根包的语法糖，默认执行器走注册表。产品只剩：包声明与能力标签、
`flops_capabilities`（执行端 / 资源节点 / 模型视觉 → 标签）、`local_exec_command` 一处投影。

### 执行端投递协议 + 重启步内续派归框架　`[✅ 2026-09-09]`
`flops_agent.executor`：server ↔ 执行端消息词汇（`protocol`）与 server 侧投递中枢 `ExecutorLink`
（派发 / 等结果 / 终态按 task_id 去重 / 无人等待时暂存 / ack；`DispatchLedger` 协议承载跨进程的两张表）。
`RunStore` 加派发登记三个可选方法；`Runner` 派发前 `before_dispatch`（落库）+ `record_dispatches`，
续起首步 `resume_dispatch_plan` 接着派不问模型，登记经 `ToolContext.resume_of` 交执行器
（`ctx.record_dispatch()` 回写远端 task_id）。Flops：`_plan_step_bridges` 续派支、两个 resume
contextvar、server.py 的 dedup / park / pending_tool_calls 读写全部退役，`ws_executor` 与
`_send_run_tool_and_wait_stream` 收缩成 WS 接线（`agent/tools/executor_link.py` 的 Redis ledger）。
**余**：设备目录（报到 / 能力 / 在线）与路由决策（发给哪台）仍在产品 `executor_*.py` 与 `ws_executor`
鉴权段。

### 执行端基础工具包 + 分流归框架　`[✅ 2026-09-09]`
`flops_agent.tools.on_executor`：`/tools/on_executor` 分组包 + `/tools/on_executor/basic` 九个基础工具
（local_exec_command / list / search / read / write / edit files / task_list / stop / wait），名字与 schema 原样是
server 与执行端的契约，全部 `route=ROUTE_EXECUTOR` + 执行端自报能力标签。注册表加 `route_of` /
`is_executor_routed` / `domain_of`，dispatch 按登记时标注分流（没有 router 明确报错）；`ToolRouter.is_executor_routed`
降为产品层追加口。Flops：`tool_routing` 的执行端 / 资源节点名单退役改问注册表，tool_defs 里九个 schema 移出，
`transfer_skill_to_global` 首次正式登记。**余**：sample_product 的执行端示例仍是自定义 `run_command`，
未改成实现框架 basic 包的同名工具；`local_stat_file` 在产品名单里有名无 schema（历史遗留）。

### 人在回路归框架（`InteractionRequest` / `ANSWER` 续起）　`[✅ 2026-09-08]`
挂起与续起从产品 staging 收进框架（ARCHITECTURE §2.7）：工具 handler 返回
`InteractionRequest(kind, payload)` → 框架记标记、截尾（改动条单独重写）、发
`InteractionRequested` + `Suspended`；回应以 `Query(by=Contributor.ANSWER)` 起 run，首步
`Runner.apply_answer` 经 `resolve_interaction` 覆写点翻成工具结果注入（缺挂起调用补合成调用、
幂等、清标记、发 `InteractionResolved`）。`ask_user_question` 框架自带。Flops：选择题走框架路径
（`FlopsRunner.interaction_marker / on_interaction_requested / resolve_interaction`，四种 kind 的
翻译在 `interrupt_helpers.resolve_pending_interaction`）；子 agent 桥接的提问按产品策略原地阻塞
等答案。**余**：敏感确认 / 批量标题授权 / 对话访问授权三种挂起仍由产品 `after_execute` 返回
`Interaction.suspend`（各自发产品帧、自做截尾落库）—— 可改为 handler 返回 `InteractionRequest`
走同一条路，届时 `stage_authorization_suspend` / `stage_safety_review` 的挂起段退役。

### 会话挂起态的持久化承载　`[✅ 2026-07-23]`
`Session.suspended_field`（Flops 映射 `pending_user_interaction` 会话 meta 字段）已
照活跃标记抓药：挂起决策点 `Runtime.mark_session_suspended`（产品两处挂起 staging
改调）/ 任意 run 正常收束守卫清除（僵尸标记自愈内建，判据用 `suspend_marker` 直接
信号）/ 续起重入经 `Runtime.clear_session_suspended`。产品独立 Redis key 的过渡期只读回落
与双清垫片已于 2026-09-07 删除（TTL 窗口 07-30 过后）；全局 janitor 已退役（读时懒
自愈保留，含 msg_count 放弃判定 —— 那是产品策略）。

### 产品 loop 外壳吞掉框架终态　`[✅ 2026-07-23]`
外壳已透传 `super().loop()` 真实终态，framework `Run.finish` 按 `status.value` 如实落
store（挂起 run 记 "suspended"）；steward 蒸馏经核实有 `final_*` 双重门、行为零变化；
`active_run` 查询把 suspended 计为已结束，守卫清除仍算活（两方向刻意不同，见注释）。
框架挂起判据保留 `suspend_marker` 直接信号（防御性，不依赖产品层外壳诚实）。


### Session.truncate_before 语义　`[✅ 2026-07-24 裁定]`
现状（`truncate_after` + 就地替换保 id）批准为**有意设计**：前端引用不断链、加密
存储少写一条。两种做法都是框架词汇，`truncate_before` docstring 已记名两者的取舍
（"id 稳定性要不要保"），产品层自选。


### HistoryChanged 通知　`[✅ 2026-07-23]`
产品 history_revision 帧已改经框架 `notify_history_changed` 覆写下发（帧序/字节
不变）。粒度差异保留为策略：产品只广播「流式中不可见」的持久化修订（持久 seq），
框架默认的每步 revision 不适用产品 wire。


### chat 收尾落库切框架细粒度 persist　`[✅ 2026-07-24]`
`_finish_run` 已切：messages 走框架 `sync_session`（三形态只写差异，
`unchanged_prefix_len` 提示参数从收尾调用点消失 —— §3.3 验收达成）；meta 走
`Database.patch_meta` 手术合并写（排除存储自维护的 message_count/leaf_msg_id）。
两个前置已盘清并注释在调用点：patch 无删除语义（收尾不依赖删除传播）、拆两步
崩溃窗口与 run 内保存点同级。装载一致性断言 + 收尾耗时日志继续在线守护。
run 内其余保存点（entry/step/suspend）仍走胖 save 快路径，逐点退役随 Database
迁移推进。


### conversation ≡ session.meta 统一　`[✅ 2026-07-23~24]`
**别名状态全灭**（runner 57 处 + 端点 11 处 → 直读 session.meta，绑定赋值删除）+
**helper 形参词汇清扫完成**（session_ops / run_hooks / task_events / run_finalize /
interrupt_helpers / compress / regenerate_prep 共 90 处 conversation→meta，跨模块
kwarg 调用点同步；漏网的 regenerate_prep 失配已修并加 golden 场景）。仅剩只读 GET
端点的 payload 局部名 —— 那真是一份 conversation payload，名字是对的，不改。

---

### 存储税清扫余项（2026-07-24 审计后）　`[低中]`
四类全量读写调用点审计已收口十余处（meta-only 读 / patch 写 / prefix 声明 / 预序列化
下线程），余三件：
1. **热加载 boot 停摆 20~30s**（server.py 重量级 import + startup；LOOPLAG 实测）——
   拆 import / 延迟装配，独立战役；
2. **根 meta 体积**：attachments 已加 500 条护栏（sidecar 兜底），长期解是
   attachments/usage_runs 挪侧键（动 GET payload 组装，需前端对齐）；
3. `FlopsDatabase.load_messages` 窗口读全量物化 —— 生产暂无窗口调用方，出现时做
   SQLite LIMIT 下推，勿投机实现。

### 引擎面与策略面分离　`[✅ 2026-09-09 第一步]`
`handle_tool_call` 改吃 `ToolGate`（放行 / 改写 / 拒绝 / 挂起）、工具执行经 `_execute_streaming` 把 ``stream_sink``
增量转成 `ToolResultDelta`、`run_step` 对整批调用先发 `ToolCallReady` 再逐个执行、`consume_stream` 先消费再探测停止、
新增 `on_interaction_request` 拦截点 —— Flops 由此删掉了自己那份 `run_step` / `handle_tool_call` / `consume_stream` /
流式派发的副本（golden 逐帧不变）。**余**：Runner 仍是 50 余个公开方法的一整类，「不该覆写的引擎」（drive / loop /
run_step / stream_llm / rescue / persist）与「策略钩子」没有形式上的区分；`should_continue` 仍返回 bool（`TurnDecision`
无人消费，可删）；`after_execute` / `after_tool` / `on_tool_result` 三个工具后置钩子的边界只靠文档。

### 评审台账（2026-09-09，按收益排序，未做）　`[待办]`
1. 给 ToolCall / StreamChunk / ToolResult / RunMeta 定类型协议，替换 runner / execution / runtime 里的 `Any`（约 400 处的根因是这四个形状没有类型）；`AgentEvent` 联合补上 `InteractionRequested` / `InteractionResolved`。
2. `RunStore` 拆成必选核心 + 可选能力协议（stop 信号 / 恢复 / 覆写段），去掉对 store 方法的 `getattr` 探测；`create_run` 对已存在 run 幂等且不重置 `resume_count`（否则续跑的毒丸 run 永远熔断不了）。
3. keys 成为唯一密钥通道：`_patch_session_meta` / 守卫清除的 `load_meta` / `save_session_sync` 都带 keys；`crypto_context` / `keystash` / `sse_crypto` 是部署事实，迁出框架。`Agent.schedule_remember` 与 `recover` 用 `create_task` 起的任务拿不到 contextvar 里的密钥，是结构性的。
4. 持久化按契约非阻塞：`Run.emit` 每个事件同步 `store.append_chunks`、`Runtime.start` 同步 `patch_meta`、收束时同步 `load_meta`，都在事件循环上；要么协议改 async，要么框架统一 to_thread 并按步批量落 store。
5. `Runtime.shutdown` 只置 interrupted 不取消：驱动任务随后正常跑完仍按 interrupted 落 store，下次 recover 会再跑一遍；`with_overrides` 只复制 11 项（丢 inbox / agent / wire / rescue / retry / 钩子）；`Runtime.start` 不阻止同会话并发 run，`RunPool.add` 静默覆盖索引。
6. `consume_stream` 被打断时不 `aclose()` 流；流中途重试后半截 `TextDelta` 已进 log，重连回放会拿到重复正文。
7. 用户 / 模型面文案外置为可注入对象、默认英文（静默救回 prefill 与 nudge、dispatch 错误、开关包消息、导航与 ask_user 工具定义、inspector 兜底）。
8. `Session` 硬编码产品消息形状（`isMeta`、工具名 `open_tool_packages`、`_msg_id`）；`Session.agent` 是未声明的幽灵属性；`ToolContext.session` / `runtime` 是 `Any`；`LoopFinished.send_queue_pending` 是 Flops 待发队列。
9. `Session.append` 每次 O(n) 重数用户回合；`handle_tool_call` 的 ok 只看 `error` 键而 dispatch 约定是 `success=False`。
10. 补测试：`Runtime.recover` 全流程与熔断、shutdown 后正常完成的终态、重试后 log 重复、同会话并发 start、`with_overrides` 全量、`before_tool` 拒绝路径、ToolRouter；把 `test_kernel_chatv2_run` 这类产品测试移出「框架测试」命名。

## 三、文档欠账

### 标准恢复配方　`[✅ 2026-07-24]`
`docs/RECOVERY.md` 已交付：框架已做的（枚举/断路器/调度/关停位）、产品层两钩子的
标准形态（resume 自调用 + internal_resume 语义 + 密钥监护配方 + resume_failed
终态纪律；on_gave_up 一行框架清标）、启动顺序与"测试进程勿跑真 recover"的坑。

---

## 附：非缺口（确认产品层，勿框架化）

写示例照出、但**边界正确、不该框架化**的，记下来防后人误判：

- **贡献分派层**：把 HTTP 请求翻成哪种意图（新消息/重答/继续/续跑…）是产品协议。
  会话实体操作（`truncate_after` / `rewind_to_user_turn` / 标题自动命名）已是框架
  词汇，但「翻成哪种意图」留产品。
- **恢复重起跑的部署事实**：密钥来源、session 重建、以什么方式重新起跑，全在
  `Runtime.recover` 的产品层钩子里，正确。

（判据始终是：**第三方做一个不是 Flops 的 agent 会不会也需要它？** 会才进框架。）
