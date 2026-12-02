"""SQLite foundation for Flops persistence.

Single DB file at /home/ubuntu/database/flops.sqlite, source of truth for
conversation / message / compaction entities. Redis (db=7) keeps hot reads
and ZSET indexes; SQLite owns the full schema with foreign keys.

Entity tables are added in follow-up modules under this package. This file
only owns connection lifecycle, the schema bootstrap list, and the shared
transaction context manager.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Generator, Optional

from infra import sqlite_trace

# Prod default is the on-server path; FLOPS_SQLITE_PATH lets off-server (local
# dev) runs redirect to a writable location. Unset ⇒ identical to before.
DB_PATH = Path(os.getenv("FLOPS_SQLITE_PATH", "/home/ubuntu/database/flops.sqlite"))

_local = threading.local()
_schema_lock = threading.Lock()

# All DDL applied on first connection (idempotent — CREATE IF NOT EXISTS).
# Entity tables (conversations, messages, compactions, ...) are appended
# in follow-up steps; kept empty here so this file ships isolated.
_SCHEMA: list[str] = []


def _ensure_columns(  # pyright: ignore[reportUnusedFunction] —— 供各 *_data.py 姊妹模块跨文件 import
    conn: sqlite3.Connection, table: str, columns: dict[str, str]
) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col, decl in columns.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def _check_test_path(path: Path) -> None:
    # 收集顺序、继承的配置或遗漏 conftest 都不能让测试连接业务库。
    if "pytest" in sys.modules or os.environ.get("FLOPS_TESTING") == "1":
        root = os.environ.get("FLOPS_TEST_ROOT")
        if not root or not path.resolve().is_relative_to(Path(root).resolve()):
            raise RuntimeError(f"tests require an isolated SQLite path: {path}")


def _connect() -> sqlite3.Connection:
    _check_test_path(DB_PATH)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Lock tracing only observes (logs/sqlite_lock.jsonl); semantics stay identical.
    conn = sqlite3.connect(
        str(DB_PATH), check_same_thread=False, isolation_level=None,
        factory=sqlite_trace.connection_factory(),
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    sqlite_trace.attach(conn, db_path=str(DB_PATH.resolve()), busy_timeout_ms=5000)
    with _schema_lock:
        for stmt in _SCHEMA:
            conn.execute(stmt)
    return conn


def get_conn() -> sqlite3.Connection:
    _check_test_path(DB_PATH)
    conn: Optional[sqlite3.Connection] = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect()
        _local.conn = conn
    elif "pytest" in sys.modules or os.environ.get("FLOPS_TESTING") == "1":
        # 修改 DB_PATH 也不能放行测试启动前已经缓存的业务连接。
        for row in conn.execute("PRAGMA database_list"):
            if row[2]:
                _check_test_path(Path(row[2]))
    return conn


def after_commit(callback: Callable[[], None]) -> None:
    """Publish disposable indexes only after the enclosing SQLite batch commits."""
    if get_conn().in_transaction:
        callbacks = getattr(_local, "after_commit", None)
        if callbacks is None:
            raise RuntimeError("after_commit requires a managed transaction")
        callbacks.append(callback)
    else:
        callback()


@contextmanager
def transaction(*, immediate: bool = False) -> Generator[sqlite3.Connection, None, None]:
    conn = get_conn()
    if conn.in_transaction:
        name = "nested_" + str(getattr(_local, "savepoint_seq", 0))
        _local.savepoint_seq = getattr(_local, "savepoint_seq", 0) + 1
        callbacks: list[Callable[[], None]] = getattr(_local, "after_commit", [])
        start = len(callbacks)
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
            conn.execute(f"RELEASE {name}")
        except BaseException:
            del callbacks[start:]
            conn.execute(f"ROLLBACK TO {name}")
            conn.execute(f"RELEASE {name}")
            raise
        return
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    _local.after_commit = []
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        _local.after_commit = []
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    callbacks = getattr(_local, "after_commit")
    _local.after_commit = []
    for callback in callbacks:
        callback()


def _now_ts() -> float:  # pyright: ignore[reportUnusedFunction] —— 供各 *_data.py 姊妹模块跨文件 import
    return datetime.now(timezone.utc).timestamp()
