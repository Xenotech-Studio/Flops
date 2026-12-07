# external_wait_system

外部网站等待（Layer 2）：用户在 CoBrowser 网页点击"让 Flops 等待此任务完成时进行处理"，前端模式由可信桥登记并代原网页续租、回报终态，后端模式由网站后端凭短时凭据完成这些操作。Flops 在原对话里按既有门禁处理。两种模式共用状态机和 outbox，模式在创建时固定。

## 职责
- SQLite 真源：`external_wait`（状态机、租约、凭据散列）+ `external_wait_outbox`（待投递事件，稳定 `event_id = xwait:{wait_id}:{registered|terminal}`）。每次状态转移与它的 outbox 行**同一个** `BEGIN IMMEDIATE`、`synchronous=FULL` 事务提交，提交后才回 2xx。
- 凭据（库内只存 SHA-256，均不含用户、对话或任何密钥，不能读对话、不能发消息）：
  - 认领码 `fxc_…`：页面在用户确认后拿到，默认 10 分钟有效，只能兑换一次。**单凭认领码永远不能重开认领、取回、轮换或废掉 token。**
  - `registration_secret`：网站后端自己生成（≥32 字节随机、base64url 43–128 字符）、只留在后端，随 `register` 提交，作为丢响应重试的证明。首次兑换把等待绑定到它的摘要；同一认领码 + 同一 secret 在认领码有效期内重试 → 原样返回**同一个** token（`idempotent: true`），什么都不改；换 secret 或不带 → 410 `claim_used`，已发 token 不受影响。同一 secret 用于第二个等待 → 409 `registration_secret_reused`。
  - 等待 token `fxw_…`：由 secret 经域分离哈希确定性导出，Bearer 用于这一个等待的 heartbeat / complete / status。
- 校验与限额（`service.limits()`，env `FLOPS_EXTERNAL_WAIT_*` 或 `config.EXTERNAL_WAIT_*` 可调）：租约 30–900 秒（默认 300）、最长 60 秒–24 小时（默认 1 小时）、心跳间隔 ≥10 秒、每对话 20 / 每用户 100 个进行中。
- 投递到对话由 server.py 经 `set_hooks(conversation_probe=, dispatch=)` 注入（本包不 import agent 层）。

## 状态机
前端模式在可信桥获得用户同意后直接进入 `active`，无认领码或等待 token。后端模式经 `authorized`（Flops 授权、尚未认领：不显示、不写消息）→ `register` → `active`（亮 ⏳、写一条 wake=true 登记事件）→ 终态之一：
- 站点上报：`succeeded` / `failed` / `cancelled`（业务取消）——这三种业务终态可唤醒 agent；
- `revoked`（用户撤销）、`expired`（站点停止续租；不等于网站任务失败）、`timed_out`（到达最长时长）——只写回执、不唤醒。
`authorized` 过期或被撤销 → `void`（静默）。终态幂等：同 `completion_id`、状态与结果标识重放回 200 `idempotent`，其它一律 409。截止期在每次请求时就地结算，另有服务端周期 sweep 兜底。

**停机补偿（不是无条件续租）**：reconcile 每个 tick 先记录存活时钟 `external_wait_clock.last_alive`（关机钩子也记一次）。新进程在**开始接请求之前**（startup 钩子里同步执行）调用 `recover_after_restart(now)`：只给"上次存活时租约仍有效"的等待补 `now - last_alive` 这段停机时长，上限 `max_deadline`，同一事务把时钟推进到 now。所以反复重启每次只补自己那段停机；时钟倒退或首次启动不补；最长时长从不延长。误差 ≤ 一个 tick（默认 15 秒）。

