---
title: LLM 调用链路与供应商接入点
group: 模型与供应商
order: 1
section: contribute
---

# LLM 调用链路与供应商接入点

本文是给改 Flops 代码的人看的：一次补全从对话内核到真正发出 HTTP，每一步落在哪里，以及所有按供应商分流的地方。接一家新供应商时，对照第五节的清单逐条确认。

> 行号以本文写作时的 master 为准。若对不上，按文中给出的函数名搜索。

## 一、完整调用路径

```
用户发消息
 └ POST /api/conversations/{cid}/chat_v2               server.py
    └ chat_dispatch.py:222  (瘦包装)
       └ _flops_llm_client                              server.py:10308
          └【flops_agent 内核】
            runner.drive():189 → loop():268 → run_step():315
              → stream_llm():394 → before_llm_call():469
              → runtime.llm.acompletion(**request):470   ← 内核唯一的 LLM 出口
                 └【产品 seam】_FlopsLLMStreamClient.acompletion  server.py:2648
                    ├ _sanitize_wire（后端无关）
                    ├ 后端分流（flops_backend sentinel）
                    ├ _litellm_stream → litellm.acompletion   ★ 默认后端的 HTTP 出口
                    │    └ litellm → 出网代理（按 LLM_DIRECT_PREFIXES）→ 上游
                    └ _siwc_stream → siwc_stream.open_siwc_stream
                         └ 进程内 Chat→Responses 翻译 → httpx(proxy=) → api.openai.com
```

**请求是在内核之外构造的**（`flops_runner.py`）：

```
on_loop_start:2841 → get_conversation_model:2884  ← 模型解析
  → proxy ctx:2891-2892                            ← 决定走不走代理
  → key 门槛:2904-2907                             ← 缺凭证报错在这里
  → build_request:2380 → _build_completion_kw:2398
  → wire 整形:2414-2442 → 窗口闸/裁剪:2474-2498
  → get_litellm_model_and_kwargs:2539              ← model/api_base/api_key 三件套
  → thinking_kwargs_smart:2543                     ← 推理档位
```

**流回来**：`on_chunk:3063`（读 `chunk.choices[0].delta`）→ `StreamAccumulator.feed`（`stream.py:37`）→ coalescer → SSE 帧。usage 在 `3107-3116` 捕获 → `usage_runs`。

**一轮最多几次 HTTP**：每步 1 次 + 断流重发 ≤3（`runtime.py:90`）× 首字节前重试 ≤3（`server.py:2551`）= 单步最差 9 次。

## 二、路由发生在哪里

内核拿到的是**已经组装好的 kwargs**，不是一个需要它去解析的模型名。解析链全在内核之外：

```
对话 meta / 用户设置
   ↓ get_conversation_model        ← flops_runner（产品）
model_for_user（如 steven:siwc/gpt-6.1-sol）
   ↓ get_litellm_model_and_kwargs  ← flops_runner（产品）★ 解析与路由在这里完成
{model: "openai/gpt-6.1-sol", api_key: "<OAuth token>", flops_backend: "siwc"}
   ↓ runtime.llm.acompletion(**kwargs)   ← 内核：只认不透明的 kwargs
_FlopsLLMStreamClient.acompletion
   1. wire sanitize（孤儿 tool 消息转 assistant 文本）        ← 后端无关
   2. 按 flops_backend sentinel 分流，pop 掉 sentinel
   3. 首字节前瞬时错误退避重试（3 次 / 0.8s、2.0s）           ← 后端无关
   4a. litellm.acompletion(**kwargs)            默认后端
   4b. siwc_stream.open_siwc_stream(**kwargs)   ChatGPT 订阅（进程内转 Responses）
   ↓ 上游
```

组装点在 `flops_runner._build_completion_kw`（`flops_runner.py:2539-2562`）：

```python
_lm_model, _lm_kw = get_litellm_model_and_kwargs(model_for_user)   # 供应商 → litellm model / base / key
_stream_kw = dict(_lm_kw)
_stream_kw.update(stream_extra_kwargs_for_usage(model_for_user))
_thinking_kw = thinking_kwargs_smart(model_for_user, ...)

_completion_kw = {
    "model": _lm_model,      # 已是 litellm 的 model 字符串
    "messages": call_messages,
    "stream": True,
    **_stream_kw,            # api_base / api_key 等
    **_thinking_kw,
}
```

**内核知道 `model` 字符串，但不知道它的语义**。`_FlopsLLMStreamClient.acompletion`（`server.py:2647`）不查配置、不认供应商名；它只认一个由 `get_litellm_model_and_kwargs` 写入的 `flops_backend` sentinel 来选后端，`model` 之外只当日志标签用。

