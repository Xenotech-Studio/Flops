# 消息存储迁移：顺序数组 → 追加式 DAG（leaf 指针 + 读时重建）

> 目标：把"每次 save 全量重写 O(N)"换成"每个操作 = 一次追加"。追加/编辑/重答/回退/分叉/压缩
> 全部塌缩成"追加节点 + 移动 leaf 指针"，旧分支弃而不删，读时从 leaf 回溯重建当前对话。
> 参考 Claude Code 的 append-only JSONL + `uuid`/`parentUuid`/leaf 模型。

## 0. 现状锚点（迁移要兼容的事实）

- **写**全部走 `store.save_merged_conversation(整列表)` → `_write_messages`（`store.py:643`）：
  `DELETE message_order` + 全量重写 + 逐条 SQLite upsert + `_hs_trim_orphan_msgs`，
  加密对话还有**逐条同步 `r.get` ratchet**（`store.py:710`）→ Θ(N) 阻塞/次，每轮 save 多次。
- **读**走 SQLite canonical：`hybrid_store.get_conv_messages` `ORDER BY msg_index ASC`
  （`message_data.py:393`）。Redis `message_order` LIST 已退化为 compress.py + 脚本专用。
- SQLite `messages` 表**已经有** `msg_id`(PK 一半) 与 `parent_msg_id`，树的骨头已在，只是没被当读模型用。
- `uniq_msg_canonical_pos(conversation_id, msg_index)` UNIQUE 强制线性位置——**这是树模型的头号障碍**
  （分叉会让两个节点抢同一 msg_index）。
- Redis `message:*` 旧块**从不删**（orphan 硬找回兜底，`store.py:652`）。
- 压缩独立存：`compactions` 表 + `active_context_summary_id` 指针，`covers_exclusive_end` 是**数组下标**。

## 1. Schema

### 1.1 `messages` 表变更
保留 `msg_id`(节点身份)、`parent_msg_id`(树边)、所有 `*_ciphertext`/`content`/`role`/`metadata_json` 等。
- **新增** `seq INTEGER`：每对话单调递增的创建序（tie-break + 尾读）。用 `conversations.next_seq` 计数器发牌，
  或直接复用 SQLite `rowid`（插入序）。`created_at` 保留但不再做排序键（会撞）。
- **`msg_index` 降级**：保留列做调试/lite 读，**不再权威、不再唯一**。
- **删 `uniq_msg_canonical_pos`**（分叉后多节点共位，唯一约束必废）。换成：
  - `idx_msg_conv_parent (conversation_id, parent_msg_id)` —— 回溯/找子节点
  - `idx_msg_conv_seq    (conversation_id, seq)`         —— 尾读/lite 列表
- **新增 kind 取值** `compact_boundary`（见 §4）。

### 1.2 `conversations` 根 meta 变更（meta_json 内）
- `leaf_msg_id`：当前活跃叶子 = 对话的"现在"。**对话的真相就是这一个指针 + 树。**
- `next_seq`：发 `seq` 用。
- （可选）`active_path_rev`：活跃路径缓存的版本号，缓存失配时重建。

### 1.3 不变量
- 每个非根节点恰有一个 `parent_msg_id`；根节点 `parent_msg_id IS NULL`。
- "当前对话" = 从 `leaf_msg_id` 沿 `parent_msg_id` 回溯到根、再反转。回溯**只经过活跃路径节点**，
  天然 O(路径长)，不碰死分支。
- 节点**一次写定终生**：body/ciphertext 创建时写一次，永不重写（→ ratchet GET 对追加彻底消失）。
  唯一例外：`patch_leaf` 改当前叶子（见 §3）。

## 2. 读模型

`load_active_messages(conv) -> [msg]`：
1. 取 `leaf_msg_id`；空则空对话。
2. **优先读活跃路径缓存**（Redis `active_path:{cid}` LIST<msg_id>，见下）；命中即拿到有序 id 列表。
3. 缓存未命中 → 走树：一条轻查询拉本对话全部 `(msg_id, parent_msg_id, seq, role, kind)`（不含密文），
   内存里从 `leaf` 沿 parent 回溯（带环检测 + 深度上限），反转得活跃路径 id 列表，回填缓存。
