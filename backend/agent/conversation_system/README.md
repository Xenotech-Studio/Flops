# conversation_system —— 会话与 run

Flops 对框架的实现：`flops_runner.py`（Runner 覆写：开场、每步准备、system 组织、工具派发、挂起 / 续起、收尾）、
`flops_session.py`（Session）、`flops_database.py`（Database）、`flops_memory.py`（Memory / Agent）。
会话操作（`session_ops.py` `regenerate_prep.py` `request_intent.py` `request_keys.py` `fork.py`）、上下文压缩（`compress.py`）、
消息投影（`message_normalize.py`）、run 的 Redis 持久化与框架承载（`chatv2_state_impl.py` `kernel_chatv2.py`）、
run 准入（`admission.py`：对话按分片归属进程、进程内逐对话准入，锁随进程消亡，不留孤儿锁）、
后台任务事件（`task_events.py`）、挂起交互的决策翻译（`interrupt_helpers.py`）、起标题（`title_agent.py`）。
`data/`：会话 / 消息 / 压缩摘要的 SQLite canonical + Redis 缓存（`hybrid_store.py`）。

依赖：框架、infra、agent.llm_system / memory / identity / usage / tools、subsystems.push_system / presence / resource_node。
一次请求的完整路径见 `docs/devdoc/CHAT-REQUEST-WALKTHROUGH.md`。

## 并发消息与后台完成通知

`FlopsDatabase.synchronize_session` 在 SQLite 写事务内比较消息身份与 session 已读快照。
并发插入且本 run 尚未读到的 task_event 合并到数据库顺序中；新 assistant 追加到真实尾部，
流式更新按原消息 ID 定位，不能用条数相等推断“同一条尾消息”。未知普通消息写者或已失效
分支要求重新装载，不能静默截断。用户明确删除已读历史仍沿用原截断／重新回复语义。

store 的 append / replace / truncate / full-save 在同一 `BEGIN IMMEDIATE` 中分配位置并写入，
SQLite 失败向上传播，整批回滚；嵌套 DAO 用 savepoint。缓存和顺序索引在提交后发布，
Redis 更新失败可重试，SQLite canonical 历史为权威。加密会话写入新的正文、思考或工具字段
必须有 K_conv；已加密字段可以无钥回环，不得把缺钥视为明文写入许可。

Codex native turn 回执携带稳定 notification_id（按接收会话及 native turn 去重），卡片 ID
由它派生。队列消费是 peek → 持久化 → 确认，不能在加密或 SQLite 写入之前删除事件。
即时通知只追加卡片并保留队列中的唤醒请求；真正 run 消费成功后才确认自己见过的 ID。
断线／busy／无钥留下可恢复事件，未确认队列不设 TTL；重复发布不移动既有消息，也不复活
被用户明确截断的卡片。已有通知 payload 的元数据字段加密协议不在这里改变。

回归入口：`backend/tests/test_task_event_concurrent_persistence.py`，由根 conftest 创建临时
SQLite／Redis，包含旧算法覆盖证据、并发写入、ACK 重放、提交／缓存故障和缺钥检查。

## 上下文摘要与原文窗口

摘要的 `covers_exclusive_end` 记录生成时覆盖的历史，不能随工具结果裁剪而改变。
`repair_active` 只修复缺失摘要或越界的覆盖范围；尾部不足或超过压缩触发线都不会撤掉有效摘要。
`prepare_context_projection` 调用框架的 `build_context_projection`，在每次请求中重算工具档位，
并在预算允许时向前补选原文，尽量满足 token / 消息数下限。补选窗口可与摘要覆盖区重叠，
调用与结果保持配对，已补回的工具结果不会再出现在恢复块中。
工具分级裁剪参与摘要规划前的计量，也在后续请求中重算。原文回补发生在已有摘要的请求投影中，
不触发摘要生成；只有超过压缩触发线且能推进覆盖范围时，才规划新摘要。

计数、上下文环和实际 messages 复用同一选窗逻辑；预算包括固定 system、工具定义、摘要、
恢复块和消息结构。加密历史按需在投影副本中解密，原始消息和摘要覆盖记录不变。

