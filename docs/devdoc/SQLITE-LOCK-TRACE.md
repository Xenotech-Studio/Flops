# SQLite 写锁追踪（`logs/sqlite_lock.jsonl`）

`database is locked` 只告诉你谁在等锁，不告诉你谁在持锁。`backend/infra/sqlite_trace.py`
只观测、不改语义：事务方式、`busy_timeout`、重试、业务异常全部不变。

## 覆盖范围

- **覆盖**：server 进程里所有经 `infra.sqlite.get_conn()` / `transaction()` 的 `flops.sqlite`
  读写（`_connect()` 用 `factory=TracedConnection`）。连接上的 `execute` / `executemany` /
  `executescript`、游标上的同名方法、`commit()` / `rollback()` / `with conn:` 都经计时游标。
- **不覆盖**：独立库（`*.protected-replies.sqlite`、LLM 请求归档、ASR 录音库）；
  手动运行的脚本与 CLI（`migrate_inbound`、`backend/scripts/*`）及任何外部进程 ——
  它们只能在锁失败时的 OS 快照里以 PID + `/proc/<pid>/comm` 出现。

## 事件与字段口径

| 事件 | 何时写 |
| --- | --- |
| `trace_ready` | 每个进程第一次建连接时一条，证明观测代码已加载、sink 可写 |
| `lock_failure` | 语句以 BUSY/LOCKED 失败（每次都记） |
| `write_txn` | 写事务释放时：获取 ≥200ms、持有 ≥500ms，或曾被某次 `lock_failure` 观察到 |
| `autocommit_write` | 单次调用内开始并结束的慢写（autocommit 语句或 `executescript`，≥500ms） |

- `acquire_op_ms`：执行完即可确认已持写锁的那个操作的耗时。只有 `BEGIN IMMEDIATE/EXCLUSIVE`
  是纯等锁（`acquire_wait_separable: true`）；deferred 事务的首条写（本次事故的
  `UPDATE conversations SET id = id`）包含语句执行，不能当作等锁时长。
- `hold_ms`：从确认获取到 COMMIT/ROLLBACK 结束，是真实持锁时长的**下界**。
- `executescript` 和 autocommit 写无法可靠切分等锁与持锁，只给 `op_ms`，不给持锁时长。
- `lock_failure.op_ms` 与 `busy_timeout_ms`：`returned_before_busy_timeout` 只说明提前返回，
  不足以单独判定 BUSY_SNAPSHOT；`sqlite_errorcode/name` 只在 Python ≥3.11 时有值。
- `in_process_holders`：失败**那一刻**本进程登记在册的写事务（线程、调用点、对话 id）。
- `os_locks`：失败之后由探针线程读 `/proc/locks`，按实际 `-shm` 的 dev:inode 过滤，标出
  WAL 锁位（120 write / 121 ckpt / 122 recover / 123–127 read / 128 dms）。
  **只代表观察时刻**（`latency_ms`），锁可能已释放或换手；外部 PID 不能直接认定为原持锁者。

## 候选与确认

- **确认**：`write_txn.blocked_waiters[].held_entire_wait = true` —— 该事务在等锁方开始之前
  就已持锁，直到等锁方失败时仍持有。SQLite 单写者，所以它就是整段等待的阻塞者。
- **候选**：`candidate_acquired_during_wait`（等待中途换手）、`os_locks` 里的外部 PID、
  `own_pid_untracked_connection`（本进程持锁但不在登记表，如未接入的独立连接）、
  `no_writer_observed`（快照时锁已释放）。

## 下一次去哪查

1. `logs/sqlite_lock.jsonl`（轮转 10MB×5）按时间找 `lock_failure`，读 `in_process_holders`
   和 `os_locks.attribution_at_observation`。
2. 用 `event_id` 找对应的 `write_txn.blocked_waiters`，看是否 `confirmed`，再看其
   `callsite` / `context`（对话 id）/ `hold_ms`。
3. 外部 PID：只有 `comm`；需要更多信息时人工核对当时的进程。

隐私：不记 SQL 文本与参数、正文、完整命令行、环境变量、凭据；表名只取标识符。
`FLOPS_SQLITE_LOCK_TRACE=0` 关闭；`FLOPS_SQLITE_LOCK_LOG` 改落点。
采集、队列、写日志失败只累加内部计数，不影响业务结果和异常。
