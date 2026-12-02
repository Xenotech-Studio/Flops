"""Write-lock tracing for the shared Flops SQLite connection (observation only).

Why: a ``database is locked`` failure names only the waiter. This module records
enough metadata to attribute the next one: who held the write lock, from which
call site, for how long — without changing transaction semantics, timeouts or
retries. ``infra.sqlite._connect`` builds connections with
:func:`connection_factory`; everything else is passive.

Events (one JSON object per line in ``logs/sqlite_lock.jsonl``, rotated, bounded):

``trace_ready``
    Once per process, when the first traced connection is opened.
``lock_failure``
    A statement failed with SQLITE_BUSY/LOCKED. Carries the waiter's stage and
    operation time, the in-process write holders registered *at that moment*,
    and an OS lock snapshot of the WAL ``-shm`` lock bytes taken shortly after.
``write_txn``
    Emitted at release (COMMIT/ROLLBACK) of a write transaction that was slow to
    acquire, held long, or was observed by a ``lock_failure``.
``autocommit_write``
    A slow write that began and ended inside one call (autocommit statement or
    ``executescript``); its lock wait and hold cannot be separated.

Field semantics (see ``docs/devdoc/SQLITE-LOCK-TRACE.md``):

* ``acquire_op_ms`` is the duration of the operation after which the write lock
  is confirmed held. Only for ``BEGIN IMMEDIATE/EXCLUSIVE`` is that pure lock
  acquisition (``acquire_wait_separable``); for a deferred transaction's first
  write it also contains statement execution.
* ``hold_ms`` runs from that confirmation point to the end of COMMIT/ROLLBACK —
  a lower bound of the real hold, never an over-report.
* ``blocked_waiters[].held_entire_wait`` is true when this transaction already
  held the lock before the waiter started and still held it when the waiter
  failed: with a single SQLite writer that confirms it blocked the waiter for the
  whole wait. Otherwise the overlap is only a candidate.
* OS lock snapshots describe the observation instant only; the lock may have
  been released or handed over since the failure.

Never recorded: SQL text, parameters, row content, full command lines,
environment, credentials. Tracing failures are counted and swallowed; business
results and exceptions are untouched. ``FLOPS_SQLITE_LOCK_TRACE=0`` disables it.
"""
from __future__ import annotations

import itertools
import json
import logging
import logging.handlers
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from typing_extensions import Self, override

from infra.paths import REPO_ROOT, logs_dir

TRACE_VERSION = 1
SLOW_ACQUIRE_MS = 200.0
SLOW_HOLD_MS = 500.0
SLOW_AUTOCOMMIT_MS = 500.0
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5
_LOG_QUEUE_MAX = 2000
_PROBE_QUEUE_MAX = 64
_CALLSITE_FRAMES = 6

# WAL-index (-shm) lock bytes, see sqlite3 src/wal.c (WAL_WRITE_LOCK etc. + 120).
_SHM_LOCK_BYTES: Dict[int, str] = {
    120: "wal_write", 121: "wal_ckpt", 122: "wal_recover",
    123: "wal_read0", 124: "wal_read1", 125: "wal_read2", 126: "wal_read3", 127: "wal_read4",
    128: "wal_dms",
}
_PROC_LOCKS = "/proc/locks"

_DML = frozenset({"INSERT", "UPDATE", "DELETE", "REPLACE"})
_WRITE_LIKE = _DML | frozenset({"CREATE", "DROP", "ALTER"})
_LEAD_RE = re.compile(r"\s*(?:(?:--[^\n]*(?:\n|$)|/\*.*?\*/)\s*)*([A-Za-z]+)(?:\s+([A-Za-z]+))?", re.S)
_TABLE_RE = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+[A-Za-z]+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+[A-Za-z]+)?|DELETE\s+FROM)"
    r"\s+[\"`\[]?([A-Za-z_][A-Za-z0-9_]{0,63})",
    re.I,
)
_CONTEXT_RE = re.compile(r"[^A-Za-z0-9_.\-]")

