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
- 持久化仍有两套：框架 `persist` / `persist_message`（细粒度）与 `_conversation_store.save` / `merge_meta`（胖保存，
  `on_step_end` / `prepare_dispatch` / `stage_*` / `_finish_run`）。应全走框架细粒度，退役 `ConversationStore` seam。
- `on_chunk` 自己再累积一份正文 / 思考 / tool_call 分片（与框架 `StreamAccumulator` 重复），`_finish_run` 因此要
  `drop_kernel_appended_tail` 再重落位；应只留 TTS 喂流与计时打点，正文取框架累积器。
- `FlopsRunner` 上 120 余个实例属性，应拆成请求事实（直接读 `self.context`）、每步状态、每槽状态三个对象；交互 staging
  的结论改为返回值而非 `self.safety_*` 标志。
- 模块级 `set_*` 注入槽应改为 `runtime` 属性；`stage_authorization_suspend` / `stage_safety_review` 的截尾段应调
  `session.truncate_tool_calls_after`。
- 收束点的任务事件仍走 `_turn_end` 自己的 drain（那里「穿插优先于任务事件」是产品策略，先 poll 会抹掉优先级）；
  间隔点两类输入已归框架 `Inbox`（`inbox.FlopsInbox`）。
