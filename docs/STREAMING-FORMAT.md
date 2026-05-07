# 对话流式输出格式说明

各聊天前端（Web、移动端、桌面端、微信助手等）对接「发送消息 → 流式接收回复」时，应统一按本格式解析，以便表现一致。

## 传输方式

- **协议**：SSE（Server-Sent Events）
- **Content-Type**：`text/event-stream`
- **每条推送**：一行 `data: <JSON>`，以 `\n\n` 结尾。JSON 为 UTF-8 编码。

**FlopsWeb** 默认使用 **`/api/conversations/{id}/chat_v2`**：agent 循环在后台与 HTTP 连接解耦，支持多订阅与刷新后恢复；核心机制见 [chat-v2-streaming.md](./chat-v2-streaming.md)。兼容路径 **`/chat`** 仍在一次 HTTP 响应内直接跑生成器（桌面端等未升级的客户端可继续使用）。

## 通用字段约定

- **`type`**：事件类型（见下表）。无 `type` 的为「文本内容块」。
- **`done`**：若存在且为 `true`，表示本轮流式输出结束（正常结束、取消或错误）。
- **`content`**：本次推送的文本片段（仅文本块或结束块中有）。
- **`error`**：仅错误结束时存在，为错误信息字符串。

---

## 事件类型与 payload

### 1. 文本内容块（流式正文）

无 `type` 字段，用于逐字/逐段输出模型回复正文。

| 字段 | 类型 | 说明 |
|------|------|------|
| `content` | string | 本 chunk 的文本内容 |
| `done` | boolean | 固定为 `false` |

**示例**：`{"content": "你好", "done": false}`

---

### 2. 正常结束

表示本轮回复已完整输出，无更多内容。

| 字段 | 类型 | 说明 |
|------|------|------|
| `content` | string | 一般为 `""` |
| `done` | boolean | `true` |

**示例**：`{"content": "", "done": true}`

---

### 3. 错误结束

表示本轮因服务端错误终止。

| 字段 | 类型 | 说明 |
|------|------|------|
| `content` | string | 一般为 `""` |
| `error` | string | 错误信息，可展示给用户 |
| `done` | boolean | `true` |

**示例**：`{"content": "", "error": "LITELLM_OPENROUTER_API_KEY 未设置...", "done": true}`

---

### 4. 用户取消

用户在本轮中途取消生成。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"cancelled"` |
| `done` | boolean | `true` |

**示例**：`{"type": "cancelled", "done": true}`

---

### 5. 思考中（步骤开始）

模型即将开始新一轮推理（或正在推理），尚未产出最终正文或工具调用。前端可展示「思考中」等状态。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"thinking"` |

**示例**：`{"type": "thinking"}`

---

### 6. 检查工具调用（非流式分支）

在非流式调用 LLM 前发送，表示正在判断是否会有 tool_calls。前端可展示「检查工具」或与「思考中」合并展示。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"checking_tools"` |

**示例**：`{"type": "checking_tools"}`

---

### 7. 工具开始执行

某个工具即将或正在执行，前端可展示「正在执行 xxx 工具」及可选参数摘要。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"tool_start"` |
| `tool_name` | string | 工具名称 |
| `arguments` | string | 调用参数（通常为 JSON 字符串，可能较长） |

**示例**：`{"type": "tool_start", "tool_name": "get_weather", "arguments": "{\"city\": \"北京\"}"}`

---

### 8. 工具流式输出（可选）

