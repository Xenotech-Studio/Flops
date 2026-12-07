# admin_system —— Admin 后台 API

不是 agent 的一部分所以是 subsystem；运营面板要看 agent 层的一切，所以在 `__init__.py` 自报 `LAYER = 4`（可 import 一切，没人可以 import 它）。`api.py` 用 71 个注入符号接线（`register_admin_routes`），改动前后跑
`scripts/check_admin_deps.py`。端点：`/api/admin/*`（用户、对话、消息、上下文压缩、模型运行时参数、官方订阅、
LLM 网关测试、视觉测试、TTS 音色试听、ClawHub 缓存、资源节点、主机健康状态、reload）与 `/api/validate_login`。