4. 一条批量查询取这些 id 的完整行（`WHERE conversation_id=? AND msg_id IN (...)`），解密，按路径序返回。
5. 压缩投影照旧由 compress.py 在"物化出来的活跃消息列表"上做（§4 只改 covers 的表达）。

**活跃路径缓存**：Redis `active_path:{cid}` = 当前 leaf→root 的 msg_id 有序列表。
- 追加：`RPUSH` 一个 id，O(1)。
- 分叉/回退：移动 leaf 后重算（= 走新短分支 + 共享前缀，便宜），覆盖写。
- 缓存可丢可重建（树是真相），漂移不影响正确性，只丢一次加速。

→ 读 = O(路径长)；不再 `ORDER BY msg_index` 全表、不再依赖密集下标。

## 3. 写模型（取代万能 save）

| API | 语义 | 代价 |
|---|---|---|
| `append_messages(conv, [m…], parent=leaf) -> new_leaf` | 热路径：每条 INSERT 一行(parent 链)，leaf 移到末条，缓存 RPUSH | O(新增条数) |
| `patch_leaf(conv, fields)` | **只改当前叶子节点**单行（挂起削 tool_calls、末尾回填 reasoning） | O(1) 单行 UPDATE |
| `branch_from(conv, at_msg_id, [m…]) -> new_leaf` | 编辑/重答：新节点挂到 `at_msg_id`（或其 parent）下，旧子树弃为死分支，leaf 移到新 tip | O(新增条数) |
| `set_leaf(conv, msg_id)` | 回退/撤销：仅移动 leaf 指针 | O(1) |
| `set_meta(conv, fields)` | 只改根 meta（标题/usage_runs/active_run/cancelled_at/flowdoc 头…），**绝不碰消息** | O(1) |

落地映射（来自审计的 25 个 call site）：
- 绝大多数(正常 agent 循环 append、task_event isMeta、send-queue) → `append_messages`。
- 挂起削 tool_calls（`server.py:17755/19146/19314`）、末尾 reasoning 回填（`19809`）→ `patch_leaf`（都在叶子）。
- 重答/编辑user/截断（`16691/16706/16760/16919`）→ `branch_from`（分叉点 = 截断点）。
- 纯 meta（标题回填 `19870`、usage_runs `19947`、opened_tool_packages、run 标志…）→ `set_meta`。

**加密红利**：append/branch 写的都是**新节点**，密文创建即定，**不需要 ratchet GET、不需要重新加密任何旧行**。
逐条同步 `r.get` 这个事件循环杀手对热路径直接归零。`patch_leaf` 只动一行、可针对性 ratchet。

**单点原地写的纪律**（对应 CC 的 64KB 尾部 ftruncate / 50MB 上限）：原地 UPDATE **只允许打在 leaf 上**
（本轮正在写、还没被别人读走的那条）。配合"入口给单条 body 限长"（见 [[project_unbounded_tool_output]]），
任何单节点不会病态巨大。

## 4. 压缩重链

压缩**不改历史**，只追加：
- 摘要照旧进 `compactions` 表 + `active_context_summary_id`，但 covers 点从**数组下标**改为
  **`covers_msg_id`**（活跃路径上"摘到此节点为止"）。下标会随路径变化失效，msg_id 不会——更稳。
- 在树上追加一个 `kind='compact_boundary'` 节点 B：`parent_msg_id` = 被摘的最后节点，
  metadata = `{summary_id, covers_msg_id, preserved_tail?}`。后续真实消息照常挂在尾部。
- **读时**：compress.py 的投影遍历物化出的活跃消息列表，遇到 boundary → "摘要注入 + boundary 之后的尾巴
  逐字"，等价现在的 covers_exclusive_end + tail，只是边界用 msg_id 定位。CC 的 preserved-segment relink
  对应 Flops 现有的"最近 K 条 tool 结果重注入"，逻辑不动。
