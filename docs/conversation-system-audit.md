# conversation_system 覆写必要性校对（临时工作文档）

逐个校对 `backend/agent/conversation_system/` 是否必要。处理完一项打勾；全部处理完本文删除。
当前 26 个文件（原 30，删去 5 个历史壳与 json_repair、新增 inbox；其中两个是空 `__init__.py`）。
行数复核于 2026-09-09 生产树 5b472ffb。

## 结论先行

- 一、框架契约的实现：5 个文件，约 950 行。产品对框架的合法覆写，都薄。
- 二、产品自己的会话语义：14 个文件，约 6,800 行。端点语义与产品功能，不是覆写，也不该进框架。
- 三、本该是框架机制：5 个文件，约 8,000 行。框架欠的通用能力，住在产品里。

真正膨胀的是第三组，不是覆写数量。

## 本轮期间框架侧的两次进展（改了这里的账）

- **执行端投递协议 + 重启步内续派归框架**（1e606d09）：`flops_runner` 的续派判定改调框架
  `resume_dispatch_plan`，两个 resume contextvar 与 `pending_tool_calls_key` 退役，派发前落库收成
  `before_dispatch` 覆写；`chatv2_state_impl` 反而长了 48 行，因为它现在还实现框架的派发登记协议
  （`record_dispatch` / `pending_dispatches` / `clear_dispatches`）。这是**第三组该有的形状**：
  产品只留 Redis 键与 TTL，机制在框架。照这个先例推第三组其余各项。
- **执行端基础工具包 + 分流归框架**（d2f0fdf0）：动的是 `agent/tools/`，本包不受影响。

## 一、框架契约的实现（保留）

- `flops_session.py`（79 行，外部引用 1）：Session 子类，标题文案、截断守卫、schema 锚。
- `flops_database.py`（194 行，引用 1）：Database 协议实现。
- `flops_memory.py`（134 行，引用 2）：Memory 协议实现 + FlopsAgent.persona。
- `kernel_chatv2.py`（134 行，引用 1）：Run 子类。from_redis 直写框架私有字段，待收敛。
- `chatv2_state_impl.py`（401 行，引用 3）：RunStore 的 Redis 实现，含派发登记三个可选方法（1e606d09 起）。

## 二、产品自己的会话语义（保留，个别待收敛）

- `store.py`（2345 行，引用 16）：Redis 根 key + 逐条消息存储，胖保存。与 data/ 的细粒度并存两套持久化，待收敛为一套。
- `data/hybrid_store.py`（762 行，引用 2）：Redis 缓存 + SQLite canonical。
- `data/message.py`（502 行）、`data/conversation.py`（418 行）、`data/compaction.py`（248 行）：三个 DAO，只被 hybrid_store 用。
- `session_ops.py`（392 行，引用 1）：一次 chat 请求的六种写行为。
- `request_intent.py`（356 行，引用 1）：请求意图解析与互斥校验。
- `regenerate_prep.py`（189 行，引用 1）：重答的历史改写。
- `request_keys.py`（212 行，引用 1）：每请求解包 K_conv / K_agent。
- `fork.py`（588 行，引用 1）：对话 fork。
- `history_export.py`（219 行，引用 2）：导出给 LLM / Admin 的历史形态。
- `title_agent.py`（210 行，引用 2）：起标题的迷你 agent，含触发判定与输入整形（5b472ffb 从 run_finalize 并入）。
- `interrupt_helpers.py`（303 行，引用 2）：四种挂起 kind 的决策翻译，即 resolve_interaction 的实现体。
- `inbox.py`（47 行，引用 1）：框架 `Inbox` 协议的产品实现（穿插队列 + 后台任务事件），server.py 装配时注入。

## 三、本该是框架机制（下沉候选）

- `compress.py`（~1660 行，引用 4）：机制部分（CJK token 估算、tool 分级软裁、压缩触发/切分点规划、质量门、
  摘要 prompt/transcript 构造）已下沉进框架 `flops_agent.engine.compaction`（2026-09-10）；余下只剩配置读取、
  模型窗口多级解析、总结 LLM 路由、Redis 持久化编排四类产品专属代码，对外签名不变。见「建议顺序」第 3 步。
- `message_normalize.py`（1042 行，引用 10）：消息归一、附件、视觉注入、引用标记。一半是通用 wire 投影，一半是 Flops 附件协议，要先拆。
  引用标记那部分（约 480 行）另有结论：kind 规格该由各工具包自己注册，Ref 实体与渲染器进框架，`text` / `file` / `url` 三种 kind 可整个进去。
- `task_events.py`（579 行，引用 3）：七个 isMeta 文案渲染器（浏览器下载 / 等待、微信消息、标题与访问授权结果、
  子 agent 完成、通用任务事件）约 330 行是纯产品内容，留下。**间隔点投递已归框架 Inbox**（5730e785，
  `inbox.FlopsInbox`）；余下待办只剩收束点那条 `_turn_end` 自己的 drain —— 那里「穿插优先于任务事件」是
  产品策略，先 poll 会抹掉优先级，要下沉得先让框架 Inbox 表达得了优先级。
- `flops_runner.py`（约 3320 行，引用 2）：**平行投影列表 llm_messages 已退役**、续派归框架、
  **on_chunk 三重累积器已退役**（2026-09-10，框架加 `Runner.stream_acc` 暴露活体
  `StreamAccumulator`，打断快照/静默救回改读它）、**胖持久化基本收完**（2026-09-10，8/10 处
  `_conversation_store.save`/`merge_meta` 改用框架细粒度 `sync_session`/`patch_meta`；两处挂起截断
  改用框架既有的 `Session.truncate_tool_calls_after` + `database.replace_message`）。剩余 2 处
  （turn-end 与 chat-entry 两条 task_event drain）未迁——task_event 可能插到最新用户消息之前而非
  纯尾部追加，`sync_session` 三态 diff 看不到这种中段插入，且这条重排序路径目前没有专门测试覆盖，
  需要先补测试再动；`ConversationStore` seam 因此还不能整个退役。
