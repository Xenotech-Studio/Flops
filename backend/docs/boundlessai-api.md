# BoundlessAI API 文档

本文档整理自 BoundlessAI 平台接口说明，便于后续接入为模型供应商时参考。  
**Base URL**: `http://tokenapi.boundlessai.tech`

---

## 通用说明

- **认证**：所有请求需在 HTTP 头中携带 `Authorization: Bearer YOUR_API_KEY`
- **Trace ID**：响应头中包含 `x-siliconcloud-trace-id`，用于日志与排查
- **模型列表**：可用模型会动态更新，需以平台文档或控制台为准（文末附当前列表）

---

## 1. 对话（OpenAI 兼容）

创建聊天对话，模型根据历史生成回复。兼容 OpenAI Chat Completion 格式。

**端点**: `POST /v1/chat/completions`

### 请求 Body

| 参数 | 类型 | 必选 | 描述 |
|------|------|------|------|
| model | string | 是 | 模型名称，如 `Pro/zai-org/GLM-4.7` |
| messages | array | 是 | 消息列表，长度 1–10 |
| max_tokens | integer | 否 | 最大生成 token 数，需满足 输入 + max_tokens ≤ 上下文窗口，示例：4096 |
| temperature | number | 否 | 随机性，范围 [0, 2]，示例：0.7 |
| top_p | number | 否 | 核采样，示例：0.7 |
| stream | boolean | 否 | 为 true 时以 SSE 流式返回，示例：false |
| stop | array | 否 | 最多 4 个停止序列 |
| n | integer | 否 | 每条输入生成几条回复，示例：1 |
| reasoning_effort | string | 否 | 思考/非思考模式，部分模型支持 |
| max_reasoning_tokens | integer | 否 | 思维链最大 token，范围 [128, 32768]，示例：4096 |
| min_p | number | 否 | 概率过滤阈值，仅 Qwen3，范围 [0, 1]，示例：0.05 |
| top_k | integer | 否 | 示例：50 |
| repetition_penalty | number | 否 | 示例：0.5 |
| response_format | object | 否 | 指定输出格式 |
| tools | array | 否 | 可调用工具列表，仅支持函数，最多 128 个 |

### 响应示例

```json
{
  "id": "019bdaa55225ef854b320e9b838f77ce",
  "object": "chat.completion",
  "created": 1768899826,
  "model": "Pro/zai-org/GLM-4.7",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "你好！...",
        "reasoning_content": "..."
      },
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 15,
    "completion_tokens": 1540,
    "total_tokens": 1555,
    "completion_tokens_details": { "reasoning_tokens": 1190 },
    "prompt_tokens_details": { "cached_tokens": 0 },
    "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 15
  },
  "system_fingerprint": ""
}
```

---

## 2. 对话（Anthropic 兼容）

创建聊天对话，兼容 Anthropic Messages API 格式。

**端点**: `POST /v1/messages`

### 请求 Body

| 参数 | 类型 | 必选 | 描述 |
|------|------|------|------|
| model | string | 是 | 模型名称，如 `Pro/zai-org/GLM-4.7` |
| messages | array | 是 | 消息列表，长度 1–10 |
| system | string | 否 | 系统提示词 |
| max_tokens | integer | 否 | 停止前最大生成 token，示例：8192 |
| temperature | number | 否 | 随机性 [0, 2]，示例：0.7 |
| top_p | number | 否 | 核采样 [0.1, 1]，示例：0.7 |
| stream | boolean | 否 | 为 true 时 SSE 流式，示例：true |
| stop_sequences | array | 否 | 自定义停止序列 |
| top_k | integer | 否 | 范围 [0, 50]，示例：50 |
| tools | array | 否 | 工具定义：name、description（推荐）、input_schema（JSON Schema） |
| tool_choice | object | 否 | 工具使用策略：auto、tool、none |

### 响应示例

```json
{
  "id": "msg_T15jjp718fACotrwiLp3KwVu",
  "type": "message",
  "role": "assistant",
  "model": "Pro/zai-org/GLM-4.7",
  "content": [
    { "type": "thinking", "thinking": "...", "signature": "tvshsltrjs" },
    { "type": "text", "text": "Hello! I'm GLM, trained by Z.ai. How can I assist you today?" }
  ],
  "stop_reason": "end_turn",
  "stop_sequence": null,
  "usage": {
    "input_tokens": 6,
    "output_tokens": 215
  }
}
```

---

## 3. 嵌入（Embeddings）

生成输入文本的嵌入向量。

**端点**: `POST /v1/embeddings`

### 请求 Body

