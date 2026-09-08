# infra —— 进程级资源

第 1 层。SQLite 连接与事务（`sqlite.py`）、两个 Redis 客户端句柄（`redis_clients.py`，startup 时 server.py 赋值）与同步 redis-py
的最小类型协议（`redis_types.py`，各处 redis 参数标 `SyncRedisLike`）、自主触发专用文件日志（`bg_trigger_log.py`）、COS 上传原语
（子模块 `flow_upload/`）。只依赖内核与第三方。目标是只有各包的 `data.py` / `data/` 碰这里。
`paths.py` 定义运行产物的落点：日志进仓库根 `logs/`，数据文件进 `FLOPS_DATA_DIR`；代码目录里不放运行产物。
