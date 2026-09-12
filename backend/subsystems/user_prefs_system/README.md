# user_prefs_system —— 用户级 UI 偏好

布局偏好与「我的小应用」列表，跨设备同步，Redis 键 `user_layout_preferences:{user}` / `user_my_applets:{user}`。

依赖：infra、subsystems.auth_system。端点：`/api/user/layout-preferences`、`/api/user/me/my-applets`。


对话 Pin 的成员和顺序保存在 `user_conversation_pins:{user}`，由
`GET/POST /api/user/conversation-pins` 读写。每批 add/remove/move/initialize
在 Redis Lua 中基于当前状态原子执行，避免设备旧快照覆盖其他设备的修改；
seq 随提交递增，HTTP 响应和 inbox SSE `conversation_pins` 都携带完整有序列表。
每次 inbox 连接注册后发送快照，客户端按 seq 丢弃迟到帧，被动接收不产生写入。

未初始化与已清空列表用 `initialized` 区分：GET 不创建记录，桌面可将旧本地 tab
顺序作为 initialize 初值上传；任一写入后 initialize 不再覆盖，清空不会触发旧数据复活。
删除对话走同一原子清理路径并广播；改名只刷新两端的对话元数据，不改 Pin 顺序。
手机打开对话加入 Pin，今日页按服务端顺序展示并支持取消；桌面开关和排序转成操作队列。

验证：`python3 backend/tests/test_conversation_pins.py` 会启动隔离的临时 Redis，
覆盖并发增删、首次迁移、清空、顺序恢复、幂等操作和用户隔离，不读取服务端配置。