### 单实例约束

进程内只有一个 `LLMStreamClient` 实例：`_FlopsLLMStreamClient()` → `set_llm_stream_client` 注入 chat_dispatch → 作为 `Runtime(llm=...)` 注入内核（`server.py:10308`）。它的定位是「产品层对内核的唯一 LLM seam」，不是「每供应商一个 client」—— 所以**多后端只能在它内部分流**，litellm 只是其中一条实现。

### 由此得到的分工

| 情况 | 要动哪 |
| --- | --- |
| 新供应商，API 兼容 OpenAI | client 一行都不用改，只需 `get_litellm_model_and_kwargs` 产出正确的 model / base / key |
| 新供应商，上游协议不同 | 必须插转换层：在 client 内按 model 前缀分流，或前置独立网关 |
| 希望内核「感知」供应商 | 不要。内核只依赖 messages/tools 进、chunk 出 |

推论：单一 client 内部分流是可行的（`acompletion` 里按 model 前缀判断即可），所以**进程内转换不需要新增任何注册机制**，放进现有抽象即可。

## 三、分层原则

| 层 | 职责 | 约束 |
| --- | --- | --- |
| 对话内核（`flops_agent` 包） | 组织 messages/tools，消费 stream chunk | **不认识供应商**，不含任何 provider 分支 |
| 产品接缝（`server.py` 的 LLM client + `flops_runner`） | 模型解析、凭证、参数、代理、统计、错误文案 | 所有按供应商分流的逻辑集中在此 |
| 传输层（litellm 或自建客户端） | 真正发 HTTP，把上游协议翻译成 Chat Completions 语义 | 可替换，同一供应商可走原生 provider 或自建网关 |

内核与产品之间只有 `runtime.llm.acompletion(messages, tools, ...)` → stream chunk 这一个契约；供应商的一切差异都在接缝层之前处理干净。

## 四、按供应商分流的全部插入点

### 已接入的（以 ChatGPT 订阅为例）

| 位置 | 分流依据 | 作用 |
| --- | --- | --- |
| `auxiliary_model.get_litellm_api_key:239` | provider | 用 OAuth 令牌当密钥 |
| `auxiliary_model.missing_api_key_message:285` | provider | 区分「去填 Key」与「重新授权」 |
| `auxiliary_model.get_provider_from_model:324` | market 前缀 | owner 剥壳后取 provider |
| `auxiliary_model.get_litellm_model_and_kwargs:380-387` | provider | model 字符串 + base URL + key 三件套 |
| `proxy_config.LLM_DIRECT_PREFIXES:156` | market 前缀 | 不往 env 注入 HTTP(S)_PROXY（siwc 自己显式带 proxy） |
| `server._FlopsLLMStreamClient.acompletion` | `flops_backend` sentinel | 选后端：litellm 还是进程内 Responses 翻译 |
| `model_config.py:810-823` | 凭证存在性 | 目录可见性与可用清单 |
| `api.py:30-32` | provider | 状态查询与断连端点 |

### 未接入的（能用，但有坑）

| 位置 | 现状 | 影响 |
| --- | --- | --- |
| `thinking_config._detect_thinking_profile` | 落 `effort_default` | 推理档位靠默认值，未必最优 |
| `vision_caps` | 未声明 | 图片能力未登记 |
| `MODEL_CONTEXT_WINDOW` | 无该供应商条目，落 200K 默认 | 窗口被低估（实际可达 500K），可能过早压缩 |
| `get_auxiliary_model_id` | 未接 | **辅助任务会独立解析供应商，掉回其它 provider 的 BYOK** |

### 不适用的

官方订阅判定、运行时参数微调、特定供应商的提示缓存等——与凭证形态无关的分支无需处理。

## 五、接入新供应商的检查清单

### 必须处理

| 事项 | 判据 |
| --- | --- |
| 凭证解析 | 静态 Key、OAuth 令牌、平台内置三种形态必须分开处理 |
| 缺凭证文案 | 与「授权失效」区分成两种文案 |
| 用户可见模型 | 无凭证不出现；有凭证才出现 |
| 请求组装 | model 字符串、base URL、密钥三件套 |
| 网络出口 | 是否走代理、代理地址从哪取 |
| 协议适配 | 上游协议与 Chat Completions 不一致时必须翻译 |

### 建议处理

上下文窗口、图片能力、推理档位、参数白名单（上游不接受的参数显式剥掉，而不是让整次请求失败）。

### 最容易漏的两处

