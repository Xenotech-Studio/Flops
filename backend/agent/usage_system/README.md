# usage_system —— LLM 用量

对话 token 用量解析与本地参考价估算（`metering.py`），按日 / 按月聚合（`aggregation.py`）。

依赖：infra、agent.llm_system（价目表）。端点（`api.py`）：`GET /api/user/usage-summary`。