- `run_finalize.py`（约 130 行，引用 1）：`drop_kernel_appended_tail` 与 `land_final_assistant_message` 是
  三重累积器的补丁——**它们导致的重复维护已经解决**（产品层不再另起累积器），但这两个函数本身还没删：
  框架每步 `build_reply()` 是否已经正确落好尾轮、从而这里整个摘+落都是多余，还差一处边界没验证
  （末步走 `skip_llm` 且 text/reasoning 皆空时，`Runner.build_reply` 默认返回 `None` 不落轮，
  `FlopsRunner.build_reply` 目前无条件返回字典，两者是否等价未经检验）。`prepare_history_revision_sse_after_tool_step_save`
  是产品自己的 SSE 协议，与累积器无关，会一直留着。

## 建议顺序

1. ~~json_repair 进框架 dispatch；task_events 的通用部分接 Inbox seam。~~ 已完成
   （cd6028a1 参数解析与修复进 `tools/schema`、json_repair.py 删；5730e785 间隔点投递接 Inbox）。
2. ~~flops_runner 内部：先消 llm_messages 平行列表（build_request 现算投影）~~ 已完成：框架加
   `Runner.project_messages()` 覆写点（默认恒等，历史即 wire），产品覆写接 `build_llm_messages_with_context_projection`；
   十处镜像 append、步顶 wire 快照、续起重建（`_rebuild_wire_snapshot_after_resume`）一并退役，
   三处只读引用（敏感审核取最近上下文、静默救回自查工具痕迹）改指历史。
3. ~~compress.py 下沉~~ 已完成（2026-09-10）：`flops_agent.engine.compaction` 新增 `ProjectionConfig`
   （机械裁剪的计量/分级原语，投影与压缩判定共用同一套）+ `CompactionPolicy`（触发阈值算法、切分点规划、
   repair/rehome）+ `default_summarize`（默认总结 agent，接注入的 complete 回调）；压缩记录存储契约新增
   `flops_agent.seams.compaction_store.CompactionStore` 协议（尚未接产品适配器，Redis+SQLite 双写仍走
   `store.py`/`data/compaction.py` 原实现——这是 CompactionStore 协议目前唯一还没利用起来的部分）。
   新增 37 项对照测试补上这块此前零覆盖机制的第一批回归测试。
4. `on_chunk` 三重累积器 + 两套持久化收一套。
   - ~~累积器~~ 已完成（2026-09-10）：框架新增 `Runner.stream_acc`（活体 `StreamAccumulator`，
     `stream_llm` 每次尝试现赋值），产品退役自己手搓的 `assistant_message` / `reasoning_message_content` /
     `_accumulated_tool_calls` 三个平行字段，`_persist_cancel_snapshot` / `on_cancelled` /
     `absorb_reply_rescue` 改读 `stream_acc`（打断/救回场景需要"流还没走完时攒到哪了"的活体状态，
     框架已提交的 `assistant_text`/`reasoning_text` 只在流正常收尾后才有值）；`_finish_run` /
     `_assistant_with_reasoning` 正常收尾路径改读框架已提交的 `assistant_text`/`reasoning_text`。
     golden harness 字节级验证通过（含 cancel_midstream / continue_agent / regenerate_with_edit）。
   - ~~持久化收一套~~ 基本完成（2026-09-10）：实际点数比早先估的多——10 处而非 4 处。8 处已迁：
     5 处纯尾部追加（`_assemble_run_context` 的 send_queue_trigger 消费 / `before_dispatch` /
     `on_step_end` / `_persist_after_interrupt` 打断收尾四条路径 / `_turn_end` 穿插消费）直接套
     `sync_session`+`patch_meta`；3 处纯读刷新（`_prepare_step` / `prepare_dispatch` /
     `_stage_tool_slot`）改 `load_meta`；`stage_authorization_suspend` / `stage_safety_review`
     的挂起截断（改历史中段某条消息，`sync_session` 三态 diff 看不到）改用框架既有的
     `Session.truncate_tool_calls_after`（早就在那等着被接上，产品一直没用）+ `database.
     replace_message`。golden harness 字节级验证通过（含 ask_suspend / ask_suspend_then_resume）。
     **剩余 2 处**（`_drain_task_events_at_turn_end` 与 `task_events.drain_task_events_at_chat_entry`）：
     task_event 可能插到最新用户消息之前，`sync_session` 处理不了中段插入，需要
     `truncate_messages(keep=insert_idx)` + `append_messages` 组合，且这条重排序路径目前没有
     专门测试覆盖——**先补测试再动**，不要凭读代码直接改。`ConversationStore` seam 因此还不能
     整个退役（`set_conversation_store` / `_RedisConversationStore` / server.py 装配都还在用）。
   - `run_finalize.py` 两个函数是否能因累积器退役而整个删掉，还差一处边界没验证（见上「三、」的条目）。
5. `message_normalize.py` 拆分：一半通用 wire 投影下沉，一半 Flops 附件协议留产品。引用标记部分
   （~480 行）需要先定框架接口——kind 规格由各工具包自己注册，Ref 实体与渲染器进框架，
   `text`/`file`/`url` 三种内置 kind 整体下沉。有设计前置工作，先出接口形状再动手搬。
6. `task_events.py` 收尾：量最小，但卡在框架 Inbox 还不能表达"穿插优先于任务事件"这个优先级——
   先给 Inbox 补上优先级表达能力（可在第 4/5 步之间见缝插针），再把 `_turn_end` 自己的 drain 收进去。
