# KV Cache / Context Cache 笔记（Flops 实战）

本文整理 Flops 在 **DashScope（百炼）OpenAI 兼容接口**上接入与验证 **上下文缓存（Context Cache / KV Cache 复用）**的经验：  
包含我们遇到的典型现象、如何用日志定位、哪些改动能快速提升稳定性，以及哪些误解最容易让排查走偏。

---

## 读完你应该能回答的问题

- **KV Cache 到底缓存了什么**？为什么它是“前缀命中”，不是“第 2 轮开始全免算”？
- **cache marker（`cache_control`）是什么**？它和命中计量（`cached_tokens`）是什么关系？
- 为什么同一条用户消息下的多步 agent（step1/2/3/4）会出现 **有时命中、有时不命中**？
- 我们在 Flops 的日志里如何判断：
  - **本步是否命中缓存**、命中多少（比例）
  - **前缀为什么对不上**（哪一段变了）
  - **TTFT（首包延迟）**大概是多少
- 不做“上下文压缩”的前提下，有哪些 **小改动就能提升缓存稳定性**？

---

## 1. 概念对齐：KV Cache、上下文缓存与“前缀”

### 1.1 KV Cache 是什么

模型在生成时会把注意力计算中的 Key/Value（KV）中间状态缓存起来，以便后续 token 复用。对 API 调用者而言，这通常表现为：

- 同一段提示词（prompt）在多次请求里重复出现时，供应商可能复用已算过的前缀；
- 账单/用量接口有时会给出类似 `cached_tokens` 的计量字段（不同供应商字段名不同）。

### 1.2 “命中缓存”不是“第 2 轮开始全免算”

在对话式 API 中，后续请求几乎总会在末尾追加新内容（新一轮 assistant/tool 输出等）。因此：

- **末尾新增的部分一定要重新算**；
- 能命中的通常是“从最开头开始的一段连续前缀”，也就是“前缀命中”。

这就是为什么我们更关心 **prompt 前缀是否稳定**，而不是关心“这是第几轮”。

---

## 2. cache marker（`cache_control`）是什么

某些供应商（含百炼）提供“显式上下文缓存”能力：客户端可以在消息内容块上打标，提示供应商把这段作为缓存锚点。

在 Flops 中我们使用的 marker 形状是：

```json
{ "cache_control": { "type": "ephemeral" } }
```

关键点：

- **marker 只表示“尝试参与显式缓存”**；
- 是否命中、命中多少仍由供应商决定，并以 `usage` 字段（如 `cached_tokens`）为准。

Flops 的注入逻辑见：`tools/dashscope_context_cache.py`。

---

## 3. Flops 当前做法（2026-03-25）

### 3.1 DashScope 显式缓存标记注入策略

Flops 对满足条件的 DashScope 模型默认注入显式 marker，当前最多使用两个位置：

- **首条 `system`**：标记其最后一个 `text` 块（利于长 system 前缀复用）
- **最后一条 `user`**：标记其最后一个 `text` 块（利于多轮前缀复用）

这样做的理由是：对话场景里最稳定、最有价值缓存的往往是“固定 system + 最近一轮用户指令及其之前的对话前缀”。

### 3.2 我们为什么会看到 step 内缓存波动

Flops 的 agent 回复通常不是“一次 LLM 调用”，而是一个 **工具循环**：step1/step2/... 每步都是一次新的 LLM 请求。

对缓存命中而言，多步 agent 有两个天然特点：

- **对话尾部持续增长**：每步都会 append 新的 assistant/tool 内容
- **system 可能重建**：system 里包含运行时简报（例如在线执行端、已打开工具包），这些字段在步与步之间可能变化

因此，“同一条用户消息下的多步请求”也可能出现：

- 某一步突然大命中（把上一轮长前缀几乎全复用）
- 下一步又变成 0（可能是供应商计量/调度波动，或系统前缀确实被打断）

---

## 4. 观测：我们如何用日志判断命中与差异

### 4.1 两类日志文件

当开启 `FLOPS_DEBUG_LLM_LOGS` 时（见 `config_sample.py` 注释），Flops 在 `logs/llm_logs_raw/` 下落两类文件：

- `chat_<request_id>_stepN_stream_*.json`：请求快照（messages/tools 等）
- `chat_<request_id>_stepN_stream_usage_*.json`：流式结束后的用量与缓存计量摘要

### 4.2 缓存命中相关字段（stream_usage）

在 `chat_*_stream_usage.json` 中：

- `context_cache.cached_tokens`：供应商认为“从缓存读到的前缀 token 数”
- `context_cache.cache_hit_ratio`：`cached_tokens / prompt_tokens`（Flops 侧计算）
- `context_cache.effect`：
  - `hit_cached_prefix`：`cached_tokens > 0`
  - `explicit_markers_sent_no_cache_metrics_or_miss`：已注入 marker，但本次 usage 未体现命中/创建（可能是 miss，也可能是供应商未吐出计量）