| 参数 | 类型 | 必选 | 描述 |
|------|------|------|------|
| model | string | 是 | 模型名称，如 `BAAI/bge-large-zh-v1.5` |
| input | string / array | 是 | 单条字符串、token 数组、字符串数组或批量数组，长度不超过模型 max token |
| encoding_format | string | 否 | 返回格式：`float`、`base64`，示例："float" |
| dimensions | integer | 否 | 输出维度，仅 Qwen/Qwen3 系列支持，示例：1024 |

### 响应示例

```json
{
  "object": "list",
  "model": "BAAI/bge-large-zh-v1.5",
  "data": [
    {
      "object": "embedding",
      "embedding": [0.123, -0.456, ...],
      "index": 0
    }
  ],
  "usage": {
    "prompt_tokens": 10,
    "total_tokens": 10
  }
}
```

---

## 4. 重排序（Rerank）

按与查询的相关性对文档列表重排序。

**端点**: `POST /v1/rerank`

### 请求 Body

| 参数 | 类型 | 必选 | 描述 |
|------|------|------|------|
| model | string | 是 | 模型名称，如 `BAAI/bge-reranker-v2-m3` |
| query | string | 是 | 搜索查询 |
| documents | array | 是 | 待重排文档，目前仅支持字符串列表，长度 ≥ 1 |
| instruction | string | 否 | 重排指令，仅 Qwen/Qwen3-Reranker 系列 |
| top_n | integer | 否 | 返回最相关文档/索引数量 |
| return_documents | boolean | 否 | false 不返回文档文本，true 返回 |
| max_chunks_per_doc | integer | 否 | 单文档最大 chunk 数，部分模型支持 |
| overlap_tokens | integer | 否 | 分块重叠 token 数，部分模型支持，≤ 80 |

### 响应示例

```json
{
  "id": "a2b3c4d5e6f7g8h9i0j1",
  "results": [
    { "index": 0, "document": { "text": "apple" }, "relevance_score": 0.95 },
    { "index": 2, "document": { "text": "fruit" }, "relevance_score": 0.62 }
  ],
  "meta": [
    { "tokens": { "input_tokens": 10, "output_tokens": 5 } }
  ]
}
```

---

## 模型列表（参考）

以下为文档提供时的模型 ID 列表，实际以平台为准。