_SKIP_FRAME_FILES = (
    os.path.normcase(os.path.abspath(__file__)),
    os.path.normcase(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sqlite.py")),
)

_enabled = os.environ.get("FLOPS_SQLITE_LOCK_TRACE", "1") != "0"
_context_provider: Optional[Callable[[], Optional[str]]] = None
_txn_seq = itertools.count(1)
_event_seq = itertools.count(1)

_registry_lock = threading.Lock()
_holders: Dict[int, "_Txn"] = {}

_stats_lock = threading.Lock()
_stats: Dict[str, int] = {"events": 0, "dropped": 0, "errors": 0}

_start_lock = threading.Lock()
_log_queue: "Optional[queue.Queue[Optional[Dict[str, Any]]]]" = None
_probe_queue: "Optional[queue.Queue[Optional[Tuple[Dict[str, Any], str]]]]" = None
_sink_override: Optional[Path] = None
_log_max_bytes = LOG_MAX_BYTES
_ready_emitted = False


def _bump(key: str) -> None:
    with _stats_lock:
        _stats[key] = _stats.get(key, 0) + 1


def stats() -> Dict[str, int]:
    with _stats_lock:
        return dict(_stats)


def enabled() -> bool:
    return _enabled


def set_context_provider(provider: Optional[Callable[[], Optional[str]]]) -> None:
    """Register a cheap callable returning a run/conversation correlation id."""
    global _context_provider
    _context_provider = provider


def _context() -> Optional[str]:
    provider = _context_provider
    if provider is None:
        return None
    try:
        value = provider()
    except Exception:
        _bump("errors")
        return None
    if not isinstance(value, str) or not value:
        return None
    return _CONTEXT_RE.sub("_", value)[:80]


def _lead(sql: str) -> Tuple[str, str]:
    match = _LEAD_RE.match(sql)
    if match is None:
        return "", ""
    return match.group(1).upper(), (match.group(2) or "").upper()


def _table(sql: str) -> Optional[str]:
    match = _TABLE_RE.match(sql)
    return match.group(1) if match else None


def _callsite() -> List[str]:
    out: List[str] = []
    frame: Optional[FrameType] = sys._getframe(2)  # pyright: ignore[reportPrivateUsage] —— 只取调用点，比 traceback 便宜
    root = str(REPO_ROOT) + os.sep
    while frame is not None and len(out) < _CALLSITE_FRAMES:
        filename = frame.f_code.co_filename
        if os.path.normcase(filename) not in _SKIP_FRAME_FILES and filename.startswith(root):
            out.append(f"{filename[len(root):]}:{frame.f_lineno}:{frame.f_code.co_name}")
        frame = frame.f_back
    return out


def _safe_callsite() -> List[str]:
    try:
        return _callsite()
    except Exception:
        _bump("errors")
        return []


def _wall(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


def _sink_path() -> Path:
    if _sink_override is not None:
        return _sink_override
    explicit = os.environ.get("FLOPS_SQLITE_LOCK_LOG")
    if explicit:
        return Path(explicit)
    test_root = os.environ.get("FLOPS_TEST_ROOT")
    if test_root and ("pytest" in sys.modules or os.environ.get("FLOPS_TESTING") == "1"):
        return Path(test_root) / "logs" / "sqlite_lock.jsonl"
    return logs_dir() / "sqlite_lock.jsonl"


class _QuietRotatingHandler(logging.handlers.RotatingFileHandler):
    @override
    def handleError(self, record: logging.LogRecord) -> None:
        _bump("errors")


def _writer_loop(q: "queue.Queue[Optional[Dict[str, Any]]]") -> None:
    handler: Optional[_QuietRotatingHandler] = None
    while True:
        item = q.get()
        try:
            if item is None:
                return
            if handler is None:
                path = _sink_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                handler = _QuietRotatingHandler(
                    str(path), maxBytes=_log_max_bytes, backupCount=LOG_BACKUP_COUNT,
                    encoding="utf-8", delay=True,
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
            line = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            handler.emit(logging.LogRecord("flops.sqlite_lock", logging.INFO, "", 0, line, None, None))
            handler.flush()
        except Exception:
            _bump("errors")
        finally:
            q.task_done()


def _probe_loop(q: "queue.Queue[Optional[Tuple[Dict[str, Any], str]]]") -> None:
    while True:
        item = q.get()
        try:
            if item is None:
                return
            event, db_path = item
            try:
                event["os_locks"] = _os_lock_snapshot(db_path, event)
            except Exception as exc:
                event["os_locks"] = {"error": type(exc).__name__}
            event.pop("_t_wall", None)
            _enqueue(event)
        except Exception:
            _bump("errors")
        finally:
            q.task_done()


def _ensure_threads() -> bool:
    global _log_queue, _probe_queue
    if _log_queue is not None and _probe_queue is not None:
        return True
    with _start_lock:
        if _log_queue is None:
            lq: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=_LOG_QUEUE_MAX)
            threading.Thread(target=_writer_loop, args=(lq,), name="flops-sqlite-lock-log", daemon=True).start()
            _log_queue = lq
        if _probe_queue is None:
            pq: "queue.Queue[Optional[Tuple[Dict[str, Any], str]]]" = queue.Queue(maxsize=_PROBE_QUEUE_MAX)
            threading.Thread(target=_probe_loop, args=(pq,), name="flops-sqlite-lock-probe", daemon=True).start()
            _probe_queue = pq
    return True


def _enqueue(event: Dict[str, Any]) -> None:
    try:
        _ensure_threads()
        assert _log_queue is not None
        _log_queue.put_nowait(event)
        _bump("events")
    except queue.Full:
        _bump("dropped")
    except Exception:
        _bump("errors")


def flush(timeout: float = 5.0) -> bool:
    """Wait until queued probes and log lines are written (tests / diagnostics)."""
    deadline = time.monotonic() + timeout
    for q in (_probe_queue, _log_queue):
        if q is None:
            continue
        while q.unfinished_tasks:  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType] —— queue.Queue 的公开计数属性，typeshed 未声明
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)
    return True


