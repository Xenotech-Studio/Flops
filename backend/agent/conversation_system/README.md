# conversation_system —— 会话与 run

Flops 对内核的实现：`flops_runner.py`（Runner 覆写：开场、每步准备、system 组织、工具派发、挂起 / 续起、收尾）、
`flops_session.py`（Session）、`flops_database.py`（Database）、`flops_memory.py`（Memory / Agent）。
会话操作（`session_ops.py` `regenerate_prep.py` `request_intent.py` `request_keys.py` `fork.py`）、上下文压缩（`compress.py`）、
消息投影（`message_normalize.py`）、run 的 Redis 状态与内核承载（`chatv2_*.py` `kernel_chatv2.py` `cancel_bridge.py`）、
后台任务事件（`task_events.py`）、挂起交互的决策翻译（`interrupt_helpers.py`）、起标题（`title_agent.py`）。
`data/`：会话 / 消息 / 压缩摘要的 SQLite canonical + Redis 缓存（`hybrid_store.py`）。

依赖：内核、infra、agent.llm_system / memory / identity / usage / tools、subsystems.push_system / presence / resource_node。
一次请求的完整路径见 `docs/CHAT-REQUEST-WALKTHROUGH.md`。
