# FlowTask AI 写工具设计（Planning 包 Phase 1）

> 目标：在现有 3 个**只读** Planning 工具（`list_flowtask_projects` / `get_tasks` /
> `show_task_tree_in_project`）之上，补齐 AI 可调用的**写能力**（建 / 改 / 移 / 删），
> 复用 Phase 0 已落地的 `backend/agent/tool_system/flowtask/client.py` 7 个代理函数。
>
> 本文件**只输出设计，不含实现代码**。

---

## 0. 关键前提：安全闸门必须在工具层重做一遍

上游 FlowTaskServer 的写接口**零鉴权**。Phase 0 把全部安全校验放在 HTTP 代理层
`backend/agent/tool_system/flowtask/api.py`：

| 写路径 | 路由层强制做的事 |
|---|---|
| `add_task` | owner 校验 `project_id`；强制 `users=[user_id]`、`creator=user_id` |
| `update_tasks` | 反查原 task → owner 校验其 `project_id`；**拒收 `project_id` 字段**；`creator` 锁回原值；若带 `users` 必须仍含 `user_id` |
| `delete_task` | 反查原 task → owner 校验其 `project_id`（软删，**级联子树**） |
| `move_task_to_project` | **源 + 目标项目都** owner 校验 |

**AI 工具 handler 直接调 `client.py`（不经过 HTTP 路由），所以这套闸门要在 handler 里原样重做。**
不要重复造轮子——直接复用已有 helper：

- `helpers.flowtask_helpers._fetch_user_flowtask_project_id_set(user_id) -> set[str]`
- `routers.flowtask._assert_user_owns_flowtask_project_async(user_id, project_id)`（抛 `HTTPException`）
- `tools.flowtask.client.get_task_by_id_from_flowtask(task_id) -> dict|None`（按 id 反查归属用）

> 注意：这些 helper 用 `HTTPException` 表达失败。工具 handler 必须 `try/except` 把它们
> 转成 `{"success": False, "error": "..."}`（工具世界没有 HTTP 状态码，AI 要的是自然语言原因）。

### 通用约定（所有写工具共享）

- 入参签名统一首两位 `user_id: str, access_token: str`（与现有只读工具一致，由 `execute_tool()` 注入）。
- `origin` 透传：AI 调用无 HTTP request 上下文，`origin` 传 `None` 即可（WS 广播里 origin 字段为空，前端照常收到刷新，只是标不出"谁改的"——可接受；后续若要标注可在工具上下文里塞一个固定的 `origin_device_name="flops-agent"`）。
- 所有返回**精简**：只回 `success` + 关键标识（`task_id` / `title`）+ 一句人类可读 `message`，**绝不把上游 task 全量 JSON 回灌给 AI**（省 token、避免 AI 拿到一堆它不该改的字段）。
- 时间字段统一接受 ISO 8601 字符串或 `null`；语义沿用 Planning 包系统说明：`startdatetime`=时段开始，`enddatetime`=**截止/DDL**。
- 任务 id 入参：接受完整 UUID，也接受树里的十六进制前缀（上游对"指向已有任务"的接口支持全库唯一前缀）。

---

## 1. 工具清单总览

不做 1:1 路由映射。7 个代理函数 → **5 个 AI 工具**：

| AI 工具 | 合并/覆盖的代理函数 | 性质 |
|---|---|---|
| `create_task` | `allocate_task_ids` + `add_task`（+ 父链时 `get_task_by_id` + `update_tasks`） | 建 |
| `update_task` | `update_tasks`（+ `get_task_by_id` 反查归属/锁 creator） | 改（多字段） |
| `move_task_to_project` | `move_task_to_project`（+ `get_task_by_id` 校验源） | 移 |
| `delete_task` | `delete_task`（+ `get_task_by_id` 校验归属） | 删 |
| `reparent_task` | `get_task_by_id` ×N + `update_tasks` ×2~3 | 改父子（同项目内）|

被**故意不暴露**给 AI 的能力：
- 建/删**项目**（个人项目不可删、协作项目动作太重）——AI 只在已有项目里操作。
- 归档项目、改 `users`/`creator`/协作成员（越权与可见性风险，闸门也禁止自我除名）。
- `childrenEdgeState` / `relPos` / 画布坐标 / `icon` / `collapsed` 等纯 UI 字段（AI 不该碰画布排版）。
- `type` 仅开放 `task` 与 `milestone` 两值，屏蔽 `chore_area`/`periodic_group`/`delegation`（这些带特殊 zone 配置，AI 误建成本高）。

---

## 2. 逐工具设计

### 2.1 `create_task` — 新建任务（自动分配 ID）

**描述（给 AI）**：在指定项目内新建一条任务，自动分配 ID。可选挂到某个父任务下
（语义：新任务是父任务的"前置"，即先完成它再收束到父）。返回新任务 id。