def configure_for_tests(sink: Optional[Path], *, max_bytes: int = LOG_MAX_BYTES) -> None:
    """Point the sink elsewhere and restart the writer (tests only)."""
    global _sink_override, _log_queue, _log_max_bytes
    flush()
    with _start_lock:
        old = _log_queue
        _log_queue = None
        _sink_override = sink
        _log_max_bytes = max_bytes
    if old is not None:
        try:
            old.put_nowait(None)
        except Exception:
            pass


def _dev_id(st: os.stat_result) -> str:
    return f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"


def _os_lock_snapshot(db_path: str, event: Dict[str, Any]) -> Dict[str, Any]:
    """POSIX lock records on the WAL -shm and the database file at this instant."""
    observed = time.time()
    own_pid = os.getpid()
    targets: Dict[str, str] = {}
    for label, path in (("shm", db_path + "-shm"), ("db", db_path)):
        try:
            targets[_dev_id(os.stat(path))] = label
        except OSError:
            continue
    entries: List[Dict[str, Any]] = []
    with open(_PROC_LOCKS, "r", encoding="ascii", errors="replace") as fh:
        text = fh.read()
    for raw in text.splitlines():
        parts = raw.split()
        blocked = "->" in parts
        if blocked:
            parts.remove("->")
        if len(parts) < 8:
            continue
        label = targets.get(parts[5])
        if label is None:
            continue
        try:
            pid = int(parts[4])
            start = int(parts[6])
            end = None if parts[7] == "EOF" else int(parts[7])
        except ValueError:
            continue
        entry: Dict[str, Any] = {
            "file": label, "class": parts[1], "type": parts[3], "pid": pid,
            "start": start, "end": end, "blocked": blocked,
        }
        if label == "shm":
            hi = 128 if end is None else min(end, 128)
            entry["slots"] = [_SHM_LOCK_BYTES[b] for b in range(max(start, 120), hi + 1) if b in _SHM_LOCK_BYTES]
        entries.append(entry)
    writers = sorted({e["pid"] for e in entries
                      if e["file"] == "shm" and e["type"] == "WRITE" and not e["blocked"]
                      and "wal_write" in e.get("slots", [])})
    comms: Dict[str, str] = {}
    for pid in sorted({e["pid"] for e in entries if e["pid"] not in (own_pid, -1)}):
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as fh:
                comms[str(pid)] = fh.read().strip()[:32]
        except OSError:
            comms[str(pid)] = "?"
    holders = bool(event.get("in_process_holders"))
    if writers and own_pid in writers and holders:
        attribution = "in_process_registered"
    elif writers and own_pid in writers:
        attribution = "own_pid_untracked_connection"
    elif writers:
        attribution = "external_pid"
    elif holders:
        attribution = "in_process_registered_os_not_seen"
    else:
        attribution = "no_writer_observed"
    return {
        "observed_at": _wall(observed),
        "latency_ms": round((observed - float(event.get("_t_wall", observed))) * 1000, 2),
        "files_found": sorted(set(targets.values())),
        "wal_write_pids": writers,
        "entries": entries[:32],
        "comm": comms,
        "attribution_at_observation": attribution,
    }


