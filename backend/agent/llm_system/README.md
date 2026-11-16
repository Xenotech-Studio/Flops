# llm_system —— LLM 接入

提示词与 system 各段（`prompts.py`）、发往 LLM 前的 wire 整形（`wire_prep.py` `reasoning_wire.py` `image_prep.py`
`terminal_normalize.py` `visual_widget_wire.py`）、流式合并（`stream_*.py`）、模型目录 / 计价 / 用户偏好（`model_config.py`
`model_identity.py`）、供应商 key 与官方订阅（`user_provider_keys.py` `official_subscription.py`）、辅助小模型（`auxiliary_model.py`）、
运行时参数与视觉能力表（`model_runtime_params.py` `vision_caps.py`）、思考档位（`thinking_config.py`）、DashScope 缓存、
请求日志、代理配置（`proxy_config.py`）、CoWriter / Cocoder 布局投影。

主对话通过 `flops_backend` 内部标记选择 `responses_backend.py` 的通用 Responses
转换；`siwc_stream.py` 保留 SIWC 配置与兼容入口，`deepseek_responses.py` 提供
DeepSeek 配置。DeepSeek 默认走 `/v1/responses`，设置 `FLOPS_DEEPSEEK_RESPONSES=0`
恢复原 litellm 路径；Chat 专用 prefix 续写与自定义端点仍回退 Chat。直接调用 litellm
的辅助任务与 BYOK 探活保持 Chat 路径，移除内部标记，不改变 key 的选择规则。

`stream_diagnostics.py` 在 SDK 标准化前后记录有界的流结构摘要（字段名、长度、用量、
结束原因和请求 ID），不记录正文、工具参数或凭证。主对话在会话日志中关联请求结构与
每步结束摘要；完全空的调用按异常结束，保留只思考回复的框架救回行为。

依赖：框架、infra、agent.conversation_system（布局投影写会话 meta）。端点（`api.py`）：`/api/models/*`。

网页工具使用公共 `auxiliary_task_model_id(..., "web_read")`：有明确同渠道轻量映射时使用映射，
否则沿用当前会话主模型并保留 owner。旧 `LITELLM_WEB_READ_MODEL` 仅保留同路由首段且未指定
其他 owner 的显式覆盖；跨渠道旧值忽略，无默认付费渠道回退。其他 purpose 策略不变。
`auxiliary_completion` 在实际需要 LLM 的 worker 内解析完整凭据、端点、headers 与后端标记，
复用 `responses_backend` 的流式/聚合能力；不另建 agent loop。缺模型或本渠道凭据时停止调用。
工具的 `summarizer_model_id` / `logical_model_id` 为注入边界：None 保留独立直调参数兼容，
空字符串表示产品路径缺模型，必须报错，不能回落全局 OpenRouter 凭据。纯抓取不解析 OAuth。

Grok X 研究通过 `x_research.py` 的用途绑定、`data.py` 的独立加密 BYOK 槽和
`xai_responses.py` 的 Responses 注册适配接入。`xai_auth.py` 仅做 API key 鉴权检查。
专项 Runner 位于产品层 conversation_system，主聊天/普通能力测试不可使用该绑定。
接口、Mac 透传契约、安全边界和真实验收步骤见 [X-RESEARCH](../../../docs/devdoc/X-RESEARCH.md)。
# 请求诊断中的上下文策略版本

独立请求采集的 `context_plaintext`（旧加密归档为解密后的 context）沿用现有
`projection` 字段，新增 `context_policy_v1`：实际请求策略版本、参数指纹、压缩代际、
projection_id、触发原因和摘要/尾部边界。它不进入 wire body，也不改变缓存 key。
重试沿用该 body 的投影快照，attempt/retry 仍在实际发送时关联；摘要调用标记来源代际
和候选代际。旧记录保持原样，缺失版本表示 unknown/legacy，不能当作新策略。
build 指纹同时覆盖稳定投影实现及加载的框架代码。现有采集开关、期限、容量、
明文/密文权限和未覆盖渠道均不因这次上下文策略改造而变化。
