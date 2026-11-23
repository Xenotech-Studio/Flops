# port_relay_system —— Core 私有端口转发中继（独立进程）

首次使用必须由用户在目标 Core 的本机私有控制通道显式执行 `flops ports pair`。配对生成
Ed25519 设备密钥，服务端只保存公钥；Windows 私钥由当前用户 DPAPI 保护，Unix 文件为 0600。
配对和每次连接都签署服务端新鲜挑战，挑战单次消费且有短时限，`device_id`、设备名和执行端目录
都不单独构成设备身份证明。`flops ports unpair` 用当前已证明的设备凭据自撤销；中继立即清理该
会话，其他同凭据会话在周期复核时拒绝。此凭据只用于端口转发，不改变其它执行端鉴权。

同一账号的已注册设备之间转发**单个回环开发服务端口**的字节流：源 Core 经本机私有控制通道
`flops ports export` 导出，另一台设备的 Core `flops ports import` 后在它自己的 `127.0.0.1` 上监听。
中继只搬字节，不拨号、不解析、不知道目标地址——导出方本机维护「export_id → 回环端口」，
中继下发给它的只有 export_id 与流号。

- `protocol.py`：线协议常量、上限、二进制数据帧（`0x01 | stream_id u32 | payload`）。Core 侧
  `FlopsDesktop/python_core/portfwd/wire.py` 是逐字节同一份，改一边必须改另一边。
- `data.py`：从登录 token 确定账号，从可信凭据独立确认设备，然后复核设备仍在执行端目录。
  双向绑定在 Redis 事务中写入，周期复核也在同一事务快照中检查 token、目录和两个绑定方向。
- `relay.py`：`RelayHub`，全部转发状态（导出、短时授权、流）只在进程内存；逐流逐方向按
  `STREAM_WINDOW` 记账，超窗关流；授权不续期即过期；导出方掉线、撤销、复核失败时清理所有长连接。
- `api.py`：唯一端点 `WS /portfwd/v1/session`（拒绝带 Origin 的握手、认证失败按来源限速）。
- `service.py` / `__main__.py`：独立应用装配与启动；**不** include 进主 server.py。

### 接入可信设备身份前的行为

默认装配以 `device_credential_unavailable` 拒绝会话。现有登录 token 确认账号身份；执行端目录登记、
presence 和本机生成的 device_id 都没有设备持有证明。

最小接入方案是让 Core 安全保存每次安装专用的私钥，在有明确授权的登记流程中将公钥绑定到账号和设备。
绑定已有 device_id 或更换公钥须经已有可信凭据或独立审批。连接中继时，Core 签署服务端一次性短时挑战，
服务端核验签名及账号、设备、中继用途和会话上下文，并检查凭据仍有效。登出、撤销和轮换须有明确的失效规则。
如果登录层在多台设备上复用账号 token，中继还需签发绑定设备证明的独立会话凭据，供双向绑定使用。
测试夹具使用预先登记的合成凭据验证正常流程。

依赖：infra（redis_types）、subsystems.user_system。存储键（db=7）：
`portfwd:devbind:{user}:{device}` → sha256(token)、`portfwd:tokbind:{sha256(token)}` → device，TTL 30 天。

测试：`backend/tests/test_port_relay.py`（隔离 Redis）。在 Linux 或 WSL 可运行
`python backend/tests/portfwd_e2e_harness.py --normal-only`，以临时 Unix socket Redis、本地中继、
两个 headless Core 和合成开发服务验证正常转发。
