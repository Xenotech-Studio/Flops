# memory_system —— 记忆管家

一轮回复后的记忆蒸馏（`steward.py`，跑在内核循环上：`kernel_runner.py`，阶段策略 `phases.py`，工具准入 `tool_guard.py`，
后台任务 `steward_tasks.py`）与每日 / 手动的 dream 整理 pass（`dream.py`）。

依赖：内核、infra、agent.identity_system / llm / usage。端点（`api.py`）：`POST /api/agent/{agent_id}/dream`、`/internal/dream/tick`。
存储：`agent:{uid}:{aid}` 记忆命名空间（见 identity）。
