# push_system —— APNs 直连推送

`apns.py`：JWT 签名、按用户找可达设备（经 presence）、去重、前台压制、推送偏好；端点经 `register_push_apns_routes(app)`
注册：`/api/push/apns/register`、`/tokens`、`/prefs`、`/debug`。agent 侧用 `push_event` / `spawn_push` 发「等你确认」「已完成」类通知。

依赖：infra、subsystems.presence_system。
