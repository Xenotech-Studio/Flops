# 用量与参考价统计

本文说明 Flops **token 用量**与**美元参考价**在**服务端如何累计、合并、持久化**，以及**改价格表、改展示用汇率**后对已存数据的影响。  
**客户端长什么样、用量显示在顶栏还是消息旁**，因产品形态（Web / Desktop / 其他嵌入方）而异，**不由本文规定**；下文仅在必要时用 **Flops Web** 与共享包 **`flops-chat-ui`** 作**示例**，避免与「系统语义」混淆。

**注意**：所有「金额」均为**本地目录价估算**，**不是**供应商真实账单；API 中的 `pricing_note` 与各处说明与此一致。

### 本文涵盖的议题（对照）

| 议题 | 见章节 |
|------|--------|
| 主对话与工具内「迷你」LLM、`by_model`、流式 `include_usage` | §2 |
| 改价格表后，历史会话与按日汇总**会不会重算** | §3、§4.1 |
| 展示用人民币 / 汇率（与后端美元存根的关系） | §4.2 |
| 用户偏好「是否显示用量」等（仅影响展示） | §4.3 |
| 用户级 Redis 按日、按月与 `GET /api/user/usage-summary` | §5 |
| 共享 UI 包能做什么（不规定各端布局） | §6 |

---

## 1. 我们统计什么

| 维度 | 说明 |
|------|------|
| **Token 数** | `prompt_tokens` / `completion_tokens`（及 `total_tokens`），可按模型汇总 **`by_model`**。 |
| **美元参考价** | `estimated_cost_usd`：用代码里的 **`MODEL_PRICE_REFERENCE`**（`server.py`，$/百万 tokens）对 token 数做乘法估算。 |
| **会话级累计** | 对话对象上的 **`usage_stats`**：多轮对话、多步 agent 循环的累计。 |
| **单次 run** | **`usage_runs`**：每一轮用户发送/重答对应一次 HTTP 请求的用量快照，供客户端按「本轮」展示（**如何展示由客户端决定**）。 |
| **用户级汇总** | 按 **UTC 日历日 / 月** 聚合到 Redis（`tools/usage_aggregation.py`），供需要账户级统计的界面调用（例如设置里的用量页、菜单等，**具体页面因客户端而异**）。 |

### 1.1 数据从哪来、客户端怎么用（示例：Flops Web）

服务端在对话与流式事件里下发的字段（如 `usage_stats`、`usage_runs`、`type: usage`）对**各客户端一致**。  
**Flops Web** 当前做法示例：在聊天页某处展示会话累计、在助手消息区域展示本轮摘要、在设置页拉 `GET /api/user/usage-summary`——**仅为一种产品布局**，其它端可以完全不同，只要消费同一套 API / 字段即可。

---

## 2. 主对话 LLM 与工具内「迷你」LLM

- **主循环**（每步 `litellm.completion` 流式）：在 `server.py` 的 agent 循环里解析 chunk 上的 `usage`，写入 **`ConversationUsageTracker`**，再合并进会话 **`usage_stats`**。
- **工具内辅助调用**（网页阅读、搜索筛选等）：通过 **`ContextVar`** 拿到同一个 tracker，用 **`report_llm_usage(logical_model_id, usage)`** 把用量记到**同一次 HTTP 请求**里；辅模型 id 与主模型同供应商时可能映射为「小模型」（例如部分场景下的 **qwen-turbo**）。
- **流式用量**：对 OpenAI 兼容栈会传 **`stream_options: { include_usage: true }`**（含 **dashscope / minimax** 等），避免主对话步拿不到 `usage`、统计里只剩工具侧小模型的问题。具体见 `tools/usage_metering.py` 中 **`stream_extra_kwargs_for_usage`**。
- **若曾出现「主模型是 qwen-plus、统计里却只有 qwen-turbo」**：通常是主对话流式末包未带 `usage`，而工具内辅模型通过 `report_llm_usage` 仍能记入；启用上述 `include_usage` 后，主步应与辅步一并进入 **`by_model`**。

---