**参数**

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `project_id` | string | 是 | — | 目标项目；先用 `list_flowtask_projects` 取得 |
| `title` | string | 是 | — | 任务标题 |
| `note` | string | 否 | `""` | 备注/描述（写入 `note`） |
| `parent_task_id` | string | 否 | `null` | 挂到该父任务下（同项目内）；不传则作为根任务 |
| `start_datetime` | string\|null | 否 | `null` | 时段开始（ISO 8601），**非** DDL |
| `end_datetime` | string\|null | 否 | `null` | 截止/DDL（ISO 8601） |
| `priority` | string\|null | 否 | `null` | 优先级标记，按上游约定取值 |
| `type` | enum `task`/`milestone` | 否 | `task` | 仅这两值；milestone=阶段/目标聚合节点 |

**行为**

1. owner 校验 `project_id`（拥有才放行）。
2. 若给了 `parent_task_id`：`get_task_by_id` 反查父，确认父存在且 `parent.project_id == project_id`（**拒绝跨项目挂父**）。
3. `allocate_task_ids_from_flowtask(count=1)` 取 1 个 UUID。
4. 组装 add_task body（最小必要字段）：
   ```
   id, project_id, title, type,
   note(=note), done=false, doing=false,
   childrenId=[], primaryParentId=parent_task_id or null,
   startdatetime, enddatetime, priority,
   users=[user_id], creator=user_id        # 闸门强制，不接受 AI 覆盖
   ```
   时间戳 `createddatetime`/`lastediteddatetime` 由上游或 client 补；UI 字段（relPos/icon/collapsed）一律不塞，走上游默认。
5. `add_task_in_flowtask(body)`。
6. **父链 dual-write**（若有父）：父子是双向的——子写了 `primaryParentId` 还不够，要把新 id 追加进父的 `childrenId`。读父现有 `childrenId`，append 新 id，调 `update_task_in_flowtask({id:parent, childrenId:[...]})`。
   > 待确认（实现期一次性核实）：若上游 `add_task` 在 child 带 `primaryParentId` 时**已自动**回写父 `childrenId`，则省掉这步。前端是显式 dual-write 的，默认按"要补写"实现。

**调用**：`allocate_task_ids_from_flowtask` → `add_task_in_flowtask` →（父链）`get_task_by_id_from_flowtask` + `update_task_in_flowtask`

**返回**：`{ success, task_id, title, parent_task_id?, message: "已在项目 X 下创建任务「…」" }`

---

### 2.2 `update_task` — 改任务（多字段一次改）

**描述（给 AI）**：修改一条已有任务的标题/备注/状态/时间/优先级等，可一次改多个字段。
只传想改的字段，未传的保持不变。**不能用本工具跨项目移动**（用 `move_task_to_project`）。

**参数**（除 `task_id` 外全部可选；至少传一个可改字段）

| 参数 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 必填，目标任务 |
| `title` | string | 新标题 |
| `note` | string | 新备注 |
| `done` | bool | 完成状态；置 true 时自动补 `completed_time=now`，置 false 时清空 |
| `doing` | bool | 是否进行中 |
| `acceptance_status` | enum `reviewing`/`done`/`wasted` | 验收状态，映射到上游 `done_quality`（仅 `done=true` 有意义）|
| `priority` | string\|null | 优先级 |
| `start_datetime` | string\|null | 时段开始（ISO/`null` 清空）|
| `end_datetime` | string\|null | 截止/DDL（ISO/`null` 清空）|

**行为**

1. `task_id` 必填；至少要带一个可改字段，否则报"无可改字段"。
2. `get_task_by_id_from_flowtask` 反查原 task → 取 `project_id` → owner 校验（拒绝改别项目的任务）。
3. 组装 patch：只放 AI 实际传入的字段（用"未传=不改"的语义，而非默认值覆盖）。映射：
   - `note`→`note`，`acceptance_status`→`done_quality`，`start_datetime`→`startdatetime`，`end_datetime`→`enddatetime`。
   - `done` 翻 true → 同时写 `completed_time=now`；翻 false → `completed_time=null`。
4. **闸门**：patch 里**强行不含 `project_id`**；`creator` 锁回 `original.creator`；**不开放改 `users`**（避免自我除名/越权，比路由层更严——路由层允许带 users 但 AI 工具直接不暴露这个口子）。
5. `update_task_in_flowtask(patch)`。

**调用**：`get_task_by_id_from_flowtask` + `update_task_in_flowtask`

**返回**：`{ success, task_id, updated_fields: ["title","done",...], message: "已更新任务「…」的 N 个字段" }`

---

### 2.3 `move_task_to_project` — 跨项目移动子树

**描述（给 AI）**：把一条任务（连同其子树）整体移动到另一个项目。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `task_id` | string | 是 | 要移动的任务（含其子树）|
| `target_project_id` | string | 是 | 目标项目 |

