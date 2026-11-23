# cobrowser_proxy_system

内建浏览器在线 Auto 代理方案子系统（Layer 2）。

## 职责
- 持久化多套可命名 Auto 代理方案（独立 SQLite 表 `cobrowser_proxy_preference`），仅存 `default_route`、域名策略 `rules` 与命名代理来源 `sources`（稳定 `id` 引用，改名不破规则）；绝不存 `auto`/`direct`/`proxy` 运行模式，也不存代理凭据。
- 分离存储每个用户唯一的在线激活关系（`cobrowser_proxy_preference_activation`），共享激活绑定到具体分享口令 ID。
- 支持每套方案独立签发/撤销多个高熵只读分享口令（`cobrowser_proxy_preference_token`），库内仅存 SHA-256 散列，仅创建时回显一次。

## 依赖
- `infra.sqlite`、`infra.device_attribution`
- `subsystems.auth_system.current_user`
- `subsystems.inbox_system.emitters`

## 端点
- `GET /api/cobrowser/proxy-preferences`
- `POST /api/cobrowser/proxy-preferences`
- `GET / PUT / DELETE /api/cobrowser/proxy-preferences/{preference_id}`
- `GET / POST /api/cobrowser/proxy-preferences/{preference_id}/tokens`
- `POST /api/cobrowser/proxy-preferences/{preference_id}/tokens/{token_id}/revoke`
- `POST /api/cobrowser/proxy-preferences/share/preview`
- `PUT / DELETE /api/cobrowser/proxy-preferences/active`
