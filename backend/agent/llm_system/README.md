# llm_system —— LLM 接入

提示词与 system 各段（`prompts.py`）、发往 LLM 前的 wire 整形（`wire_prep.py` `reasoning_wire.py` `image_prep.py`
`terminal_normalize.py` `visual_widget_wire.py`）、流式合并（`stream_*.py`）、模型目录 / 计价 / 用户偏好（`model_config.py`
`model_identity.py`）、供应商 key 与官方订阅（`user_provider_keys.py` `official_subscription.py`）、辅助小模型（`auxiliary_model.py`）、
运行时参数与视觉能力表（`model_runtime_params.py` `vision_caps.py`）、思考档位（`thinking_config.py`）、DashScope 缓存、
请求日志、代理配置（`proxy_config.py`）、CoWriter / Cocoder 布局投影。

依赖：内核、infra、agent.conversation_system（布局投影写会话 meta）。端点（`api.py`）：`/api/models/*`。
