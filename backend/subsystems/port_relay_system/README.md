# port_relay_system —— Core 私有端口转发中继（内置于 Flops server）

同一账号的已注册执行端之间转发**单个回环开发服务端口**的字节流：源 Core 经本机私有控制通道
`flops ports export` 导出，另一台设备的 Core `flops ports import` 后在它自己的 `127.0.0.1` 上监听。
中继只搬字节，不拨号、不解析、不知道目标地址——导出方本机维护「export_id → 回环端口」，
中继下发给它的只有 export_id 与流号。

- `protocol.py`：线协议常量、上限、二进制数据帧（`0x01 | stream_id u32 | payload`）。Core 侧
  `FlopsDesktop/python_core/portfwd/wire.py` 是逐字节同一份，改一边必须改另一边。
- `data.py`：从登录 token 确定账号，并复核客户端自报的 device_id 仍在该账号执行端目录。
- `relay.py`：`RelayHub`，全部转发状态（导出、短时授权、流）只在进程内存；逐流逐方向按
  `STREAM_WINDOW` 记账，超窗关流；授权不续期即过期；导出方掉线、撤销、复核失败时清理所有长连接。
- `api.py`：唯一端点 `WS /portfwd/v1/session`（拒绝带 Origin 的握手、认证失败按来源限速）。
- `service.py`：由主 `server:app` 装配路由和 startup/shutdown；测试可创建隔离 app。
  reload/shutdown 会关闭全部会话并清空导出、授权和流；Core 只重连认证，绝不自动恢复
  导出或导入，因此不会在没有新授权时暗建转发。没有独立中继服务启动入口。

### 部署限制

中继拓扑是单 worker 内存状态，主服务必须只运行一个 ASGI worker；nginx 等反向代理可以在
前面，但不能用多个 `server:app` worker 分担 WebSocket。常见的 `WEB_CONCURRENCY` /
`UVICORN_WORKERS` 大于 1 会在 startup 拒绝启动；直接用 `uvicorn --workers` 又未设置这些变量的
部署无法由应用可靠自检，仍须由部署配置保证单 worker。未来若要多 worker，须先把会话路由与
流状态外置，不能仅依赖粘性会话（两个设备仍可能落到不同 worker）。

### 共享的执行端信任边界

端口转发与 Cocoder 终端 / local_* 执行共用现有边界：账号 token 确认账号，device_id 由客户端
自报并以账号内执行端目录和在线连接路由。它不证明唯一物理设备；持有账号 token 的客户端可以
注册或冒用 device_id。此限制属于整个执行端系统，未来统一治理。本子系统不新增、更改或暗示
更强的设备身份保证，也不允许跨账号列出或导入 export。

Desktop 的设备级管理只经主服务 `/api/ws/port-control` 下发到已认证 executor。服务端逐次核对
账号、原始 `device_id`、在线连接与能力位，只允许显式的 `status`、单端口 `export` 和指定导出
`revoke`；查看状态不会创建导出，也不接受地址、网段或代理规则。

依赖：infra（redis_types）、subsystems.user_system。中继不写专属身份键。

测试：`backend/tests/test_port_relay.py`（隔离 Redis）。在 Linux 或 WSL 可运行
`python backend/tests/portfwd_e2e_harness.py --normal-only`，以临时 Unix socket Redis、本地中继、
两个 headless Core 和合成开发服务验证正常转发。
