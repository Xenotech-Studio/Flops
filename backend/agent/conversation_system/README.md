# conversation_system —— 会话与 run

Flops 对框架的实现：`flops_runner.py`（Runner 覆写：开场、每步准备、system 组织、工具派发、挂起 / 续起、收尾）、
`flops_session.py`（Session）、`flops_database.py`（Database）、`flops_memory.py`（Memory / Agent）。
会话操作（`session_ops.py` `regenerate_prep.py` `request_intent.py` `request_keys.py` `fork.py`）、上下文压缩（`compress.py`）、
消息投影（`message_normalize.py`）、run 的 Redis 持久化与框架承载（`chatv2_state_impl.py` `kernel_chatv2.py`）、
后台任务事件（`task_events.py`）、挂起交互的决策翻译（`interrupt_helpers.py`）、起标题（`title_agent.py`）。
`data/`：会话 / 消息 / 压缩摘要的 SQLite canonical + Redis 缓存（`hybrid_store.py`）。

依赖：框架、infra、agent.llm_system / memory / identity / usage / tools、subsystems.push_system / presence / resource_node。
一次请求的完整路径见 `docs/CHAT-REQUEST-WALKTHROUGH.md`。

## 已知欠账（2026-09-09 评审）

- 已完成（2026-09-09）：平行投影列表 `llm_messages` 已退役；投影改为框架 `project_messages` 覆写点每步现算
  （`build_llm_messages_with_context_projection`），十处镜像 append、步顶 wire 快照与续起重建一并消失。
- 已完成（2026-09-10）：`compress.py` 的机制部分（读时投影分级裁剪 + 压缩触发/切分点规划 + 质量门 +
  摘要 prompt/transcript 构造）下沉进框架 `flops_agent.engine.compaction`（`ProjectionConfig` /
  `CompactionPolicy` / `default_summarize`），`compress.py` 从 2789 行收窄到约 1660 行，只剩配置读取、
  模型窗口多级解析、总结 LLM 路由、Redis 持久化编排四类产品专属代码；对外公开函数签名不变。新增
  `flops_agent.seams.compaction_store.CompactionStore` 协议（压缩记录的存储契约，尚未接产品适配器，
  Redis+SQLite 双写仍走 `store.py`/`data/compaction.py` 原实现）。见 `tests/test_compaction_framework_parity.py`。
- 已完成（2026-09-10）：`on_chunk` 平行累积器（`assistant_message`/`reasoning_message_content`/
  `_accumulated_tool_calls`，与框架 `StreamAccumulator` 重复维护同一份 chunk 流）已退役。框架新增
  `Runner.stream_acc`（活体累积器，`stream_llm` 每次尝试现赋值）；打断快照/静默救回改读它，正常
  收尾改读框架已提交的 `assistant_text`/`reasoning_text`。golden harness 字节级验证通过。
- 已完成（2026-09-10）：胖 `_conversation_store.save`/`merge_meta` 迁到框架细粒度 `persist`
  （`sync_session` + `patch_meta`）——`_assemble_run_context`（send_queue_trigger）/
  `before_dispatch` / `on_step_end` / `_persist_after_interrupt`（打断收尾四条路径）/ `_turn_end`
  （穿插消费）五处纯尾部追加场景直接套 `sync_session`；`_prepare_step` / `prepare_dispatch` /
  `_stage_tool_slot` 三处纯读刷新改 `load_meta`；`stage_authorization_suspend` / `stage_safety_review`
  的挂起截断（改的是历史中段某条消息，`sync_session` 的"变长/变短/等长换尾"三态 diff 看不到中段
  原地改）改用框架既有的 `Session.truncate_tool_calls_after` + 显式 `database.replace_message`。
  golden harness（含 `ask_suspend`/`ask_suspend_then_resume`）字节级验证通过。**剩余两处未迁移**
  （`_drain_task_events_at_turn_end` 与 `task_events.drain_task_events_at_chat_entry`）：task_event
  可能插到"最新一条真实用户消息"之前而不是纯 append，`sync_session` 的三态 diff 同样看不到这种
  中段插入，需要 `truncate_messages(keep=insert_idx)` + `append_messages` 组合，且这条路径目前没有
  专门的测试覆盖——留给下一步，做之前先补测试。`ConversationStore` seam（`set_conversation_store`
  等）因此还不能整个退役。
- `FlopsRunner` 上 120 余个实例属性，应拆成请求事实（直接读 `self.context`）、每步状态、每槽状态三个对象；交互 staging
  的结论改为返回值而非 `self.safety_*` 标志。
- 收束点的任务事件仍走 `_turn_end` 自己的 drain（那里「穿插优先于任务事件」是产品策略，先 poll 会抹掉优先级）；
  间隔点两类输入已归框架 `Inbox`（`inbox.FlopsInbox`）。