> 不暴露 `global_position`（画布坐标，AI 不该管落点；缺省让上游决定位置）。

**行为**

1. `get_task_by_id_from_flowtask(task_id)` → 取源 `project_id` → owner 校验**源**。
2. owner 校验**目标** `target_project_id`。
3. `move_task_to_project_in_flowtask(task_id, target_project_id)`（不传 `global_position`）。

**调用**：`get_task_by_id_from_flowtask` + `move_task_to_project_in_flowtask`

**返回**：`{ success, task_id, target_project_id, message: "已将任务移动到项目 X" }`

---

### 2.4 `delete_task` — 删除任务（软删，级联子树）

**描述（给 AI）**：软删除一条任务。**注意会级联删除它的整棵子树**（前置子任务一并删）。
不可恢复入口由产品侧管理。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `task_id` | string | 是 | 要删除的任务（及其子树）|

**行为**

1. `get_task_by_id_from_flowtask(task_id)` → 取 `project_id` → owner 校验。
2. `delete_task_in_flowtask(task_id)`。

**调用**：`get_task_by_id_from_flowtask` + `delete_task_in_flowtask`

**返回**：`{ success, task_id, message: "已删除任务「…」（含子树）" }`

> 危险性提示：描述里要把"级联子树 + 软删"讲清楚，让 AI 在删之前倾向于先 `show_task_tree_in_project`
> 确认范围、并向用户确认。工具层本身不弹确认（由对话上层的敏感确认/挂起机制兜底，见 `[[project_suspend_resume_dormant]]`）。

---

### 2.5 `reparent_task` —（可选，建议二期）同项目内改父子归属

**描述（给 AI）**：在**同一项目内**把一条任务挂到另一个父任务下（或脱离父成为根）。
跨项目请用 `move_task_to_project`。

**参数**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `task_id` | string | 是 | 要改父的任务 |
| `new_parent_task_id` | string\|null | 否（默认 `null`）| 新父；`null`=脱离父成为根 |

**行为（dual/triple-write，较重）**

1. 反查 `task` 与（若有）`new_parent`，确认三者同项目 + owner 校验。
2. 从**旧父**的 `childrenId` 移除 `task_id`（`update_task` 旧父）。
3. 设 `task.primaryParentId = new_parent_task_id`（`update_task` 自身）。
4. 把 `task_id` 追加进**新父**的 `childrenId`（`update_task` 新父）。

**调用**：`get_task_by_id_from_flowtask` ×(2~3) + `update_task_in_flowtask` ×(2~3)

> 列为二期：父子关系的一致性维护（多父/环、`childrenEdgeState`）比较微妙，且 `create_task`
> 已能覆盖"建新任务并挂父"的主诉求。reparent 现有任务属低频，先观察需求再做。

---

## 3. 注册与接线（与现有三工具同构，不写代码）

每个新工具落三处，照搬只读工具的模式：

1. **handler**：写在 `backend/agent/tool_system/flowtask/tools.py`，`async def xxx_handler(user_id, access_token, ...)`，
   末尾 `return truncate_tool_output(result)`，异常转 `{"success": False, "error": ...}`。
2. **register_tool**：在 `server.py` FlowTask 工具注册块里追加 `register_tool("/tools/planning", "xxx", {schema}, xxx_handler)`。
3. **execute_tool 派发**：在 `server.py` `execute_tool()` 的 `elif function_name == "xxx":` 分支里
   取 `access_token = get_user_access_token(user_id)`、抽参、调 handler。

并同步更新 `backend/tool_system/registry.py` 里 `PACKAGE_SYSTEM_PROMPTS["/tools/planning"]`
的"本包工具"清单（现在写死 3 个），补上这 5 个写工具的一句话说明，并强调：
- "前置"心智模型下，建议先 `show_task_tree_in_project` 看清结构再写；
- 删除会级联子树、要先确认；
- 跨项目用 `move_task_to_project`，同项目改父用 `reparent_task`，别拿 `update_task` 偷改 `project_id`。

---

## 4. 设计自检对照（呼应需求 §3）

- **AI 友好 / 参数少 / 有默认**：`create_task` 仅 2 个必填；`update_task` 除 id 全可选；时间/优先级都可 `null`。✅
- **不做 1:1 映射**：`allocate_task_ids` 折进 `create_task`；`update_task` 多字段合一；7 函数 → 5 工具。✅
- **安全边界**：不暴露删/建项目、不暴露改 `users`/`creator`、`type` 限两值、owner 校验在每个写 handler 重做、`update` 禁 `project_id`。✅
- **命名统一 / 返回精简**：参数统一 `*_datetime`、`task_id`/`project_id`；返回只回 `success`+标识+`message`，不回灌全量 JSON。✅
