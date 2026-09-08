# admin —— Admin 后台 API

第 4 层，跨领域端点，可 import 一切。`api.py` 用 71 个注入符号接线（`register_admin_routes`），改动前后跑
`scripts/check_admin_deps.py`。端点：`/api/admin/*`（用户、对话、消息、上下文压缩、模型运行时参数、官方订阅、
LLM 网关测试、视觉测试、ClawHub 缓存、资源节点、reload）与 `/api/validate_login`。
