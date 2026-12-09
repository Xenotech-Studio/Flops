# Server Monitor (`host-health-monitor`)

独立、低开销的 Linux 主机健康监控归档，仅依赖 Python 3 标准库，只读 `/proc` 与根文件系统统计（`os.statvfs`），不开放网络端口、不发送外部通知。

## 运行边界

- **仅在 Linux / systemd 下独立运行**：依赖 Linux `/proc` 与 systemd 服务托管，不适用于 macOS / Windows。
- **不接入 Flops 生命周期**：不由 Flops backend 导入、启动、托管或停止，也不参与应用自动部署与重启；仅作主机运维侧归档，按需人工安装与维护。
- **不包含生产数据**：本目录仅归档源码、单元测试与 systemd unit 示例，不存放任何生产日志或主机运行数据。

## 文件说明

- `host_health_monitor.py`：主机健康采样与受限轮转 JSONL 日志写入脚本。
- `test_host_health_monitor.py`：监控核心隔离单元测试（使用临时目录和模拟 `/proc`，不制造内存压力、不触碰生产路径）。
- `host-health-monitor.service`：现役主机 systemd unit 原样示例（**部署到其他主机前必须按目标机调整**）。
- `manage.sh`：统一人工管理入口（`install` / `update` / `uninstall`，支持 `--dry-run` 与 `update --force`；固定路径与常量、跨用户互斥锁、先测后装、原子替换、可验证回滚）。
- `test_manage.py`：`manage.sh` 的可重复隔离端到端测试（使用临时目录副本与命令替身，绝不调用真实 `sudo` 或重启线上服务）。

## 手动安装与维护

推荐使用唯一管理入口 `manage.sh`（以普通用户执行；实际特权命令统一通过非交互 `sudo -n` 执行，不调用泛 `sudo -v` 预认证；不接入自动部署）：

```bash
# 1. 首次安装（从指定提交安装脚本与 unit，默认 HEAD；绝不覆盖已有/部分安装或 drop-in）
bash backend/server_monitor/manage.sh install --dry-run [git-ref]
bash backend/server_monitor/manage.sh install [git-ref]

# 2. 更新脚本（仅原子替换 host_health_monitor.py 并重启服务；不修改 unit/参数/日志）
bash backend/server_monitor/manage.sh update --dry-run [git-ref]
bash backend/server_monitor/manage.sh update [git-ref]

# 字节一致时显式强制重新安装、重启并验证
bash backend/server_monitor/manage.sh update --dry-run --force [git-ref]
bash backend/server_monitor/manage.sh update --force [git-ref]

# 3. 卸载（停止禁用 unit 并仅删除精确受管文件，不递归、保留日志与非受管文件）
bash backend/server_monitor/manage.sh uninstall --dry-run
bash backend/server_monitor/manage.sh uninstall
```

- **非交互提权（`sudo -n`）**：脚本不做泛 `sudo -v` 预认证，所有实际特权命令统一使用 `sudo -n` 执行，适配按具体命令放行的最小权限 `NOPASSWD` 策略并在缺少授权时快速失败而不阻塞密码提示；在需要输入 sudo 密码的主机上，可先在**同一个交互终端**手动执行 `sudo -v` 缓存凭据后再运行 `manage.sh`。
- **统一跨用户互斥锁**：`install` / `update` / `uninstall` 共用对 `/opt` 目录以只读 FD 加的 `flock` 互斥锁（该目录在安装前后稳定存在、跨用户同一把锁、不写 `/tmp` 共享锁文件）；`--dry-run` 不提权、不加锁、不写生产路径。
- **固定常量与范围边界**：仓库根目录（按脚本自身位置定位）、解释器（`/usr/bin/python3`）、安装/日志路径、唯一服务名（`host-health-monitor.service`）与校验超时均在脚本内固定为 `readonly`，不接受环境变量覆盖。
- **`install` 保障**：先在 `umask 077` 私有临时目录以普通用户运行提交内的单测 -> 校验 unit 配置（含 `ExecStart`、`ProtectHome=yes`、日志路径）及目标机 `User`/`Group` 账号与日志读取权限 -> 拒绝覆盖任何已有或部分安装、wants 软链或 drop-in -> 原子安装脚本（`root:root 0755`）与 unit（`root:root 0644`），`daemon-reload` 并 `enable --now`，校验 `active/running`、`enabled`、稳定新 PID 与新采样；任一步失败则回滚本次新建的 unit/脚本/空目录，保留日志并返回非零。
- **`update` 保障**：先在私有临时目录跑单测 -> 若目标字节一致且未传 `--force`，服务健康则跳过安装与重启，服务不健康则明确报错退出非零 -> 字节变化或传 `--force` 时，原子替换 `/opt/host-health-monitor/host_health_monitor.py` 并只重启 `host-health-monitor.service`，校验 `active/running`、同一稳定新 PID 与 `metrics.jsonl` 新采样；失败则原子恢复旧脚本并尝试重启恢复监控，且仍返回非零。`update` 不修改 unit、不改参数、保留 `ProtectHome=yes` 与日志。
- **`uninstall` 保障**：校验现役 unit 归属（遇第三方 unit、软链或任何 drop-in 覆盖立即拒绝）-> `disable --now` -> 仅删除精确受管文件 `/etc/systemd/system/host-health-monitor.service` 与 `/opt/host-health-monitor/host_health_monitor.py`（绝不递归删除，`/opt/host-health-monitor` 仅在为空时 `rmdir`，保留非受管文件与 `/var/log/host-health-monitor` 日志）-> 校验终态（文件已移除、`LoadState=not-found`、`ActiveState=inactive`、`MainPID=0`、日志目录保留）。