部分工具在执行过程中会流式返回中间结果（如长日志）。前端可增量展示或仅显示「执行中」。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"tool_stream"` |
| `tool_name` | string | 工具名称 |
| `chunk` | string | 本段流式内容 |

**示例**：`{"type": "tool_stream", "tool_name": "local_cursor_agent", "chunk": "..."}`

#### local_cursor_agent（Cursor Agent）的特殊说明

当 Agent 使用 **local_cursor_agent** 在本地执行端上跑 Cursor CLI 做代码/项目分析时，后端有单独处理，前端需注意：

- **流式输出**：该工具会在执行过程中持续推送大量 `tool_stream` 事件（`tool_name` 为 `"local_cursor_agent"`），`chunk` 为 Cursor 的增量输出。前端应把这些 chunk 按顺序拼接并在工具气泡内实时展示（例如「回答」区域），而不是等 `tool_result` 再一次性显示。
- **耗时**：任务可能持续 1～5 分钟甚至更久，后端对该工具的超时时间（如 300 秒）长于普通工具。前端应允许长时间处于「正在执行 local_cursor_agent」状态，避免短超时误判为失败。
- **结束方式**：
  - 正常：任务完成后会发 `tool_result`，`result` 中通常有 `success: true` 或包含 Cursor 的完整输出摘要。
  - 用户取消：若用户在本轮点击停止，会先收到 `tool_result`（可能含 `success: false`, `error: "Cancelled by user"`），随后可能收到 `cancelled` 等结束事件；后端也会在错误信息中提示「若未主动点击停止，可能是执行时间较长导致超时，请重试」。
  - 流式空闲/总时长到：若长时间无新 chunk 或超过最大时长，后端会结束流式等待并返回一条带 `note` 的 result（如提示「Stream ended after idle timeout; output may be truncated」）。前端应把此类结果视为「输出可能不完整」，并提示用户可重试以获取完整报告。
- **展示建议**：主 Agent 的最终回复会避免大段复述 Cursor 已输出的内容；用户可在工具气泡中查看 Cursor 的完整回答，前端宜突出该工具气泡内的流式内容区域。

---

### 9. 工具执行结果

工具执行完毕，返回结果给模型。前端可展示「xxx 工具执行完成」或结果摘要；完整结果通常已写入对话历史，步结束后会通过消息列表更新。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"tool_result"` |
| `tool_name` | string | 工具名称 |
| `result` | any | 工具返回值（多为 object 或 string，由具体工具决定） |

**示例**：`{"type": "tool_result", "tool_name": "get_weather", "result": {"temp": 25, "desc": "晴"}}`

---

### 10. 步骤完成

当前 Agent 步骤结束（本步可能执行了多个工具）。前端应刷新当前对话的消息列表（因服务端已把本步的 assistant/tool 消息写入），并可将「思考中/工具执行中」状态复位，等待下一段正文或下一步。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"step_complete"` |

**示例**：`{"type": "step_complete"}`

**前端建议**：收到 `step_complete` 后重新拉取或合并消息列表，再根据是否还有后续流式内容决定是否继续显示「思考中」。

---

### 11. 安全审查说明（仅部分工具）

某些敏感工具（如本地命令执行）会先发一条「审查说明」，告知用户将要执行的内容及风险，不要求前端弹窗确认；确认由后续 `safety_confirmation_required` 或服务端逻辑处理。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"safety_review"` |
| `tool_name` | string | 工具名称 |
| `review` | object | 审查结果，可能包含 `decision`、`reason`、`advice`、`matched_rules` 等 |

**示例**：`{"type": "safety_review", "tool_name": "run_local_command", "review": {"decision": "need_confirm", "reason": "...", "advice": "..."}}`

---

### 12. 需用户确认的敏感操作

