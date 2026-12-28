# releasing_system —— 发版与版本门槛

桌面端 / CLI / Android / 资源节点应用与 CLI 的版本元数据、安装包托管、自动更新（`desktop.py` `desktop_events.py` `cli.py` `android.py`
`resource_node_app.py` `resource_node_cli.py`），Core 发行说明（`catalog.py`），关于页聚合（`about.py`），
客户端与执行端最低支持版本（`client_compat.py` `executor_compat.py`，阈值表 `backend/min_supported_versions.json`）。

依赖：infra。端点经 `register_*_routes(app)` 注册：`/api/desktop-update*`、`/api/cli/*`、`/api/android-update/*`、
`/api/resource-node-update*`、`/api/resource-node-cli/*`、`/api/releases/core/*`、`/api/about/components`、
`/api/admin/*-releases*`。