v3（id 链）代际的投影、压缩规划和用量快照按需准备（`context_policy.LAZY_PREPARE`）：
传给框架的是存储行（有界重载后已摘要前缀仍是密文），框架只准备保留尾部，以及规则真正
读到的旧行——回注的 tool 结果、携带其 `tool_call_id` 的最近一条更早调用、尾部 tool 结果
在尾部内找不到调用时向前补查的 assistant（跨边界孤儿，与旧的全历史扫描结果相同）。
其余已摘要正文不解密。结果与全部准备逐字节一致（`test_lazy_context_projection.py`、
框架 `tests/test_lazy_projection_parity.py`）。准备结果只活在单次调用里，不缓存、不写回
canonical、不落盘；读到密文却无钥时照旧抛 `K_conv missing`，从不把密文当空正文。
v1/v2 代际、内容核对与迁移、`rebase`/`reanchor`、压缩 worker 仍全部准备。
重新生成摘要时，摘要输入也必须解密覆盖区原文，不能把有界解密留下的空正文当成源文本。

每一步模型请求前检查安全预算，超过时先提交已完成的消息、等待压缩，再仅刷新摘要状态。
后台摘要的指针和归档一起读取，保留内存中的新消息。最终请求仍过安全闸：先撤掉可选回补，
必要时有界重新压缩、重建请求，仍超限才裁剪或拒绝；重建请求不重复执行已完成的工具。

## 对话引用协议

`conversation_refs.py` 负责入站校验与只读解析，`conversation_grants.py` 负责持久化凭证。
本期仅接受已提交的用户消息、已结束的 run 和整个对话的指针；不保存正文快照。

Ref 沿用 `key / kind / title / mention_text / content_md / char_count / captured_at / source`。
两种 kind 的 source：

```json
{"kind":"conversation_full","source":{"conversation_id":"target","encrypted":true}}
{"kind":"conversation_message","source":{"conversation_id":"target","message_role":"user","msg_id":"m_123","encrypted":true}}
{"kind":"conversation_message","source":{"conversation_id":"target","message_role":"assistant","run_id":"run123","encrypted":true}}
```

服务端重建 key：`conversation_full:<cid>` 或 `conversation_message:<cid>:<user|assistant>:<msg_id|run_id>`。
`msg_id` 与 `run_id` 互斥，老 assistant 没有 run_id 时不推断分组。
`encrypted` 以目标记录为准；`content_md` 恒为空、`char_count` 为 0。
加密目标落库在 `metadata.flops_refs` 中的 `title` 仍使用通用标签（加密对话 / 加密对话中的用户消息 / 加密对话中的 Agent 工作），
mention 只允许 `@对话`、`@消息`、`@工作` 及可选 `[序号]`，不接受客户端的私密标题。
当同用户加密目标已验证持有读取凭证时，投递/投影给 Agent 的 `isMeta` 提示（在加密当前对话中以 `content_ciphertext` 加密落库）会包含服务端解密出的目标明文标题、对话 ID 以及“已自动获得只读权限、无需再次授权即可按需读取正文”的说明；`subagent_get_session` 读取时同样返回目标明文标题（无 `title_ciphertext` 时回退 `加密对话`）。正文仍保持按需读取，发送授权（`subagent_continue`）保持独立。
整个 Ref 数组继续复用 `flops_refs_ciphertext`，兼容写入开关两种状态。

chat_v2（包括编辑后 regenerate）和 send_queue 都接受请求级旁路：

```json
{"flops_refs":[],"k_conv_wire":"RSA(K_current)","flops_ref_credentials":[
  {"conversation_id":"target","target_k_conv_wire":"RSA(K_target)"}
]}
```

实际请求的 flops_refs 必须包含每个凭证对应的目标。wire 是现有 transport 公钥包装后的 base64，
不是明文密钥；消费后从请求删除，不进入 runner context 或消息。已有凭证可复用。
所有目标验证通过后，先保存凭证、再修改历史或入队；持久化失败返回 503。
加密目标只能引用到加密当前对话；明文当前对话返回
`encrypted_ref_requires_encrypted_conversation` 并引导切换加密对话。明文目标仍可引用。
双方必须属于同一用户。

