# server_health_system

只读主机健康采样缓存子系统（Layer 2）。

## 职责

- 随 Flops 应用生命周期启动非阻塞后台任务（约每 5 秒经 `asyncio.to_thread` 刷新一次），只读固定 `/var/log/host-health-monitor/metrics.jsonl` 尾部有界字节窗口（默认 16 KiB）中的最新完整有效 JSONL 行，不修改或接入现役独立监控。
- 仅在内存中缓存最新单条脱敏摘要（内存、CPU、Swap、根盘占用、粗粒度状态与 UTC 采样时间），不引入数据库、Redis、额外进程或代理配置；不保留原始日志、进程、路径、主机标识或历史序列。
- 处理文件轮转、尾部半行、损坏 JSON/UTF-8、缺失文件、非普通文件与无权限场景；缺值、采样超过 30 秒或无有效样本时标 `status="unknown"`，绝不将读取失败表述为服务宕机。
- 不暴露任何匿名公开路由；由 `subsystems/admin_system` 通过既有 Admin 鉴权提供 `GET /api/admin/server-health`，请求只读内存缓存不读盘，响应头为 `Cache-Control: private, no-store`。

## 依赖

- 仅依赖 Python 标准库与 `fastapi`（不依赖 `infra`、`agent` 或其他子系统）。
