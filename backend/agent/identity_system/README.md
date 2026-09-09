# identity_system —— 逻辑 agent

逻辑 agent（SOUL、记忆四层、字段模板）的存储（`storage.py`，Redis `agent:{uid}:{aid}`，加密滤镜 `crypto.py`）与
字段模板（`field_templates.py`）。SOUL 与记忆同一命名空间，Runner 每步经 `FlopsAgent.persona` 动态读。

依赖：框架 crypto、infra、agent.llm_system。端点（`api.py`）：`/api/agentf*`、`/api/agent/profile`、`/api/agent/field-templates`。