凭证仍是当前对话的 `authorized_conversations_ciphertext = AES-GCM(K_current, {cid: base64(K_target)})`。
配套 `authorized_conversation_scopes = {cid:["read"]}` 是服务端写入的 scope；
没有 scope 的历史授权保持 read/send。引用不扩大已有权限，显式发送授权才升级 read 到 send。
SQLite 事务独占更新这三个授权字段，普通会话保存保留权威值；Redis 根 key 是镜像。
旧 map 不能解密时拒绝覆盖。fork 只给保留下来的 Ref 换钥并授予 read，不改目标 ID，
不复制父对话的授权密文或无关授权。

点击读取：`POST /api/conversations/{current_id}/refs/resolve`，请求为
`{"k_conv_wire":"...","ref":{...}}`。返回 `Cache-Control: no-store`；此端点不创建 run 或授权请求。
成功返回 `status=available`、`source`、`messages`（含 `_msg_id`、`run_id`、工具调用与结果）。
整对话读取最多返回末尾 100 条原始消息，`has_older` 明示有前文；工作引用不裁剪。
失败返回 `success=false` 与稳定 status：`work_replaced`（原工作已被替换）、
`message_replaced`、`anchor_unavailable`、`conversation_unavailable`、`work_in_progress`、
`credential_required`、`credential_invalid`。不读取 orphan，不自动跳转新 run，不递归展开 Ref。
模型通过 `subagent_get_session(agent_type="flops", session_id=...)` 读取普通 `@对话`（省略 `msg_id` / `run_id`；兼容严格网关同时填入 `msg_id=""`、`run_id=""` 空占位），或传单个真实 `msg_id` / `run_id` 精确读取；单锚空值、空白或 `/` 等占位仍返回 `invalid_ref` 不降级扩权。
新 tool 消息同时写入 run_id；旧 tool 根据调用 ID 和对应 assistant 的调用区间关联，
run 的身份仍只来自 assistant 上已有的 run_id。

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


## 用户图片的可操作引用

产品层从用户 `content` 的 HTTP(S) `image_url` 统一提取原始对象地址，并与显式
`flops_attachment` 按 URL 合并；客户端不必双发。图片文件名/MIME 优先读取 `/api/file_to_url` 上传成功后
保存的 Redis 对象记录（无 TTL），再回退显式附件信息和 URL 路径推断。查询不请求 COS，
签名 query 不参与对象身份匹配，消息中的原始 URL 不改写。上传记录写入失败时请求失败；
读取失败时兼容回退，不回填旧数据。普通发送与编辑重发写
`metadata.flops_attachments`、会话根 `attachments` 和附件 `isMeta` 文本。
待发队列先保留附件 metadata，解密消费时与穿插消息共用
`session_ops.prepare_queued_user_message`，同时立即持久化根清单，避免下一步
刷新覆盖内存追加。附件元消息不作为单独的用户 SSE 气泡发送。

旧历史、无编辑重答、续跑在 `FlopsRunner.project_messages` 的投影结果中补齐缺失
URL 文本，不插入 canonical 历史，不改消息 ID/索引、引用锚或加密记录。已存在的
附件提示按 URL 去重；已被摘要省略的图片不会被重新加入视觉上下文。历史读取 API
本身不批量迁移旧附件清单。

引用保留输入 `image_url` 的地址；正常客户端上传时它指向原件。后续视觉缩放和
base64 转换只作用于 wire 图片副本，文本 URL 保持原件地址。`data:`、`blob:`、
`file:` 不具备服务端可下载 URL，维持原有视觉行为，不伪造路径/附件 handle。
该补齐不扩大下载工具的域名、执行端路径或文档权限。


## Durable input delivery and recovery

SQLite canonical message identities define the history admitted by
`durable_input.deliver`. Logical list offsets/counts are not stored `msg_index`
values: old edits can leave gaps. Admission compares the complete ordered identity
sequence inside the delivery transaction, then appends beyond the stored tail.
All canonical roles count, including injection, task events and attachment/ref
companions. Orphans do not count. Incremental append/replace/prefix writes preserve
stored positions; no history renumbering or ciphertext rewrite is needed.

Delivery reserves nothing. A conversation has at most one active run, which is
the only consumer; `inbound.deliver` re-checks the input state inside the same
transaction that appends history, so a second attempt appends nothing. Once an
input is `delivered` it is history: run end, user stop and hot-reload resume do
no inbox bookkeeping (the resumed run continues from that history). A history
conflict or crash before commit leaves the input `pending` with its payload and
idempotency ID.