1. **辅助任务**：标题、摘要、安全审核各自解析供应商（`auxiliary_model.py:411→487→497`）。漏了表现为「主对话正常、标题生成失败」。
2. **上下文压缩**：走另一条调用路径（`compress.py:1149`），参数处理与主对话不同步。

## 六、协议差异：Chat Completions 与 Responses

上游只给 Responses 时，需要一层翻译。差异集中在：

| Chat Completions | Responses |
| --- | --- |
| `messages` 里带 `role: system` | 不接受 system 角色，改走 `instructions` |
| 纯字符串 content | 结构化输入项（文本 / 图片各一种类型） |
| `tools` 多一层 `function` 嵌套 | 少一层，直接平铺 |
| assistant 的 `tool_calls` | 独立的函数调用项 |
| `role: tool` 的结果消息 | 独立的函数调用输出项，按调用 ID 关联 |
| 增量在 `delta.content` | 增量是独立事件类型 |
| 用量为 prompt / completion | 用量为 input / output，另有细项 |
| 可调 temperature、max tokens | 通常不接受，且强制非持久化 + 流式 |

### 两种落点

| 落点 | 好处 | 代价 |
| --- | --- | --- |
| 进程内转换 | 不引入额外进程，随主服务启动；能自动继承重试、流观测、用量统计 | 需自己构造流式分片与用量结构 |
| 独立本机网关 | 与主服务隔离，可复用成熟的 openai 兼容 provider | 多一个必须常驻的进程，**必须做守护** |

**本系统选了进程内**（2026-11-11）：分流在 `_FlopsLLMStreamClient.acompletion` 内，转换核在 `agent/llm_system/siwc_stream.py`，于是退避重试、流观测、累积器与用量统计全部原样继承。独立本机网关（`siwc_proxy.py` + `siwc_proxy_serve.py`，8791）降级为离线调试工具，与生产**共用同一套转换函数**，不再常驻。

已知注意点：

- client 按设计无状态，拿不到 `user_id`（令牌在 `kwargs["api_key"]` 里有）→ `get_litellm_model_and_kwargs` 塞私有 sentinel `flops_backend`，client 内 pop（litellm 对未知顶层 kwarg 会报错）。**不能靠 `model` 前缀判断**：siwc 的 `siwc/<slug>` 在那里已被改写成 `openai/<slug>`，与 zhipu / suanli / compshare 同形。
- litellm 1.81.15 的 `ModelResponseStream / StreamingChoices / Delta / Usage / ChatCompletionDeltaToolCall` 可直接构造，不必手写。
- **不建议用 litellm 的 `CustomLLM` hook**：`GenericStreamingChunk` 没有 reasoning 字段，且签名非稳定契约。

### 响应侧契约：四型 StreamChunk

请求侧的 canonical 形状是 chat（messages/tools），**响应侧则不是**。内核只认四种 chunk（`flops_agent/entities/contracts.py`）：

```python
class TextStreamChunk:      text: str
class ReasoningStreamChunk: text: str
class ToolCallStreamChunk:  index: int; id; name; arguments_delta: str | None
class FinishStreamChunk:    reason: str | None; usage: JSONMapping | None
```

四型刻意不描述任何供应商 SDK 的响应对象：`reason` 是不透明字符串（内核只原样存，不做 `== "tool_calls"` 判断），`usage` 是任意 mapping，归一化由统计层负责。

于是每条后端只剩两件事：

| 后端 | 请求侧 | 响应侧 |
| --- | --- | --- |
| litellm | 交 chat kwargs 给 litellm | 在 seam 边界用 `adapt_litellm_stream` 把鸭子 chunk 转四型（**唯一转换点**） |
| 进程内 Responses | chat → responses 翻译 | 把 SSE 事件直接映射成四型（`siwc_stream.py` **零 litellm import**，不造任何上游对象） |

**新增后端只产四型，不要造 litellm 对象。** 造了也进不去：`StreamAccumulator.feed` 对非四型输入直接抛 `TypeError`（2026-11-11 删除了旧的鸭子兼容分支）。

收益有两条：litellm 升级改了 chunk 形状，只需改 `adapt_litellm_stream` 一个函数；协议差异被关进各自文件，核心与下游一处都不知道 chat 与 responses 的区别。

## 七、反模式

- 在对话内核里写供应商判断。
- 用字符串匹配供应商名，而不是用解析后的 provider 标识。
- 把「缺凭证」和「授权失效」混成同一句文案。
- 以为配好主模型就万事大吉——辅助任务与压缩是两条独立路径。
- 自建转换网关裸跑：进程一死，所有该供应商的对话全部失败（正是把 siwc 转换搬进进程内的理由）。
- 给下游造假的 litellm chunk 对象：必须产四型，否则 `feed` 直接抛错。
