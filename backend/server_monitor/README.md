# Server Monitor (`host-health-monitor`)

独立、低开销的 Linux 主机健康监控归档，仅依赖 Python 3 标准库，只读 `/proc` 与根文件系统统计（`os.statvfs`），不开放网络端口、不发送外部通知。

## 运行边界

- **仅在 Linux / systemd 下独立运行**：依赖 Linux `/proc` 与 systemd 服务托管，不适用于 macOS / Windows。
- **不接入 Flops 生命周期**：不由 Flops backend 导入、启动、托管或停止，也不参与应用自动部署与重启；仅作主机运维侧归档，按需人工安装与维护。
- **不包含生产数据**：本目录仅归档源码、单元测试与 systemd unit 示例，不存放任何生产日志或主机运行数据。

## 文件说明

- `host_health_monitor.py`：主机健康采样与受限轮转 JSONL 日志写入脚本。
- `test_host_health_monitor.py`：隔离单元测试（使用临时目录和模拟 `/proc`，不制造内存压力、不触碰生产路径）。
- `host-health-monitor.service`：现役主机 systemd unit 原样示例（**部署到其他主机前必须按目标机调整**）。

## 手动安装与维护

1. 安装监控脚本（默认路径 `/opt/host-health-monitor/`）：

   ```bash
   sudo install -d -m 0755 /opt/host-health-monitor
   sudo install -m 0755 backend/server_monitor/host_health_monitor.py /opt/host-health-monitor/host_health_monitor.py
   ```

2. 安装并按目标机编辑 systemd unit：

   ```bash
   sudo install -m 0644 backend/server_monitor/host-health-monitor.service /etc/systemd/system/host-health-monitor.service
   sudoedit /etc/systemd/system/host-health-monitor.service
   ```

   > **特别说明**：示例 unit 中的 `User=ubuntu` 与 `Group=adm` 对应现役主机配置。部署到其他机器时，请务必按目标机实际存在的非特权运行用户与日志读取用户组调整 `User` / `Group`；若更改脚本位置或日志目录，同步调整 `ExecStart`、`LogsDirectory` 与 `ReadWritePaths`。

3. 加载配置并启动服务：

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now host-health-monitor.service
   ```

4. 日常更新与停用：

   - 更新脚本或 unit 后执行 `sudo systemctl daemon-reload && sudo systemctl restart host-health-monitor.service`。
   - 停用与卸载：`sudo systemctl disable --now host-health-monitor.service`，再按需删除 unit 文件与 `/opt/host-health-monitor/`。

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
python3 -m unittest discover -s backend/server_monitor -p 'test_*.py' -v
```

也可直接运行单测文件或通过 `pytest` 执行：

```bash
python3 backend/server_monitor/test_host_health_monitor.py
python3 -m pytest backend/server_monitor/test_host_health_monitor.py -v
```