Unreadable ciphertext remains `waiting_key`. A consumer tries each input at most
once per admission pass and can deliver a later readable input; this intentionally
relaxes FIFO only across unreadable inputs. If every input needs a key, automatic
ambient-key restarts stop. A client-supplied key on a wake/send request retries the
preserved inputs. Keys and replacement plaintext are never stored for recovery.

The retired lease protocol (per-input claims, heartbeats, expiry replay) is
normalized once at startup by `inbound.normalize_legacy_states`: `processing`
returns to `pending`; `delivered` stays final. Its columns and table remain unused,
so a code rollback needs no schema change.


### Cloud completion delivery

Cloud run clearance records an exact run and canonical message storage revisions in
`data/completions.py`, and admits metadata-only completion references to the existing
`conversation_inbound` table in the same SQLite transaction. No answer or key is stored
in this reference. Duplicate run/recipient identities reuse the same input receipt.
`completion_delivery.py` resolves the recipient's current read grant under the history
admission transaction, strictly decrypts the captured run, and uses the pure
`completion_projection.py` to select and bound its terminal assistant answer. The answer
is persisted only in the receiving message's `content` (encrypted for encrypted parents),
never `task_event_json`. Missing access, changed/deleted work, and encrypted-source to
plaintext-parent copies produce a reason-coded bell; missing recipient keys retain the
input for a keyed run. SSE and LLM context use that same delivered content. Framework
Inbox remains unaware of product keys and authorization. Storage-body rewrites, including
re-encryption, conservatively invalidate an old reference; metadata-only resaves do not.

The terminal reference also freezes the notification wait revision at run clearance.
Replays must never infer that revision from the current subagent session: a later
delegation may already own it. Legacy references without a revision cannot retire a
versioned wait. Notification delivery and actual execution are separate: the inbox
cloud-task projection requires accepted pending input or live work and rechecks those facts every
25 seconds, including on otherwise busy SSE connections. This reconciliation only
replaces the cloud UI collection; it does not mutate task records, replay messages,
or affect executor tasks. Reconnect snapshots use the same projection.

The projection reads only input state counts. A live run takes precedence (`running`),
then deliverable input (`queued`), then inputs blocked on client keys (`waiting_key`).
`waiting_key_count` is the number of blocked inputs, not another task count. The existing
badge counts one outstanding task per target and parent, including recoverable blocked
work; multiple inputs do not create extra tasks. Clients show 等待解锁, the blocked count,
and instructions to open the target conversation and unlock it and its bound Agent.
Client key authorization and delivery retain their existing gates. Polling never supplies
keys, drains inputs, fabricates completion, or relaxes completion revision checks, including
for legacy references. When keys become available, the next live-run/queue snapshot updates
the same task identity. Executor tasks and other agent kinds retain their own lifecycle.

# 稳定工具投影与压缩代际

`context_policy.py` 是产品层适配，框架机制在
`flops_agent.engine.stable_compaction`。策略版本为 `stable-tool-generations-v1`。
原始消息和工具正文不改写；工具首次表示使用当前 16,000 字符预算与原有豁免，
普通续轮、重试和恢复不会再因年龄降档。图片的省略决策也固定到代际边界；
新图片按首次消息预算呈现。用户文本和工具调用参数的既有投影规则保持不变。

首次接入既有历史记录 `legacy_adoption`（generation 0），明确承认这是一处策略边界。
后续仅在原有 66% 触发线启动压缩：上一代摘要与新增覆盖段共同进入摘要输入，
该输入使用降档前工具表示，不再静默丢弃最早内容。稳定压缩不再按本地固定 80,000 字符
拒绝：先向实际摘要模型发送完整输入；仅当供应商明确报告 context-window 超限时，才沿保持
工具调用/结果配对的时间边界递归折叠“前半 + 旧摘要”，再折叠“后半 + 中间摘要”。429、
网络、认证、取消和普通服务端错误不进入分段。摘要输出上限不调低。摘要、保尾和去重回注合计必须满足原有压后目标
（通常窗口 33%，仍受原有保尾下限保护），否则保留上一代；可选回注按完整项让出预算。
最终 wire 超窗时新策略拒绝发送，不再用紧急裁字破坏指令或结构。

