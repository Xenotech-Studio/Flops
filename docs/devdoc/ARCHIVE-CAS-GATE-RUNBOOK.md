# 对话归档 CAS 发布闸门与回滚操作手册

## 1. 当前生产拓扑事实（只读核验）

在本机通过只读核查（`ps`、`ss`、`/proc/*/fd`、Nginx 配置与 SQLite `?mode=ro`）确认的真实部署形态：

- **SQLite 数据库**：单库文件 `/home/ubuntu/database/flops.sqlite`（WAL 模式，`FLOPS_SQLITE_PATH` 可覆盖），已存在 `conversation_archive_revisions` 历史数据，因此新版代码启动后闸门默认 **fail-closed 停留在 `draining`**。
- **后端写节点**：单机**单 worker**（`workers=1`，由 `/home/ubuntu/database/flops-conversation-shard-0.lock` 互斥 `flock` 强制单活）。启动入口为 `start.sh` 创建的 `SCREEN -dmS flops` 下的标准 Uvicorn（`--host 0.0.0.0 --port 9994 --proxy-headers --forwarded-allow-ips 127.0.0.1 --reload`）。另外，该 worker 经 `multiprocessing.forkserver` 拉起的 `flops-browser-worker`（Playwright 渲染子进程）在模块导入期也可能持有 `flops.sqlite` 只读/空闲句柄（不执行归档写入），可通过 `status` 输出的 `ppid` 核验其父子谱系。
- **双 Nginx 入口（指向同一单 worker）**：
  1. `nginx.conf`（`flops.xenotech.studio`）→ `http://127.0.0.1:9994`
  2. `/etc/nginx/conf.d/flops-relay-origin.conf`（`flops-relay.xenotech.studio`，`172.16.16.15:18443` mTLS 回源）→ `http://127.0.0.1:9994`
- **本机无法独立证明的外部边界（上线前须由运维在外部清单核实）**：
  - `flops-relay.xenotech.studio` 上游公网中继位于外部主机，本机无法核查其多上游/缓存配置；
  - 本机 `/proc` 仅能证实本机进程句柄，无法替代主机清单确认不存在其他挂载同一存储的远程旧写节点或定时任务。
- **重要运行注意**：当前线上 `start.sh` 带有 `--reload` 并直接监听本工作目录；正式发布切换前须确认并行开发者改动已收敛，避免热重载带入未完成代码。

## 2. 为什么绝不能将「未触发 `legacy_writer_detected`」等同于已排空

- 旧写节点的**同状态写入**（已归档再次写 `archived=true`，或未归档再次写 `archived=false`）对 `conversation_archives` 影响 0 行，**不会触发任何 SQLite trigger**；
- 旧写节点会**完全忽略**请求体中的 `expected_item_rev` 和 `op_id`，迟到请求落到旧节点仍会无条件覆盖较新状态。
- 因此：**新旧写节点混跑不安全**；`legacy_writer_detected` 仅是事后被动熔断防线，**绝不能当作已排空旧节点的证明**。

## 3. 受控运维入口、权限与审计边界

- **唯一受控运维入口**：`scripts/archive_cas_gate.py`（必须显式传 `--db`，永不静默默认指向生产库）。
- **权限边界**：`status` 仅以 SQLite `?mode=ro` 只读打开；`drain` / `enable` / `rollback` 校验运行用户必须为 DB 文件属主（Flops 服务 UID）或 `root`，且对 DB 具备读写权限。
- **审计与凭据隔离**：
  - 每次 `drain` / `enable`（含失败拒绝 `rejected` 与探针失败自动回退 `reverted`）/ `rollback` 均在 SQLite `conversation_archive_gate_audit` 落持久化审计记录（含 `operator`、`change_id`、`from_mode`、`to_mode`、`outcome`、`evidence_json`、`created_at`）。
  - 探针鉴权 Token **只能通过环境变量传入**（`--probe-auth-env`，默认 `FLOPS_ARCHIVE_PROBE_TOKEN`），禁止命令行明文传参；脚本输出、错误片段与审计 JSON 均自动脱敏，不输出任何凭据。

## 4. 正式上线步骤（按序执行，任一步失败均停留 `draining`）

1. **暂停归档条件写入（进入 `draining`）**
   ```bash
   python3 scripts/archive_cas_gate.py drain \
     --db /home/ubuntu/database/flops.sqlite \
     --operator "<operator>" \
     --change-id "<change-id>" \
     --reason "pre-release drain before archive CAS cutover"
   ```
   （如有多节点或需滚动重启，同时为新进程配置 `FLOPS_ARCHIVE_CAS_GATE=draining` 防止过早开启。）
2. **逐写节点替换版本并收集正向排空证据**
   - 核实主机/负载均衡清单中的所有写节点（当前单机为 `flops` 单 worker；若未来扩展多节点须逐台覆盖）：
     - 确认旧版本进程全部退出，检查 `status` 输出的 `local_sqlite_holders` 与 `/home/ubuntu/database/flops-conversation-shard-0.lock` 中的 PID 均为新版本进程；
     - 在负载均衡/反向代理（`nginx.conf` 与 `flops-relay-origin.conf` 及上游公网中继）确认无旧上游后端，并等待在途旧归档 `PUT` 排空（超过单请求超时窗口 12s，建议 ≥30s 且核对访问日志无旧节点在途写）。