**投递**（server.py `_external_wait_deliver_locked`，可被派发、sweep、重启、其它 worker 重复调用）：
- 入 Redis 队列用 Lua 按 `notification_id` 原子去重（`push_pending_task_event_once`），并发/重放只留一份；
- 登记与站点业务终态分别可唤醒，同一次 run 可消费多个事件。唤醒是单飞的：outbox 行的 `last_wake_at` CAS；只有 wake 事件、只有对话空闲时才尝试；对话忙时交给活跃 run 的 Inbox（静默回执可在空闲时补投、对话入口或当前 run 收束时落历史，且不会触发额外模型步骤），run 收束了却没消费 → 下一次 sweep 补唤醒（≥30 秒一次）；加密/加密 Agent 缺钥目标每次（重新）入队只尝试一次，不空转；
- wake 事件"已送达"= 回执在历史里**且**已被某次 run 消费出队列（只写了卡不算）；wake=false 事件写进历史即送达；
- wake=false（过期、超时、撤销）任何路径都不调后台触发；`has_wakeable_pending_task_events` 保证它们也不会成为别的唤醒入口的理由。

**留存边界**：两种模式在写入 SQLite、outbox 或 Redis 前丢弃旧标题、说明、进度和结果正文。终态仅携带状态与可选的不透明标识 `result.ref`，格式为 1–64 位 ASCII 字母、数字、下划线或短横线。该边界与对话和绑定 Agent 的加密状态无关。

## 依赖
- `infra.sqlite`
- `subsystems.auth_system.current_user`（仅 `/api/cobrowser/waits/*`）

## 端点
Flops 用户鉴权端点。CoBrowser 可信桥在用户逐次确认后调用 authorize。浏览器 SDK 的续租与完成仅接受原顶层来源、标签和文档；服务端要求显式用户 Bearer，并另核用户归属和前端模式。
- `POST /api/cobrowser/waits/authorize` `{mode:"backend", conversation_id, origin, request_id?, title, description?, lease_seconds?, max_duration_seconds?}` → `{wait_id, state:"authorized", claim_code, claim_expires_at, lease_seconds, max_duration_seconds, request_id, reused}`
- 同一 authorize 端点接受 `mode:"frontend"` 和相同登记字段，返回 `{mode:"frontend", wait_id, state:"active", lease_expires_at, heartbeat_interval_ms}`。桥使用每个批准请求专用的服务端幂等键，重试返回同一等待。
- `POST /api/cobrowser/waits/{wait_id}/heartbeat` 与 `POST /api/cobrowser/waits/{wait_id}/complete` 的请求体和响应沿用网站端点。仅接受调用用户拥有的前端等待，模式或归属不符返回 404。
- `GET /api/cobrowser/waits?conversation_id=&include_ended=` → `{waits:[…]}`
- `POST /api/cobrowser/waits/{wait_id}/revoke` → 等待视图（`revoked` 或 `void`）

网站后端（不接受用户凭据；全站 CORS 是 `*`，鉴权完全靠单任务 token，不靠 CORS）：
- `POST /api/external-waits/register` `{claim_code, registration_secret}` → `{wait_id, state, lease_seconds, lease_expires_at, max_deadline, wait_token, idempotent, min_heartbeat_interval_seconds}`；410 `claim_used`/`claim_expired`；409 `registration_secret_reused`
- `POST /api/external-waits/{wait_id}/heartbeat`（Bearer）`{progress?:{percent?, label?}}` → `{wait_id, state, lease_seconds, lease_expires_at, max_deadline}`；429 + `Retry-After` 过频；410 非活跃
- `POST /api/external-waits/{wait_id}/complete`（Bearer）`{completion_id, outcome:"succeeded"|"failed"|"cancelled", summary?, result?:{ref?, url?, data?}}` → 等待视图 + `{result_body:"not_retained"|"none", idempotent}`；409 已有其它终态
- `GET /api/external-waits/{wait_id}`（Bearer）→ 等待视图

错 token / 不存在的等待 / 格式不对的凭据一律 `404 {"error":"not_found"}`；缺 Authorization 为 401。