class _Txn:
    __slots__ = (
        "txn_id", "mode", "began_mono", "acquired_mono", "acquired_wall", "acquire_op",
        "acquire_op_ms", "acquire_wait_separable", "kind", "table", "callsite", "context",
        "thread_id", "thread_name", "waiters",
    )

    def __init__(self, mode: str, began_mono: float) -> None:
        self.txn_id = f"{os.getpid()}-t{next(_txn_seq)}"
        self.mode = mode
        self.began_mono = began_mono
        self.acquired_mono: Optional[float] = None
        self.acquired_wall: Optional[float] = None
        self.acquire_op = ""
        self.acquire_op_ms: Optional[float] = None
        self.acquire_wait_separable = False
        self.kind = ""
        self.table: Optional[str] = None
        self.callsite: List[str] = []
        self.context: Optional[str] = None
        self.thread_id = threading.get_native_id()
        self.thread_name = threading.current_thread().name
        self.waiters: List[Tuple[str, float]] = []

    def holder_view(self, now_mono: float) -> Dict[str, Any]:
        acquired = self.acquired_mono if self.acquired_mono is not None else now_mono
        return {
            "txn_id": self.txn_id, "thread_id": self.thread_id, "thread": self.thread_name,
            "mode": self.mode, "acquire_op": self.acquire_op,
            "held_ms_at_observation": round((now_mono - acquired) * 1000, 2),
            "kind": self.kind, "table": self.table, "callsite": self.callsite, "context": self.context,
        }


_Token = Tuple[bool, float, str, str]