| 序号 | 模型 ID | 说明 |
|------|---------|------|
| 1 | Pro/MiniMaxAI/MiniMax-M2.5 | MiniMax 最新 |
| 2 | Pro/zai-org/GLM-5 | GLM 系列最新 |
| 3 | Pro/moonshotai/Kimi-K2.5 | Kimi 最新 |
| 4 | Pro/zai-org/GLM-4.7 | GLM 4.7 |
| 5 | deepseek-ai/DeepSeek-V3.2 | DeepSeek V3.2 |
| 6 | Pro/deepseek-ai/DeepSeek-V3.2 | DeepSeek V3.2 Pro |
| 7 | deepseek-ai/DeepSeek-V3.1-Terminus | DeepSeek V3.1 Terminus |
| 8 | Pro/deepseek-ai/DeepSeek-V3.1-Terminus | DeepSeek Pro 版 |
| 9 | Qwen/Qwen3.5-397B-A17B | Qwen 3.5 397B |
| 10 | Qwen/Qwen3.5-122B-A10B | Qwen 3.5 122B |
| 11 | Qwen/Qwen3.5-35B-A3B | Qwen 3.5 35B |
| 12 | Qwen/Qwen3.5-27B | Qwen 3.5 标准版 |
| 13 | Qwen/Qwen3.5-9B | Qwen 3.5 轻量版 |
| 14 | Qwen/Qwen3.5-4B | Qwen 3.5 微量型 |
| 16 | deepseek-ai/DeepSeek-R1 | DeepSeek R1 |
| 17 | Pro/deepseek-ai/DeepSeek-R1 | DeepSeek R1 Pro |
| 18 | deepseek-ai/DeepSeek-V3 | DeepSeek V3 |
| 19 | Pro/deepseek-ai/DeepSeek-V3 | DeepSeek V3 Pro |
| 20 | Pro/MiniMaxAI/MiniMax-M2.1 | MiniMax M2.1 |
| 21 | stepfun-ai/Step-3.5-Flash | Step 系列 |
| 23 | moonshotai/Kimi-K2-Thinking | Kimi K2 推理版 |
| 24 | Pro/moonshotai/Kimi-K2-Thinking | Kimi K2 Pro |
| 25 | zai-org/GLM-4.6 | GLM 4.6 |
| 26 | Kwaipilot/KAT-Dev | KAT 开发版 |
| 40 | moonshotai/Kimi-K2-Instruct-0905 | Kimi K2 Instruct |
| 41 | Pro/moonshotai/Kimi-K2-Instruct-0905 | Pro 版 |
| 42 | Qwen/Qwen3-Next-80B-A3B-Instruct | Qwen Next Instruct |
| 43 | Qwen/Qwen3-Next-80B-A3B-Thinking | Qwen Next 推理版 |
| 44 | inclusionAI/Ring-flash-2.0 | Ring 系列 |
| 45 | inclusionAI/Ling-flash-2.0 | Ling 系列 |
| 46 | inclusionAI/Ling-mini-2.0 | Ling 迷你版 |
| 50 | tencent/Hunyuan-MT-7B | 腾讯混元 MT |
| 51 | ByteDance-Seed/Seed-OSS-36B-Instruct | 字节 |
| 54 | zai-org/GLM-4.5V | GLM 多模态 |
| 55 | zai-org/GLM-4.5-Air | GLM 轻量版 |
| 57 | Qwen/Qwen3-Coder-30B-A3B-Instruct | Qwen Coder |
| 58 | Qwen/Qwen3-Coder-480B-A35B-Instruct | Qwen Coder |
| 59 | Qwen/Qwen3-30B-A3B-Thinking-2507 | Qwen 推理版 |
| 60 | Qwen/Qwen3-30B-A3B-Instruct-2507 | Qwen Instruct |
| 61 | Qwen/Qwen3-235B-A22B-Thinking-2507 | Qwen 推理 |
| 62 | Qwen/Qwen3-235B-A22B-Instruct-2507 | Qwen Instruct |
| 64 | baidu/ERNIE-4.5-300B-A47B | 百度文心 |
| 65 | tencent/Hunyuan-A13B-Instruct | 腾讯混元 A13B |
| 66 | deepseek-ai/DeepSeek-R1-0528-Qwen3-8B | DeepSeek R1 蒸馏版 |
| 67 | Qwen/Qwen3-32B | Qwen 3 标准版 |
| 68 | Qwen/Qwen3-14B | Qwen 3 轻量版 |
| 69 | Qwen/Qwen3-8B | Qwen 3 微型版 |
| 77 | THUDM/GLM-Z1-32B-0414 | GLM Z1 |
| 78 | THUDM/GLM-4-32B-0414 | GLM 4 |
| 79 | THUDM/GLM-Z1-9B-0414 | GLM Z1 轻量 |
| 80 | THUDM/GLM-4-9B-0414 | GLM 4 轻量 |
| 82 | Qwen/QwQ-32B | QwQ 推理模型 |
| 85 | deepseek-ai/DeepSeek-R1-Distill-Qwen-32B | R1 蒸馏 Qwen |
| 86 | deepseek-ai/DeepSeek-R1-Distill-Qwen-14B | R1 蒸馏 Qwen |
| 87 | deepseek-ai/DeepSeek-R1-Distill-Qwen-7B | R1 蒸馏 Qwen |
| 88 | deepseek-ai/DeepSeek-V2.5 | DeepSeek V2.5 |
| 97 | Qwen/Qwen2.5-Coder-32B-Instruct | Qwen2.5 Coder |
| 100 | Qwen/Qwen2.5-72B-Instruct-128K | Qwen2.5 超长上下文 |
| 101 | Qwen/Qwen2.5-72B-Instruct | Qwen2.5 超大杯 |
| 103 | Qwen/Qwen2.5-32B-Instruct | Qwen2.5 中杯 |
| 104 | Qwen/Qwen2.5-14B-Instruct | Qwen2.5 小杯 |
| 105 | Qwen/Qwen2.5-7B-Instruct | Qwen2.5 轻量 |
| 106 | Qwen/Qwen2.5-Coder-7B-Instruct | Qwen2.5 Coder 轻量 |
| 107 | internlm/internlm2_5-7b-chat | internlm |
| 108 | Qwen/Qwen2-7B-Instruct | Qwen2 轻量 |
| 109 | THUDM/glm-4-9b-chat | GLM4 对话版 |
| 112 | LoRA/Qwen/Qwen2.5-32B-Instruct | LoRA 微调版 |
| 113 | LoRA/Qwen/Qwen2.5-14B-Instruct | LoRA 微调版 |
| 114 | Pro/Qwen/Qwen2.5-Coder-7B-Instruct | Pro 版 |
| 116 | Pro/Qwen/Qwen2.5-7B-Instruct | Pro 版 |
| 118 | LoRA/Qwen/Qwen2.5-72B-Instruct | LoRA 微调版 |
| 119 | Pro/Qwen/Qwen2-7B-Instruct | Pro 版 |
| 120 | LoRA/Qwen/Qwen2.5-7B-Instruct | LoRA 微调版 |
| 121 | Pro/THUDM/glm-4-9b-chat | Pro 版 |

---

*文档说明：通用说明中平台文档写的是「SiliconFlow 官方文档」，实际接口域名为 boundlessai，以 BoundlessAI 控制台/文档为准。*