`data/context_policy.py` 将新摘要、`context_projection_state_v1` 和兼容字段
`active_context_summary_id` 在一个 SQLite CAS 事务中提交。状态仅含策略参数、
稳定身份/档位、边界、代际及哈希，不存工具正文副本；正文仍按原权限和加密路径追索。
每次真实请求从 SQLite 恢复完整代际；普通会话保存不能覆盖此状态，Redis 不是其权威来源。
摘要期间的新到达消息在提交前重读并参与预算；摘要覆盖段若变化则拒绝提交。
所有中间摘要只存在于压缩 worker 内存；最终摘要通过质量门、压后预算和 CAS 后才推进代际。

历史校验按"消息身份"做（`history_digest_version: 3`，`history_identity_field: "_msg_id"`）。

**身份不变量**：同一对话里，一个 `msg_id` 永远只对应一份模型可见内容。模型可见内容 =
role / content / tool_calls / tool_call_id / reasoning_content / isMeta，user 的
`format_message_metadata` 渲染行与 `flops_attachments`，assistant 的
`responses_history` / `reasoning_kind`（定义与理由见 `message_semantics.py`）。
唯一正文写入口 `store._persist_one_message` 在覆盖已有 id 前与 SQLite 旧行比较：
- 变了就发新 id，旧行由同位降级留作 orphan，记 `superseded_by`；下一条 canonical 的
  `parent_msg_id` 改指新 id，Redis 顺序表重建。编辑 user、挂起截断 tool_calls、打断尾注、
  continue 剥尾注、续写拼接都走这条路。
- 没变（等长换尾、GET 回环、解密后回存、无钥回存原密文）保留 id，并沿用旧密文字节；
  空值不补"null 的密文"。无法比较（无钥且密文不同、旧行读不到）一律发新 id。
- 底层 `message_data.save_message` 再兜一层：同 id 覆盖若改变模型可见内容（密文按字节）
  直接抛 `MessageIdentityViolation`；`update_message_metadata` 不许改模型可见 metadata。
- 已持有会话密钥的逐字段编码，在 SQLite 写锁内再次解密比较。原地整表加密升级
  （`upgrade_to_encrypted`）暂停。该接口仅收到密文和封装密钥，无法证明语义等价，
  也无法将缓存、旧孤儿行和存储副本作为一个事务迁移。服务端在任何写入前返回 409，
  保留会话和摘要原状。用户仍可新建加密会话。

因此有序 canonical id 序列即等价于模型可见历史。代际记录的摘要值都只对 id 计算
（尾部链、前缀链 `[0, tail_start)`、最后一条已摘要消息、最多 16 个检查点），**不存任何
正文派生的哈希**，校验无需密钥也无需解密。每次请求和压缩先经 `context_policy.ensure` 对账：
- 未变：沿用。只读 SQLite canonical id，不解密。运行态/分页视图不能撤销持久摘要；
  运行态仅尾部不同可建立本次投影边界，前缀不同则拒绝投影。恢复代际的 CAS 同时核对
  所读取的 canonical 行版本，竞争失败后重读，不能用旧运行态覆盖新历史。
- 用户 metadata 的时间戳按绝对时刻比较身份（包括旧 UTC 格式 `+00:00` 与 `Z`），
  时间精度和其他模型可见字段仍参与比较；真实编辑照常产生新消息 id。
- 只改了摘要之后的尾部（取消标记被 continue 剥掉、重答、编辑）：同一摘要重锚，
  `reason=history_rewritten`。尾部还未落库（没有 id）的消息不算改动。
- 改到了已摘要的历史（id 变了、删了、插入或重排）：退回仍与前缀完全一致的最近检查点摘要；
  没有就不用摘要、保留全部原始消息，`reason=summarized_history_rewritten`。被替换的摘要只归档不删除。
- 摘要前缀里出现未落库消息：`history_identity_incomplete`，拒绝而不是猜。

压缩提交：摘要覆盖 `messages[0:new_until)`，生成时记下这段的有序 id，提交事务里
（与代际 CAS 同一 SQLite 写锁）重查 canonical 前 `new_until` 条 id 必须完全一致；
另在内存比对一次摘要所用正文与重读正文（不落盘）。尾部到达/改写不影响提交。