class TracedConnection(sqlite3.Connection):
    """sqlite3.Connection that measures write-lock acquisition and hold times."""

    trace_db_path: str = ""
    trace_busy_timeout_ms: Optional[int] = None
    _trace_txn: Optional[_Txn] = None

    @override
    def cursor(self, factory: Any = None) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride] —— 统一换成计时游标；外部显式传 factory 时原样尊重
        return super().cursor(factory if factory is not None else TracedCursor)

    @override
    def commit(self) -> None:
        token = self._trace_before("COMMIT", "api")
        try:
            super().commit()
        except BaseException as exc:
            self._trace_after(token, exc)
            raise
        self._trace_after(token, None)

    @override
    def rollback(self) -> None:
        token = self._trace_before("ROLLBACK", "api")
        try:
            super().rollback()
        except BaseException as exc:
            self._trace_after(token, exc)
            raise
        self._trace_after(token, None)

    @override
    def __exit__(
        self, type: Optional[type[BaseException]], value: Optional[BaseException],
        traceback: Optional[TracebackType], /,
    ) -> Literal[False]:
        token = self._trace_before("COMMIT" if type is None else "ROLLBACK", "api")
        try:
            result = super().__exit__(type, value, traceback)
        except BaseException as exc:
            self._trace_after(token, exc)
            raise
        self._trace_after(token, None)
        return result

    def _trace_before(self, sql: str, via: str) -> Optional[_Token]:
        if not _enabled:
            return None
        try:
            return (self.in_transaction, time.perf_counter(), sql, via)
        except Exception:
            _bump("errors")
            return None

    def _trace_after(self, token: Optional[_Token], exc: Optional[BaseException]) -> None:
        if token is None:
            return
        try:
            self._trace_transition(token, exc)
        except Exception:
            _bump("errors")

    def _trace_transition(self, token: _Token, exc: Optional[BaseException]) -> None:
        was_in, t0, sql, via = token
        t1 = time.perf_counter()
        now_in = self.in_transaction
        op_ms = (t1 - t0) * 1000
        txn = self._trace_txn
        script = via == "script"
        if exc is not None and _is_lock_error(exc):
            self._trace_lock_failure(sql, via, was_in, txn, t0, t1, exc)
        if not was_in and now_in:
            kind, second = _lead(sql)
            mode = "deferred"
            new = _Txn(mode, t0)
            if script:
                new.mode = "script"
            elif kind == "BEGIN" and second in ("IMMEDIATE", "EXCLUSIVE"):
                new.mode = second.lower()
                self._trace_acquired(new, t1, "begin_" + new.mode, op_ms, True, kind, None)
            elif kind in _DML:
                # Python's implicit BEGIN (isolation_level != None) + the write in one call.
                new.mode = "implicit"
                self._trace_acquired(new, t1, "implicit_begin_write", op_ms, False, kind, _table(sql))
            elif kind == "SAVEPOINT":
                new.mode = "savepoint"
            self._trace_txn = new
        elif was_in and now_in:
            if txn is not None and txn.acquired_mono is None and exc is None and not script:
                kind, _ = _lead(sql)
                if kind in _DML:
                    self._trace_acquired(txn, t1, "first_write", op_ms, False, kind, _table(sql))
        elif was_in and not now_in:
            self._trace_txn = None
            if txn is not None and txn.acquired_mono is not None:
                kind, _ = _lead(sql)
                release = "script" if script else (kind.lower() if kind in ("COMMIT", "END", "ROLLBACK", "RELEASE") else "other")
                self._trace_released(txn, t1, release, op_ms, exc)
        elif exc is None and op_ms >= SLOW_AUTOCOMMIT_MS:
            kind, _ = _lead(sql)
            if script or kind in _WRITE_LIKE:
                _enqueue({
                    "event": "autocommit_write", "v": TRACE_VERSION, "ts": _wall(time.time()),
                    "pid": os.getpid(), "thread_id": threading.get_native_id(),
                    "thread": threading.current_thread().name,
                    "via": via, "kind": "SCRIPT" if script else kind, "table": None if script else _table(sql),
                    "op_ms": round(op_ms, 2), "acquire_wait_separable": False,
                    "note": "lock wait and hold not separable within one call",
                    "callsite": _safe_callsite(), "context": _context(),
                })

    def _trace_acquired(
        self, txn: _Txn, t1: float, op: str, op_ms: float, separable: bool, kind: str, table: Optional[str],
    ) -> None:
        txn.acquired_mono = t1
        txn.acquired_wall = time.time()
        txn.acquire_op = op
        txn.acquire_op_ms = op_ms
        txn.acquire_wait_separable = separable
        txn.kind = kind
        txn.table = table
        txn.callsite = _safe_callsite()
        txn.context = _context()
        with _registry_lock:
            _holders[id(self)] = txn

    def _trace_released(
        self, txn: _Txn, t1: float, release: str, op_ms: float, exc: Optional[BaseException],
    ) -> None:
        with _registry_lock:
            if _holders.get(id(self)) is txn:
                del _holders[id(self)]
            waiters = list(txn.waiters)
        assert txn.acquired_mono is not None
        hold_ms = (t1 - txn.acquired_mono) * 1000
        acquire_ms = txn.acquire_op_ms or 0.0
        if not waiters and hold_ms < SLOW_HOLD_MS and acquire_ms < SLOW_ACQUIRE_MS:
            return
        _enqueue({
            "event": "write_txn", "v": TRACE_VERSION, "ts": _wall(time.time()),
            "pid": os.getpid(), "txn_id": txn.txn_id, "thread_id": txn.thread_id, "thread": txn.thread_name,
            "mode": txn.mode, "acquire_op": txn.acquire_op,
            "acquire_op_ms": None if txn.acquire_op_ms is None else round(txn.acquire_op_ms, 2),
            "acquire_wait_separable": txn.acquire_wait_separable,
            "acquired_at": None if txn.acquired_wall is None else _wall(txn.acquired_wall),
            "hold_ms": round(hold_ms, 2), "hold_basis": "confirmed_acquisition_to_release_end (lower bound)",
            "release_op": release, "release_op_ms": round(op_ms, 2),
            "outcome": "error" if exc is not None else ("rollback" if release == "rollback" else "commit"),
            "error_class": None if exc is None else type(exc).__name__,
            "kind": txn.kind, "table": txn.table, "callsite": txn.callsite, "context": txn.context,
            "slow_acquire": acquire_ms >= SLOW_ACQUIRE_MS, "slow_hold": hold_ms >= SLOW_HOLD_MS,
            "blocked_waiters": [
                {"event_id": event_id, "held_entire_wait": txn.acquired_mono <= wait_start,
                 "attribution": "confirmed" if txn.acquired_mono <= wait_start else "candidate_acquired_during_wait"}
                for event_id, wait_start in waiters
            ],
        })

    def _trace_lock_failure(
        self, sql: str, via: str, was_in: bool, txn: Optional[_Txn],
        t0: float, t1: float, exc: BaseException,
    ) -> None:
        kind, second = _lead(sql)
        if via == "script":
            stage = "script"
        elif kind == "BEGIN" and not was_in:
            stage = "begin_" + (second.lower() if second in ("IMMEDIATE", "EXCLUSIVE") else "deferred")
        elif kind in ("COMMIT", "END"):
            stage = "commit"
        elif kind in _DML and was_in and txn is not None and txn.acquired_mono is None:
            stage = "first_write"
        elif kind in _DML and was_in:
            stage = "in_write_txn"
        elif kind in _DML:
            stage = "autocommit_write"
        else:
            stage = "other_" + (kind.lower() or "unknown")
        separable = stage in ("begin_immediate", "begin_exclusive")
        op_ms = (t1 - t0) * 1000
        event_id = f"{os.getpid()}-e{next(_event_seq)}"
        now_wall = time.time()
        with _registry_lock:
            holders = [h for key, h in _holders.items() if key != id(self)]
            for holder in holders:
                holder.waiters.append((event_id, t0))
            views = [h.holder_view(t1) for h in holders]
        busy_ms = self.trace_busy_timeout_ms
        event: Dict[str, Any] = {
            "event": "lock_failure", "v": TRACE_VERSION, "event_id": event_id, "ts": _wall(now_wall),
            "pid": os.getpid(), "thread_id": threading.get_native_id(), "thread": threading.current_thread().name,
            "stage": stage, "via": via, "kind": kind or None, "table": _table(sql) if kind in _DML else None,
            "op_ms": round(op_ms, 2), "acquire_wait_separable": separable,
            "op_ms_basis": "lock acquisition" if separable else "statement execution incl. any lock wait",
            "busy_timeout_ms": busy_ms,
            "returned_before_busy_timeout": None if busy_ms is None else op_ms < busy_ms * 0.9,
            "error": _lock_error_label(exc),
            "sqlite_errorcode": getattr(exc, "sqlite_errorcode", None),
            "sqlite_errorname": getattr(exc, "sqlite_errorname", None),
            "callsite": _safe_callsite(), "context": _context(),
            "in_process_holders": views,
            "_t_wall": now_wall,
        }
        try:
            _ensure_threads()
            assert _probe_queue is not None
            _probe_queue.put_nowait((event, self.trace_db_path))
        except queue.Full:
            _bump("dropped")
            event["os_locks"] = {"error": "probe_queue_full"}
            event.pop("_t_wall", None)
            _enqueue(event)