注意：`cached_tokens == 0` 并不总能推出“完全未命中”，因为不同供应商/不同路径的 usage 字段并不总一致。

### 4.3 “前缀哪里变了”的差异摘要（message diff）

我们在 `stream` 与 `stream_usage` 日志中都写入：

- `message_diff_from_prev_step`

它概括“本 step 的请求 messages 相对上一个 step 的差异”，用于快速判断：

- 是否是“仅在末尾追加”（前缀稳定）
- 是否从第 1 条就变了（常见是 system 变化）

### 4.4 TTFT：能否从日志看首 token 延迟

可以。`chat_*_stream_usage.json` 中的：

- `latency_ms.ttft_from_request_start`：从本次 HTTP 请求开始到收到首个流式输出（文本 chunk 或 tool delta）
- `latency_ms.ttft_from_step_start`：从该 step 进入流式 completion 到首个输出

注意：TTFT 反映的是“首个可见流式输出”，不是严格意义的“供应商侧首 token 生成时间”；但它足够用于产品层体验与链路排查。

---

## 5. 常见误区与排查顺序（强烈建议照此走）

### 5.1 先排“我们是不是自己把前缀弄变了”

最常见的前缀破坏源：

- **system 内含易变运行时信息**（在线执行端、默认执行端、工具包打开状态）
- **在线设备列表顺序抖动**（同一集合但顺序变了）
- **capabilities 列表顺序抖动**

Flops 本次已做的“低风险稳定化”：

- 在 `prompts.py` 的运行时简报渲染里对 **executors** 与 **capabilities** 做稳定排序
- 在 `server.py` 注入 runtime 简报时不再携带 `updated_at/last_heartbeat_at`（避免未来误注入）

### 5.2 再排“供应商侧波动 / 计量未吐出”

当你确认：

- step2 是 step3 的完整前缀（仅末尾追加）
- 但 step3/step4 的 `cached_tokens` 表现仍波动

此时更可能是：

- 供应商内部调度、缓存淘汰、统计口径差异导致的波动
- 或该调用路径未对外提供完整缓存读数

这类问题，继续在客户端“乱改 marker 位置”通常收益很小；更有效的是：

- 减少前缀抖动（提高可复用概率）
- 控制工具结果体积（减少每步新增的“必算尾巴”）
- 采样更多 run，统计命中率分布，而非只看单次现象

---

## 6. 不做上下文压缩的前提下，下一步还可以做什么（快速、可回滚）

以下建议按“投入小、收益大”排序：

1. **把 system 拆成两条**（稳定段 + 动态运行时简报）  
   让缓存 marker 只落在稳定段上（减少 system 首段抖动对前缀的破坏）。

2. **冻结同一次 run 内的 runtime snapshot**  
   同一轮用户请求的多 step 共享同一份 runtime 简报（除非确实需要在同一 run 内刷新），减少 step 间 system 漂移。

3. **减少 system 内的“无决策价值噪音”**  
   例如过于冗长的工具目录/说明块（尤其当它在每个 step 都会变化或顺序不稳定时）。

4. **把“设备上下线”保留，但限制其变化面**  
   例如仅展示 device_name + device_id + workspace_root + 能力摘要；避免把瞬态的心跳时间等细节塞进 system。

---

## 7. 实验记录模板（给同事复现用）

当你要复现/对比缓存稳定性时，建议每次跑完把以下信息贴到实验记录里：

- `request_id`、`conversation_id`、模型名
- 每 step 的：
  - `prompt_tokens / completion_tokens`
  - `cached_tokens / cache_hit_ratio / effect`
  - `message_diff_from_prev_step`（尤其是 `system_message_changed`）
  - `ttft_from_step_start`（体验层最敏感）

然后回答两个问题：

- 命中发生在“前缀稳定且仅追加”的 step 上吗？
- 若是，仅追加仍不命中：是否属于供应商侧波动（需要更多样本）？

---

## 8. 相关代码入口（便于维护）

| 主题 | 路径 |
|------|------|
| DashScope 显式 marker 注入 | `tools/dashscope_context_cache.py` |
| 主对话流式与 step 日志 | `server.py`（`chat_*_stream` / `chat_*_stream_usage` 写入） |
| 运行时简报渲染（executor 列表/能力排序） | `prompts.py`（`format_runtime_context_for_llm`） |
| usage 解析与缓存字段提取 | `tools/usage_metering.py` |
| 用量/参考价整体体系 | `docs/devdoc/usage-stats.md` |
| SSE/流式协议 | `docs/devdoc/STREAMING-FORMAT.md`、`docs/devdoc/CHAT-REQUEST-WALKTHROUGH.md` |

