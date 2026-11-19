# user_prefs_system —— 用户级 UI 偏好

布局偏好与「我的小应用」列表，跨设备同步，Redis 键 `user_layout_preferences:{user}` / `user_my_applets:{user}`。

用户时区由 `GET/PUT /api/user/timezone` 管理，持久化到
`user_timezone:{user}`。它必须是 IANA 名称；缺省和旧用户一律为
`Asia/Shanghai`，因此不会因服务器或客户端进程的本地时区而改变历史数据含义。
该键与 FlowTaskServer 共用，日程、桌面、网页和按日记忆读取的是同一项身份设置。

依赖：infra、subsystems.auth_system。端点：`/api/user/layout-preferences`、`/api/user/me/my-applets`。


对话 Pin 的成员、顺序和折叠状态保存在 `user_conversation_pins:{user}`，由
`GET/POST /api/user/conversation-pins` 读写。每批 add/remove/move/initialize/set_collapsed/initialize_collapsed
在 Redis Lua 中基于当前状态原子执行，避免设备旧快照覆盖其他设备的修改；
seq 随提交递增，HTTP 响应和 inbox SSE `conversation_pins` 都携带完整有序列表。
每次 inbox 连接注册后发送快照，客户端按 seq 丢弃迟到帧，被动接收不产生写入。

未初始化与已清空列表用 `initialized` 区分：GET 不创建记录，桌面可将旧本地 tab
顺序作为 initialize 初值上传；任一写入后 initialize 不再覆盖，清空不会触发旧数据复活。
删除对话走同一原子清理路径并广播；改名只刷新两端的对话元数据，不改 Pin 顺序。
手机打开对话加入 Pin，今日页按服务端顺序展示并支持取消；桌面开关和排序转成操作队列。

验证：`python3 backend/tests/test_conversation_pins.py` 会启动隔离的临时 Redis，
覆盖并发增删、首次迁移、清空、顺序恢复、幂等操作和用户隔离，不读取服务端配置。

折叠扩展保留 `conversation_ids` / `seq`，新增 `collapsed_ids`（仅包含仍存在的 Pin）。
字段缺失表示旧数据尚未迁移；空数组表示已经有服务端折叠状态，不能再用本地覆盖。
`set_collapsed(id, collapsed: bool)` 显式设置，重试不反转；`initialize_collapsed(collapsed_ids)`
仅在字段缺失时生效。桌面用用户缓存（旧 tab 文件为补充）中的折叠项初始化，手机不抢占迁移。
旧客户端增删/排序保留折叠状态；取消 Pin 或删除对话同时清理折叠项。
移动今日页 Pin 段仅展示未折叠项，使用完整 ConversationRow（时间与运行/未读指示），长按取消 Pin。
普通对话列表继续按时间分页展示所有对话，不因 Pin 成员或折叠状态额外过滤。
