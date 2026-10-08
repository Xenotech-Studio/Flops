"""Admin 后台 API：跨领域端点（用户、对话、模型参数、订阅、网关测试、缓存、资源节点、reload）。

它不是 agent 的一部分，所以是 subsystem；但它的本职是运营面板、要看 agent 层的一切，所以自报第 4 层
（与 server.py 同层：可以 import 任何东西，没人可以 import 它）。分层规则见 docs/devdoc/BACKEND-LAYOUT.md。
"""
LAYER = 4
