# resource_node_system —— 资源节点接入

用户绑定的资源节点（微信、Ollama 等）经 WebSocket 接入的 hub（`manager.py`）、经节点代理的 LLM chat completions
（`api.py`）、节点事件（`events.py`）。协议见 `PROTOCOL.md`。

依赖：infra、subsystems.auth_system。模型运行时参数表归 agent.llm_system，由 server.py 注入（`api.configure`），本包不 import agent 层。
端点：`WS /api/ws/resource-node`、`/api/resource-node/mine`、`/api/llm/v1/models`、`/api/llm/v1/chat/completions`。