## 3. 价格表与「合并」时如何重算美元参考价

核心函数：**`merge_usage_stats`**（`tools/usage_metering.py`）。

- 合并时先把 **历史与增量**的 **token 数**（含 `by_model`）**相加**。
- 再对**合并后的**每个模型，用**传入的** `model_price_reference`（通常即当前进程的 **`MODEL_PRICE_REFERENCE`**）**重新计算** `estimated_cost_usd`。
- 因此：**token 量是历史事实**；**美元参考价**在**每一次合并**时都是按**当时使用的价格表**算出来的。

---

## 4. 改价、改代码之后，历史记录怎么变？

### 4.1 美元目录价（`MODEL_PRICE_REFERENCE`）

- **会话**：只要**再次发生合并**（例如同一会话里**新的一轮聊天结束**并写回 `usage_stats`），累计的 **token 不变**，**整段累计的 `estimated_cost_usd` 会按「当前代码里的价格表」整体重算**。
- **仅查看、不再产生新请求**：Redis / 对话里**上次写入的** `estimated_cost_usd` **不会自动更新**，仍是**上次合并时**按当时价格表算的结果。
- **按日 Redis 键**（`flops_usage_v1:day:...`）：**某一天**的键只在**当天仍有新用量写入**时继续 merge；**已过去的日期**不会因为你在今天改价而自动重算，除非日后做离线重算或当天再次有写入（一般自然日不会）。

### 4.2 人民币 / 展示用汇率（与后端存根）

- 后端主要存 **美元参考**；**人民币**一般由**各客户端**用本地常量（如 Web 的 **`USD_TO_CNY_FIXED`**）对**已给出的美元数**做**展示时换算**，不单独存「历史汇率」。
- **改展示用汇率并部署后**，同一笔历史美元数在 UI 上的 **¥ 往往会按新汇率显示**（除非某端改为存历史汇率或改逻辑）。

### 4.3 用户偏好（仅影响展示）

- 例如 **「是否在对话里显示 token」**、**币种展示方式** 等：只影响 **是否渲染**、**如何格式化**，**不改变**服务端已写入的 `usage_stats` 与用户级 Redis 累计。  
- 具体选项名称、入口以**各客户端**为准。

---

## 5. 用户级用量汇总 API

- **累加**：每次聊天请求结束，把本次请求用量快照累加到 **UTC** 当日、当月键（`accumulate_user_usage_for_request`）。
- **查询**：`GET /api/user/usage-summary`（天数参数等）读取最近若干 **UTC 日** 的 Redis 数据并汇总；说明字段含 **时区**与 **pricing 语义**。

---

## 6. 共享 UI 包 `flops-chat-ui`（可选）

仓库中的 **`flops-chat-ui`** 提供 **`MarkdownContent`**、**`UsageHoverTooltip`** 等，便于在 React 宿主中展示 Markdown 与悬停详情；**是否采用、放在顶栏还是气泡旁，由嵌入方决定**。  
若使用 **`UsageHoverTooltip`**，触发器与面板的基类名、包内样式见该包中的 CSS；**宿主仍可传 `className` 做各产品自己的排版**。

---

## 7. 相关代码入口（便于维护）

| 区域 | 路径 |
|------|------|
| 价格表、合并写回会话 | `server.py`（`MODEL_PRICE_REFERENCE`、`merge_usage_stats`） |
| 用量解析、tracker、流式参数 | `tools/usage_metering.py` |
| 用户按日/月聚合 | `tools/usage_aggregation.py` |
| Web 侧格式化（**示例客户端**） | `FlopsWeb/src/utils/formatUsage.js`、`usageDisplay.js` 等 |
| 共享 React 组件（**可选**） | `FlopsWeb/src/flops-chat-ui/`（与 Desktop 等可各自 vendoring） |

---

## 8. 延伸阅读

- 流式事件中的 **`type: usage`** 与对话字段更新，与 **chat_v2** 行为一并见 [STREAMING-FORMAT.md](./STREAMING-FORMAT.md)、[chat_request_walkthrough.md](./chat_request_walkthrough.md)。
