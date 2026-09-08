# infra —— 进程级资源

第 1 层。SQLite 连接与事务（`sqlite.py`）、两个 Redis 客户端句柄（`redis_clients.py`，startup 时 server.py 赋值）、
自主触发专用文件日志（`bg_trigger_log.py`）。只依赖内核与第三方。目标是只有各包的 `data.py` / `data/` 碰这里。
