# user_prefs_system —— 用户级 UI 偏好

布局偏好与「我的小应用」列表，跨设备同步，Redis 键 `user_layout_preferences:{user}` / `user_my_applets:{user}`。

依赖：infra、subsystems.auth_system。端点：`/api/user/layout-preferences`、`/api/user/me/my-applets`。