- 多次压缩 = 多个 boundary 节点叠加；旧 boundary 自然落在更早的死/活路径上。

## 5. 渐进迁移（零停机、可回退、影子校验）

**Phase 0 — 准备/回填（不改行为）**
- 加 `seq`、`leaf_msg_id`、`next_seq`；为所有历史对话回填：`parent_msg_id` 按 `msg_index` 顺序补
  （每条 parent = 同对话前一 msg_index 节点），`leaf_msg_id` = 每对话最大 msg_index 节点。
- 加 `idx_msg_conv_parent` / `idx_msg_conv_seq`。**暂不动** `uniq_msg_canonical_pos`。

**Phase 1 — 影子读校验（只读、无写改）**
- 实现 `load_active_via_tree`（leaf+parent 回溯），开关后置。每次 chat load **同时**算
  现行 `ORDER BY msg_index` 与树回溯，断言一致、记录不一致。线上跑一阵，证明 leaf/树与线性序等价。

**Phase 2 — scoped 写 API + 万能 save 改成 shim（桥）**
- 实现 §3 五个 scoped op，内部维护 `parent_msg_id` + `leaf_msg_id` + 缓存。
- 把 `save_merged_conversation` **重写为 shim**：diff 已存活跃路径 vs 传入列表 → 分派到 scoped op
  （即方案 A 的 diff，但顺带把树/leaf 维护对）。**所有老调用方不改一行**，写却已变 O(diff) 且树一致。
  ← 这是关键桥：先让全量写在底层变增量+树正确，读仍可随时切。

**Phase 3 — 读切到树**
- chat load 切 `load_active_via_tree`；`ORDER BY msg_index` 退出热路径。
- **删 `uniq_msg_canonical_pos`**（此时树读已验证、分叉写即将开启）。
- compress.py 用的 `store.load_merged_conversation`(Redis LIST) 也迁到树读，或让 compress 直接吃物化列表。

**Phase 4 — 压缩按 msg_id**
- 压缩改写 `covers_msg_id` + 追加 `compact_boundary`；compress 投影按 msg_id 找边界（§4）。

**Phase 5 — 调用方迁到 scoped API**
- 逐个把 `save_merged_conversation(整列表)` 换成对应 scoped op（append/patch_leaf/branch/set_meta）。
  热路径绕开 shim 的 diff，变纯 O(1) 追加。shim 作为兜底保留。

**Phase 6 — GC 与清理**
- **死分支 GC（树模型的必做项，非可选）**：leaf 移走时把被弃子树 tip 登记进
  `archived_branches:{cid}` ZSET(score=时间)；周期任务删超过 N 天的分支（Redis 块 + SQLite 行）。
  保留窗口写进 UI 文案（"误删 N 天内可恢复"）。这堵住树模型"只追加不删"的冷数据膨胀。
- 退役 Redis `message_order` LIST（compress 迁完后）。
- **顺带**（正交但一起做）：把 SQLite 写与残留同步 redis 全丢线程池，彻底离开事件循环。

## 6. 风险与判断

- **删唯一约束**是最重的 schema 动作 → 必须在 Phase 3、树读经影子验证之后。
- **死分支膨胀**：GC 必做（CC 靠文件便宜 + 读时预过滤容忍；我们是 DB，得主动 GC）。
- **回溯安全**：环检测 + 深度上限 + 损坏兜底（断链则回退到 seq 序），同 CC。
- **加密**：节点密文创建即定、永不重写 → 追加路径 ratchet GET 归零（最大收益）；编辑生成新节点不动旧密文。
- **可回退**：Phase 1–2 全程双轨，读可随时切回 msg_index；shim 让老调用方零改动。

## 7. 收益小结
- 追加 O(1)、编辑/重答 O(尾)、回退 O(1)、压缩 O(1) 追加；8751 条对话每步从"刷 8751 条 + 8751 次同步 GET"
  → "写 1~2 条、0 次 ratchet"。事件循环卡顿消除。
- 白送：撤销/分叉历史、更稳的压缩定位（msg_id 不随路径失效）、读模型与线性下标解耦。