3. **只读核查各库 Schema 与进程句柄**
   ```bash
   python3 scripts/archive_cas_gate.py status --db /home/ubuntu/database/flops.sqlite
   ```
   确认 `schema.ok == true`（6 张表 + 7 个触发器完整）且 `local_sqlite_holders` 仅含预期新 worker PID（及其已核验 `ppid` 谱系的同版本只读/浏览器子进程；执行 `enable` 时可重复传入 `--expected-writer-pid` 逐一登记）。
   - **零重启生效**：在未设置 `FLOPS_ARCHIVE_CAS_GATE=draining` 时，后端每次请求直接读取 SQLite 中的 `conversation_archive_writer_gate`，将闸门切换至 `enforced` **无需重启或触发 `--reload`**，不中断在线长连接；已打开的 Web/Desktop 客户端在刷新、切回标签页或重连后自动感知 `cas_supported=true` 恢复归档写入。
4. **先 `--dry-run` 预检，再受控审计启用并逐节点 `200`/`409` 验证**
   - 准备隔离的专测账号 Token（存入环境变量 `FLOPS_ARCHIVE_PROBE_TOKEN`）及该测试账号下的一条测试会话 ID（`--probe-conv-id`，脚本使用同状态条件写，不改变归属/列表成员，不会触碰真实用户数据）。
   ```bash
   export FLOPS_ARCHIVE_PROBE_TOKEN="<synthetic-probe-bearer-token>"
   # 预检（不修改数据库）
   python3 scripts/archive_cas_gate.py enable --dry-run \
     --db /home/ubuntu/database/flops.sqlite \
     --operator "<operator>" \
     --change-id "<change-id>" \
     --drain-evidence "all old workers stopped at <ts>; shard lock pid=<pid>; 30s in-flight drain confirmed" \
     --node http://127.0.0.1:9994 \
     --expected-writer-pid <new-worker-pid> \
     --probe-conv-id "<synthetic-probe-conv-id>"

   # 正式启用并自动执行逐节点 GET 200 + PUT 200 + 过期 rev PUT 409 验真
   python3 scripts/archive_cas_gate.py enable \
     --db /home/ubuntu/database/flops.sqlite \
     --operator "<operator>" \
     --change-id "<change-id>" \
     --drain-evidence "all old workers stopped at <ts>; shard lock pid=<pid>; 30s in-flight drain confirmed" \
     --node http://127.0.0.1:9994 \
     --expected-writer-pid <new-worker-pid> \
     --probe-conv-id "<synthetic-probe-conv-id>"
   unset FLOPS_ARCHIVE_PROBE_TOKEN
   ```
   - 若任一节点的 `GET 200`（`cas_supported=true`）、`PUT 200`（三字段回执 + `item_rev` 递增）或 `PUT 409`（`archive_item_rev_conflict`）检查失败，脚本会**自动将闸门回退至 `draining`** 并记录 `outcome=reverted` 审计行，返回非 0 退出码。
5. **恢复正常流量与前端发布**
   - 确认 `status` 显示 `effective_mode == "enforced"` 且 `enable` 全节点 `200`/`409` 均通过后，再放开/发布新版 Web 与 Desktop。

## 5. 回滚步骤（务必先关闭条件写！）

1. **先关闭条件写（在启动任何旧版本后端之前执行！）**：
   ```bash
   python3 scripts/archive_cas_gate.py rollback \
     --db /home/ubuntu/database/flops.sqlite \
     --operator "<operator>" \
     --change-id "<rollback-change-id>" \
     --reason "rollback before starting previous backend binary"
   ```
2. 等待在途条件写排空（≥30s），确认 `status` 显示 `effective_mode == "draining"`。
3. 再切回/启动旧版后端二进制。切勿在 `enforced` 状态下混起旧版后端。

## 6. 旧版服务端兼容写入风险说明（`legacy_no_cas`）

当新版 Web/Desktop 连接到尚未升级的旧版服务端（`GET /api/user/conversation-archives` 返回 200 但不含 `cas_supported`/`item_revs`）时：
- 客户端明确标记 `casCapability = 'legacy_no_cas'`、`casSupported = false`、`legacyDegraded = true`，且禁用超时后的重试（`receipt_unsupported`）；
- 默认策略（`allowLegacyNoCasWrites = true`）允许降级兼容写入以保证前端先于后端发布时的基本可用，但**旧服务端无 `item_rev` CAS 与 `op_id` 回执，迟到首次 PUT 与跨设备并发写会退化为服务端最后写覆盖（last-write-wins），此模式不可宣称防并发覆盖安全**；如业务要求强 fail-closed，可将客户端策略切换为 `allowLegacyNoCasWrites = false` 禁止对旧服写入。