表示服务端在等待用户在前端对某次敏感操作（如执行命令）做出「同意/拒绝」。前端应展示命令内容与审查信息，并提供确认/拒绝入口；用户操作通过指定 API 回传，流会在此阻塞直到超时或用户选择。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"safety_confirmation_required"` |
| `tool_name` | string | 工具名称 |
| `review_id` | string | 本次审查 ID，确认/拒绝 API 会用到 |
| `command` | string | 待执行的命令（展示用） |
| `cwd` | string | 工作目录（展示用） |
| `review` | object | 审查详情（与 `safety_review` 的 `review` 结构一致） |
| `requires_confirmation` | boolean | 固定 `true` |

**示例**：`{"type": "safety_confirmation_required", "tool_name": "run_local_command", "review_id": "abc123", "command": "rm -rf /tmp/x", "cwd": "/home/user", "review": {...}, "requires_confirmation": true}`

---

### 13. 对话用量（累计 token 与参考价）

在本轮流式结束前（通常在 `done: true` 之前），服务端可能推送一条 **本对话累计** 的用量摘要，便于展示「本轮结束后」的统计。完整累计仍以 **`GET /api/conversations/{id}`** 返回的对话对象中的 `usage_stats` 为准。

| 字段 | 类型 | 说明 |
|------|------|------|
| `type` | string | `"usage"` |
| `conversation_id` | string | 对话 ID |
| `usage_stats` | object | 见下表 |
| `usage_run` | object \| null | 可选；**仅本次 HTTP 请求** 对应的一条 run 记录（与 Redis `usage_runs` 末项一致），便于前端在流式结束前更新「本段」用量 |

`usage_stats` 常见字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `prompt_tokens` | number | 累计输入 tokens |
| `completion_tokens` | number | 累计输出 tokens |
| `total_tokens` | number | 累计总 tokens（各步之和，可能与 prompt+completion 一致） |
| `estimated_cost_usd` | number | 按服务端本地 **参考价目表** 估算的美元成本（非供应商实时账单） |
| `by_model` | object | 按 **逻辑模型 id**（如 `openrouter/...`、`minimax/...`、`dashscope/...`、`boundlessai/...`）分列的 tokens 与 `estimated_cost_usd` |

若某供应商在流式响应中未返回 `usage`，该步无法计入 token，参考价也会相应缺失。未在价目表中的模型按 0 美元参考价处理。

**`usage_run`（单次发送/重新回答）** 常见字段：`run_id`、`completed_at`、`regenerate`、`after_user_index`、`last_message_index`（对应该轮结束后消息列表中最后一条的下标，便于与 assistant 气泡对齐）、`usage`（形状同累计中的单段，含 `prompt_tokens` / `completion_tokens` / `by_model` / `estimated_cost_usd`）。完整历史在 **`GET /api/conversations/{id}`** 的 **`usage_runs`** 数组中。

**编辑用户消息后重新生成**：`POST .../chat` 或 `chat_v2` 在 **`regenerate: true`** 且带 **`after_user_index`** 时，若请求体中**同时包含 `message`**（格式与正常发消息相同：字符串或多模态 content 数组），服务端会先截断到该条 user（含），再用 **`message` 覆盖该条 user 的正文**（并视情况重建附件 isMeta），然后流式生成新的 assistant 回复。不传 `message` 时行为与原先「仅重新回答」一致。

**示例**：`{"type": "usage", "conversation_id": "...", "usage_stats": {...}, "usage_run": {...}}`

---

## 事件顺序（典型一轮）

1. 若干 `thinking` / `checking_tools`（可选）
2. 若干 **文本内容块** `{ content, done: false }`
3. 若本步有工具调用：
   - `tool_start` →（可选）`tool_stream`、`safety_review`、`safety_confirmation_required` → `tool_result`；可多组
   - 然后 `thinking`（下一步）→ `step_complete`
   - 若下一步仍无最终回复，重复 1–3
4. 最终：可选 **`usage`**（累计用量）→ **正常结束** `{ content: "", done: true }`，或 **错误结束** `{ error, done: true }`，或 **取消** `{ type: "cancelled", done: true }`

---

## 前端实现建议

- **有 `type` 的事件**：按 `type` 分支，更新 UI 状态（思考中、工具名、步骤完成等）。
- **无 `type` 且 `done === false`**：视为正文 chunk，追加到当前回复缓冲区并渲染。
- **`done === true`**：结束本轮；若有 `error` 则展示错误；若是 `cancelled` 则展示取消。
- **`step_complete`**：重新拉取或合并消息列表，避免与流式正文或工具结果重复/错位；必要时用 `flushSync`（React）等保证状态先更新再渲染。

实现细节（如确认/拒绝 API 路径、review_id 用法）以服务端实际接口为准；本页仅约定流式 SSE 的 `data` JSON 形状与语义。