迁移与旧状态：
- v2（内容链）代际：先按原规则用解密后的正文核对，**完全一致**才以 `adopt_identity`
  改为 id 链（决策、generation、`reason` 标签不变，`identity_adopted_from: 2`）；检查点
  只保留自身内容前缀仍匹配的。核对不一致就按原规则重锚/回退/撤摘要后再改 id 链。
  前缀里仍有无 id 消息时保持 v2，留待下次。
- v1 代际与无代际记录的旧摘要：规则不变（有活跃摘要即从完整原始历史恢复，从不采信）。
  `legacy_adoption` 仍是显式策略边界，改 id 链后标签保留，不冒称已验证。
- 上线前旧代码允许同 id 原位改写，所以老摘要只能在"内容刚核对一致"的那一刻绑定 id，
  之后的改写才由身份不变量保证。
- 可用 `backend/scripts/context_boundary_recovery.py` 在隔离副本上检查代际。
- 已完成显式信任迁移的旧摘要在状态中保留 `legacy_summary_trust`（含 `source_verified: false`）
  与原有 `reason`，下一次请求按上述规则改 id 链或正常续聊时原样保留，不变成"已验证"。
- fork 继承摘要要求源 v2/v3 前缀校验通过、活跃指针及覆盖边界一致，并限制在捕获的源代际与消息快照内。
  先选择最新可验证 checkpoint，完整保留其覆盖前缀，只对摘要外尾部清理工具配对与空消息。
  已覆盖的旧孤儿不因 fork 被改写；尾部结果不能与摘要内隐藏的调用配对。没有可验证摘要
  时仍按原规则清理全量历史，不采信孤立归档或分叉快照之后的摘要。子会话使用新消息 id
  建立自己的代际，并保留 `legacy_summary_trust` 的原始来源及用户信任标签。

客户端锚点与引用：重答锚点（`regenerate_*_message_id`）给到被重发的旧 id 时，
`FlopsSession.index_of` 沿 `superseded_by` 找到当前版本；被 regenerate/截断丢弃的 id
没有接替者，仍提示刷新。`conversation_message` 引用同样跟随到当前版本（保持"引用显示
编辑后内容"的既有语义），run 引用不把重发的旧版本算作替换；真被丢弃才 `*_replaced`。
completion 引用按 msg_id 版本，重发即失效（保守口径不变）。tool_call_id 永不改变。

所有对账写入都是对所核对代际的 CAS；输掉竞争的一方重新核对胜者。`history_digest`（v1）
保持字节不变，仅用于兼容已存的 `run_boundary` v1 旧记录（v1 仅哈希 `role`）；新写入的
`run_boundary` v2 改为零扫描 O(1) 锚点 + `prefix_epoch` + `conversation_prefix_cuts` 槽位水位证明。

**未解决（不要当作已修复）**：加密对话的 `compactions.summary_text` 仍以明文存 SQLite；
尚未改 id 链的 v2 代际仍带正文派生的 sha256（改链时整份状态被替换，SQLite 空闲页/WAL
里的旧字节不会被主动擦除）。

`context_compaction_tasks` 在产品 SQLite 中按“一个逻辑压缩任务一行”记录无正文诊断：
`trigger_kind/reason`、`model`、开始/结束时间、成功/失败、首次上下文超限、模型调用数、
分段调用数、split 次数和最大深度。递归子请求不会增加任务分母，写统计失败也不会改变压缩结果。
新任务的 `diagnostics_json` 包含阶段、固定失败子码、实际值和阈值、预算分项，以及可用的
run/step 和极限压缩的目标 run。用行里的 `request_id` 或 `task_id` 关联
`context_compaction_result` 日志。自动调度预检的拒绝只记日志，保留任务分母的含义。
未执行的估算不写入。投影总量按 wire 估算，尾部、摘要和工具恢复内容分项按正文估算，
两种口径的数字不能直接相加。旧记录的 `diagnostics_json` 保持空值。

主请求被供应商明确判定超窗后的单次自动强制压缩记为
`trigger_kind='automatic' AND trigger_reason='provider_context_overflow'`。
只读查看频率示例：

