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

折叠扩展保留 `conversation_ids` / `seq`，新增 `collapsed_ids`（仅包含仍存在的 Pin）。
字段缺失表示旧数据尚未迁移；空数组表示已经有服务端折叠状态，不能再用本地覆盖。
`set_collapsed(id, collapsed: bool)` 显式设置，重试不反转；`initialize_collapsed(collapsed_ids)`
仅在字段缺失时生效。桌面用用户缓存（旧 tab 文件为补充）中的折叠项初始化，手机不抢占迁移。
旧客户端增删/排序保留折叠状态；取消 Pin 或删除对话同时清理折叠项。
移动今日页 Pin 段仅展示未折叠项，使用完整 ConversationRow（时间与运行/未读指示），长按取消 Pin。
普通对话列表继续按时间分页展示所有对话，不因 Pin 成员或折叠状态额外过滤。

## 对话归档

`GET /api/user/conversation-archives` 返回当前账号的 `conversation_ids`、`seq` 和 `epoch`。
`PUT /api/user/conversation-archives/{conversation_id}` 接收 `{"archived":true}` 或
`{"archived":false}`，提交后返回当前完整快照。并发写入时，返回快照可能也包含已提交的后续变更。
归档不存在或不属于当前账号的对话返回 404。恢复只作用于当前账号的归档成员。重复归档或重复恢复
保持 `seq`，也不会发送事件。归档列表按最近归档在前排序。

SQLite 是归档成员和序列的权威来源。归档检查归属和写入在同一 SQLite 写事务内完成；
对话删除或所有者变更时，触发器在同一事务内移除归档成员并推进原账号的 `seq`。
因此删除先提交时归档返回 404，归档先提交时删除会清除成员。HTTP 删除先提交 SQLite，再清理 Redis；
SQLite 失败时可以重试，Redis 清理失败不会恢复已提交的归档成员。未接入通知的后台删除也会由 SSE 补读发现。
多个服务进程需要使用同一个权威 SQLite 文件。此补丁基于未发布的 Redis 归档实现，未导入旧 Redis 试验键。

inbox SSE 在建立连接时发送 `conversation_archives` 全量快照，后续按版本去重。Redis Pub/Sub 按账号发送
无业务数据的唤醒信号，接收进程从 SQLite 读取快照。订阅确认后再读一次，漏信号或 Redis 重连时
每 5 秒查询版本以补读，版本未变时不加载成员列表。事件表示最新状态，中间多个版本可能合并成一帧。
Redis 丢失或过期不改变归档版本。初始空账号为 `epoch: "0", seq: 0`，首次归档后采用持久化 epoch；
即使清空归档也保留 epoch 和版本。客户端按账号存状态，同 epoch 丢弃较小或相等版本；新连接用首帧
重建快照，已关闭连接的回调不得覆盖新会话。来自并行请求或旧连接的意外 epoch 通过当前 GET 确认。
若恢复较旧的 SQLite 备份，重新同步时客户端应接受权威快照；对同 epoch 的较低版本执行丢弃的客户端需要重新连接。旧客户端可忽略新增字段和事件类型。

归档已置顶对话时会通过原子 Lua 条件移除（`remove_pin_if_present`）同时取消置顶及其折叠态，并广播 `conversation_pins` SSE；未置顶对话直接归档且不修改 Pin 键、不递增 `pins.seq` 也不抢占未初始化迁移态。归档前先校验 Redis Pin 服务可达性（不可用时拒绝归档并返回 503 `archive_unpin_unavailable`，不留半成功状态）；若 SQLite 提交后取消置顶失败，返回 503 `archive_unpin_failed` 并携带权威归档快照，绝不返回 200 误显成功。恢复归档仅移除 SQLite 归档记录，不自动恢复置顶。项目归属、内容和正在运行的任务沿用既有数据。
归档卡片使用既有 `POST /api/conversations/by_ids` 按最多 500 项分批读取，标题沿用加密规则。
SQLite 按成员和账号排序索引增删，空闲续读只查版本；HTTP 和变化后的 SSE 仍发送 O(N) 的完整 ID 列表。
如账号规模需要快照分页或增量协议，应另行协调客户端，避免用截断列表覆盖完整状态。
Web 旧版浏览器本地归档应通过显式导入入口逐条校验归属，避免重复合并旧快照让已恢复的对话再次归档。
