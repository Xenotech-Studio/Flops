# 资源节点 WS 接入契约（指针）

服务端 `backend/subsystems/resource_node_system/` 的 WebSocket 接入协议（auth / REGISTER / auth_ok / auth_fail /
心跳刷新 / legacy 兼容 / close code）以下述**权威副本**为准：

> **WS 接入契约见 `FlopsResourceNode/docs/ws-auth-protocol.md` @ v1**

改动 `api.py` / `manager.py` 的 auth、注册、心跳、close code 语义时，必须与该文件保持一致；
字段 / 错误码 / 时序不得在单侧自创。数据面 `PROXY_*` 帧不受该契约约束。