## 存储
- SQLite：`external_wait`、`external_wait_outbox`、`external_wait_clock`（存活时钟）。新列以 ALTER 增量加入，可回滚。outbox 行进入历史（稳定 `_msg_id = task-event-{event_id}` 已在 `messages`）后标 `delivered` 并清掉站点文本；对话已删则 `dropped`。
- Redis（只是缓存）：`pending_task_events:{uid}:{cid}` 投递队列（事件带 `wake` 标记，`has_wakeable_pending_task_events` 让 wake=false 事件永不单独起 run），`running_bg_tasks:{uid}:{cid}` 里放 wait_id 作 ⏳。两者丢失都由 outbox 补投恢复。

## 自定义回执

可信浏览器逐次确认后，`authorize` 可同时传 `notification_consent: true` 和 `notification`。登记文案与本次授权绑定，后端兑换端点拒收该字段。前端和后端的 `complete` 可以独立提交同结构的文案，旧授权只产生最小回执。文案上限和同源链接规则见 [网站接入文档](../../../docs/userdoc/cobrowser-web-api/wait-for-task.md)。

只有明确为明文的对话及绑定 Agent 才保留明文自定义文案。服务端在后端兑换、完成、outbox 投递和聊天投影时重新检查保护状态。Redis 队列只存事件与可用标记。登记暂存副本在认领、取消或过期时清除，outbox 进入终态交付后清除文案。受保护或保护状态未知时投递最小回执。

加密对话支持可信 Desktop 传入已有会话字段格式的 AES-GCM 密文。授权用 `notification_encrypted: true` 与 `notification_consent: true` 标识，`notification_ciphertext` 可选。后端认领仅搬运已批准的登记密文。前端完成密文由原网页的可信前端桥上报；后端模式在授权时由 Core 生成逐任务 X25519 密钥对并用 `K_conv` 包裹私钥上传 `notification_completion_pubkey` / `notification_completion_key_ciphertext`，认领接口向站点后端返回 `notification_seal`，站点后端以 RFC 9180 HPKE Base Mode（`DHKEM(X25519, HKDF-SHA256)` + `HKDF-SHA256` + `AES-256-GCM`，AAD 绑定任务/phase/origin/completion_id/outcome/result_ref）加密动态完成文案后经 `notification_sealed` 上报。站点不持有会话私钥，服务端不持明文；关页或离线完成后，重开客户端或持钥运行可解封。缺钥时仍保留已有密文，通过既有运行期门禁延迟消费；新文案无法在本机加密时仅发送最小回执。模型投影按用户、会话、来源、阶段及任务标识核对密文，聊天与投递存储不含解出的文案。

未加密对话绑定加密 Agent 时，可信 Desktop 使用 `notification_agent_id` 和可选的 `notification_agent_ciphertext` 传送加密回执。登记须有 `notification_consent: true`。前端完成密文由可信前端桥上报；后端模式同样由 Core 生成逐任务 X25519 密钥对并用当前绑定代次派生的 `K_agent` 密钥包裹私钥，认领时下发 `notification_seal`，完成时接受站点后端的 `notification_sealed`，并复核登记时批准的 Agent、绑定代次与密钥代次。撤权、换绑、密钥轮换或认领失效时立即清除包裹密钥并拒绝解封。回执卡只从 Core 取得标题、副标题和站点链接。

回执先用原会话的稳定任务事件 ID 写入时间线。Desktop Core 提交当前密钥后，登记和完成分别在相同的聊天调度门内领取一个标准后台 run。持久化领取记录防止客户端重试再次执行。缺钥、忙碌或等待用户确认时保留回执，等待可用的调度时机。

领取、模型投影、持久化及回放核对 Agent 绑定代次和回执授权。网站文案仅在当前回执的模型投影中解开。标准回复以该任务事件为回合锚点，支持按真实回复消息 ID 重答。工具结果、回复和摘要的私有内容与公开回合标识分开存放，Desktop Core 按当前绑定解密后交给普通对话界面。缺少绑定代次的旧回执无法发起新的受保护 run。