def _is_lock_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and _lock_error_label(exc) is not None


def _lock_error_label(exc: BaseException) -> Optional[str]:
    text = str(exc).lower()
    if "database table is locked" in text:
        return "table_locked"
    if "database is locked" in text:
        return "database_locked"
    if "database is busy" in text:
        return "database_busy"
    return None


class TracedCursor(sqlite3.Cursor):
    """Cursor whose execute* calls report transaction transitions to the connection."""

    def _traced_conn(self) -> Optional[TracedConnection]:
        conn = self.connection
        return conn if isinstance(conn, TracedConnection) else None

    @override
    def execute(self, sql: str, parameters: Any = (), /) -> Self:
        conn = self._traced_conn()
        token = conn._trace_before(sql, "execute") if conn is not None else None  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
        try:
            super().execute(sql, parameters)
        except BaseException as exc:
            if conn is not None:
                conn._trace_after(token, exc)  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
            raise
        if conn is not None:
            conn._trace_after(token, None)  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
        return self

    @override
    def executemany(self, sql: str, seq_of_parameters: Any, /) -> Self:
        conn = self._traced_conn()
        token = conn._trace_before(sql, "executemany") if conn is not None else None  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
        try:
            super().executemany(sql, seq_of_parameters)
        except BaseException as exc:
            if conn is not None:
                conn._trace_after(token, exc)  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
            raise
        if conn is not None:
            conn._trace_after(token, None)  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
        return self

    @override
    def executescript(self, sql_script: str, /) -> Self:  # pyright: ignore[reportIncompatibleMethodOverride] —— typeshed 3.10 的 executescript 参数名不同
        conn = self._traced_conn()
        token = conn._trace_before(sql_script, "script") if conn is not None else None  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
        try:
            super().executescript(sql_script)
        except BaseException as exc:
            if conn is not None:
                conn._trace_after(token, exc)  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
            raise
        if conn is not None:
            conn._trace_after(token, None)  # pyright: ignore[reportPrivateUsage] —— 同模块协作类
        return self


def connection_factory() -> type[sqlite3.Connection]:
    return TracedConnection if _enabled else sqlite3.Connection


def attach(conn: sqlite3.Connection, *, db_path: str, busy_timeout_ms: Optional[int]) -> None:
    """Record where this connection points; emit ``trace_ready`` once per process."""
    global _ready_emitted
    if not isinstance(conn, TracedConnection):
        return
    try:
        conn.trace_db_path = db_path
        conn.trace_busy_timeout_ms = busy_timeout_ms
        if not _ready_emitted:
            _ready_emitted = True
            _enqueue({
                "event": "trace_ready", "v": TRACE_VERSION, "ts": _wall(time.time()), "pid": os.getpid(),
                "db": os.path.basename(db_path), "busy_timeout_ms": busy_timeout_ms,
                "sqlite_version": sqlite3.sqlite_version,
                "thresholds_ms": {"acquire": SLOW_ACQUIRE_MS, "hold": SLOW_HOLD_MS, "autocommit": SLOW_AUTOCOMMIT_MS},
            })
    except Exception:
        _bump("errors")
