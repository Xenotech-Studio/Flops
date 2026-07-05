"""Isolated SQLite foundation for FlowBase.

FlowBase owns its own DB file — ``/home/ubuntu/database/flowbase.db`` — kept
fully decoupled from the main ``flops.sqlite`` (conversations/messages) and from
FlowDoc's Redis/Yjs. This module owns nothing but connection lifecycle,
identifier validation, id generation, and the shared transaction context.

Design points (per Phase 0 spec):
  * WAL journal mode + ``busy_timeout = 5000`` so concurrent readers never
    block writers and writers wait politely instead of raising SQLITE_BUSY.
  * One connection per thread (``threading.local``); ``check_same_thread`` is
    False only because FastAPI's threadpool may hand the same request across
    threads — each thread still gets its own connection object.
  * Dynamic ``records_{table_id}`` physical tables interpolate an id into DDL,
    so every id that ever reaches a SQL string MUST pass ``safe_id`` first.
  * Backup: not automated in Phase 0. Operationally, ``flowbase.db`` +
    ``-wal`` / ``-shm`` sidecars can be copied with ``sqlite3 .backup`` or via
    filesystem snapshot while the process is quiesced. (Documented, not built.)
"""
from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

DB_PATH = Path("/home/ubuntu/database/flowbase.db")
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

_local = threading.local()
_pragma_lock = threading.Lock()

# ids that get interpolated into DDL (``records_{table_id}``) or into a JSON
# path (``$.field_001``) must match this — hex/lowercase-alnum + underscore
# only, so there is no way to smuggle SQL. base_id / table_id are generated as
# 32-char uuid4 hex; field ids are ``field_NNN``.
_SAFE_ID_RE = re.compile(r"^[a-z0-9_]+$")
_FIELD_ID_RE = re.compile(r"^field_[0-9]+$")


def new_id() -> str:
    """32-char lowercase hex id — safe to interpolate into a table name."""
    return uuid.uuid4().hex


def safe_id(value: str, *, kind: str = "id") -> str:
    """Assert ``value`` is safe to interpolate into SQL identifiers. Returns it
    unchanged on success; raises ValueError otherwise. Use for every base_id /
    table_id that reaches a DDL or ``records_{}`` table name."""
    if not isinstance(value, str) or not value or not _SAFE_ID_RE.match(value):
        raise ValueError(f"unsafe {kind}: {value!r}")
    return value


def is_field_id(value: str) -> bool:
    return isinstance(value, str) and bool(_FIELD_ID_RE.match(value))


def records_table(table_id: str) -> str:
    """Physical table name for a Table's rows, id-validated."""
    return f"records_{safe_id(table_id, kind='table_id')}"


def now_iso() -> str:
    """UTC ISO-8601 second-precision timestamp (matches SQLite ``datetime('now')``)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    with _pragma_lock:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def get_conn() -> sqlite3.Connection:
    conn: Optional[sqlite3.Connection] = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect()
        _local.conn = conn
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE so concurrent writers serialize at statement start
    rather than mid-transaction (avoids SQLITE_BUSY upgrade deadlocks under WAL)."""
    conn = get_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