> **目标机账号与参数调整说明**：示例 unit 中的 `User=ubuntu` 与 `Group=adm` 对应现役主机配置。部署到其他机器时，请先确认目标机存在对应的非特权运行用户与日志读取用户组（或在目标机手动编辑 `/etc/systemd/system/host-health-monitor.service` 后执行 `sudo systemctl daemon-reload && sudo systemctl restart host-health-monitor.service`）；若更改脚本位置或日志目录，同步调整 `ExecStart`、`LogsDirectory` 与 `ReadWritePaths`。

## 验证

- 检查服务状态与 systemd 日志：

  ```bash
  systemctl status host-health-monitor.service
  journalctl -u host-health-monitor.service -n 50 --no-pager
  ```

- 检查本地 JSONL 日志与权限（目录 `0750`，文件 `0640`）：

  ```bash
  ls -la /var/log/host-health-monitor/
  tail -n 5 /var/log/host-health-monitor/metrics.jsonl
  ```

- 隔离单次冒烟检查（不改线上服务，输出写入临时目录）：

  ```bash
  python3 backend/server_monitor/host_health_monitor.py \
    --log-dir /tmp/host-health-monitor-check \
    --interval 1 --mem-threshold 1 --max-samples 2
  ```

## 日志

- **默认目录**：`/var/log/host-health-monitor`（systemd 通过 `LogsDirectory=host-health-monitor`、`LogsDirectoryMode=0750` 与 `UMask=0027` 管理权限；脚本写入文件权限固定为 `0640`）。
- **`metrics.jsonl`**（及轮转 `.1`–`.7`）：每次采样追加一条 JSONL，记录北京/UTC 时间戳（`ts`/`ts_utc`）、基于 `MemAvailable` 的内存与 swap 统计、CPU 占比与 iowait、`load1/5/15`、内存 PSI（`psi_mem`）、根分区磁盘占用（`root_disk`）、`mem_high`、`snapshot_triggered`。默认单文件上限 5 MiB、保留 7 份备份（总计 `<= 40 MiB`）。
- **`snapshots.jsonl`**（及轮转 `.1`–`.4`）：仅当 `mem_used_pct >= --mem-threshold` 且已过冷却期时写入，记录内存/swap/PSI 摘要和 Top-N RSS 进程（仅保留 `pid`、`ppid`、`comm`、`rss_kb`、`rss_mib` 与白名单归一化后的 `role`；绝不读取 `/proc/<pid>/environ`，也不记录原始 `cmdline`、token、URL 或路径）。默认单文件上限 2 MiB、保留 4 份备份（总计 `<= 10 MiB`）。
- **服务标准输出/错误**：写入 `journald`（`StandardOutput=journal` / `StandardError=journal`）。

## 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--log-dir` | `/var/log/host-health-monitor` | 本地 JSONL 日志目录 |
| `--proc-root` | `/proc` | procfs 根路径（仅隔离测试覆盖） |
| `--disk-path` | `/` | 磁盘容量采样挂载路径 |
| `--interval` | `10.0` | 采样间隔（秒，必须 `> 0`） |
| `--mem-threshold` | `85.0` | 触发高内存快照的 `MemAvailable` 使用率阈值（`0`–`100`） |
| `--snapshot-cooldown` | `60.0` | 两次进程快照之间的最小冷却间隔（秒） |
| `--top-n` | `20` | 每次快照记录的 Top-RSS 进程数量 |
| `--metrics-max-bytes` | `5242880`（5 MiB） | `metrics.jsonl` 单文件轮转上限（字节，必须 `>= 512`） |
| `--metrics-backups` | `7` | `metrics.jsonl` 保留轮转备份数 |
| `--snapshots-max-bytes` | `2097152`（2 MiB） | `snapshots.jsonl` 单文件轮转上限（字节，必须 `>= 512`） |
| `--snapshots-backups` | `4` | `snapshots.jsonl` 保留轮转备份数 |
| `--max-samples` | `0` | 采样 N 次后退出（`0` 表示持续运行，用于单次验证） |

## 测试命令

```bash
# 运行全部单测（含监控核心单测 + manage.sh 隔离管理测试）
python3 -m unittest discover -s backend/server_monitor -p 'test_*.py' -v
```

也可单独运行或通过 `pytest` 执行：

```bash
python3 backend/server_monitor/test_host_health_monitor.py
python3 backend/server_monitor/test_manage.py
python3 -m pytest backend/server_monitor -v
```
