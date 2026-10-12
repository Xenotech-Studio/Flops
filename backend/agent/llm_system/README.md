# llm_system —— LLM 接入

提示词与 system 各段（`prompts.py`）、发往 LLM 前的 wire 整形（`wire_prep.py` `reasoning_wire.py` `image_prep.py`
`terminal_normalize.py` `visual_widget_wire.py`）、流式合并（`stream_*.py`）、模型目录 / 计价 / 用户偏好（`model_config.py`
`model_identity.py`）、供应商 key 与官方订阅（`user_provider_keys.py` `official_subscription.py`）、辅助小模型（`auxiliary_model.py`）、
运行时参数与视觉能力表（`model_runtime_params.py` `vision_caps.py`）、思考档位（`thinking_config.py`）、DashScope 缓存、
请求日志、代理配置（`proxy_config.py`）、CoWriter / Cocoder 布局投影。

`stream_diagnostics.py` 在 SDK 标准化前后记录有界的流结构摘要（字段名、长度、用量、
结束原因和请求 ID），不记录正文、工具参数或凭证。主对话在会话日志中关联请求结构与
每步结束摘要；完全空的调用按异常结束，保留只思考回复的框架救回行为。

依赖：框架、infra、agent.conversation_system（布局投影写会话 meta）。端点（`api.py`）：`/api/models/*`。