```sql
SELECT COUNT(*) AS total_compactions,
       SUM(trigger_reason='provider_context_overflow') AS provider_overflow_fallbacks,
       SUM(trigger_reason='provider_context_overflow' AND outcome='success') AS fallback_succeeded,
       SUM(trigger_reason='provider_context_overflow' AND outcome='failure') AS fallback_failed
FROM context_compaction_tasks
WHERE outcome <> 'running';
```

请求采集沿用原有开关与独立库，在 `projection.context_policy_v1` 中保存实际请求的
版本、参数指纹、generation、projection_id、触发原因及边界。旧归档不回填；
缺失字段按 `unknown/legacy` 分组。框架和产品层必须使用配套提交；API 旧字段保留。

失败摘要单独使用当前请求范围内的会话密钥 K_conv 加密，密文追加到
`logs/failed-compaction-summaries.jsonl`，文件限服务账号读写。主日志通过任务和请求 ID 关联。AES-256-GCM 认证绑定版本、账号、对话、
任务、请求和失败码。SQLite 只保存 `summary_capture_status` 和原有无正文诊断。
无候选、明文会话、加密会话缺钥、加密或日志写入异常时，只记原因。成功和正常的分段中间结果
不采集。现有请求采集开关与授权保持原样。离线解密操作见 [排障指南](../../../docs/devdoc/admin-debugging.md)。

流式占用统计的性能边界：`context_usage_stream.StreamEstimate` 只累计新分片字符权重，
不保留第二份输出、不读取历史或工具 schema、不创建后台任务。流中占用推送仍暂停；
`_publish_context_usage(partial=True)` 对旧事件调用者也直接返回。流结束时只用请求快照、
增量数字和供应商 input usage 校正；隐藏 reasoning output usage 不当作保留历史叠加。
完整 display projection 仅在请求或已保存步骤边界生成，同一边界复用；工具批次中途不重算。
请求边界复用已有 final-wire estimate，统计故障保持旁路，未知值为 null 而非零。

### 手动立即压缩端点

`POST /api/conversations/{conversation_id}/compact`（`Authorization: Bearer <access_token>`，
`Depends(get_current_user_id)`；返回 `Cache-Control: no-store`）：

同路径的 `GET` 返回当前或最近一次手动压缩状态。运行态来自单会话互斥任务，终态复用
`context_compaction_tasks`；前端只在 `status="running"` 时短周期查询，收到终态立即停止。
诊断行若仍为 running、进程内却没有对应任务，则返回 `status="unknown"`，不会伪装完成。
该响应不包含消息、摘要正文、密钥或供应商异常原文，鉴权与 POST 相同。

- 请求体（JSON，可选为空对象）：`{"k_conv_wire"?: "...", "k_agent_wire"?: "..."}`。加密对话与绑定加密
  Agent 沿用 `unwrap_request_keys` 解包到本请求 `contextvar`，`finally` 立即清除；不落盘密钥、不写正文日志、
  不自动开启请求录制、不创建对话 run 或追加消息。
- 语义：跳过自动百分比触发阈值（`force=True`）。低于自动触发线时收拢最近 10 条之前可压缩的历史，工具调用及结果按协议一起保留；
  达到触发线后使用自动压缩的 33% 选点规则。候选摘要须缩小请求并符合发送安全线，同时通过质量门与 SQLite CAS 原子提交。
  代际状态与采集标签记 `reason` / `trigger_reason` 为 `manual_compaction`。
- 响应与状态码：
  - `200`（`status="compacted"`, `ok=true`, `compacted=true`）：返回新 `generation`、`active_context_summary_id`、
    `covers_exclusive_end`、`context_summaries`、`context_projection_l1` 与 `context_usage`。
  - `200`（`status="noop"`, `ok=false`, `compacted=false`）：消息不足或全部位于保尾范围内（`not_needed` /
    `irreducible_tail_floor` / `disabled`），旧代际保持不变。
  - `409`（`status="conflict"`）：当前会话存在活跃 `chat_v2` run（`run_active`）或进行中的压缩任务
    （`compaction_in_progress` / `concurrent_generation`）。
  - `422` / `502`（`status="failed"`）：单条不可分、递归安全上限、质量门拒绝、预算不可达或模型调用错误，
    旧代际与原始消息均不变。跨用户或不存在返回 `404`。
