"""SQLite write-lock tracing: attribution evidence without changing semantics.

Runs on the sandbox database (root conftest). Real threads and a real child
process hold the write lock; waiters lower their own busy_timeout so the suite
stays fast. Production timeouts are untouched.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from infra import sqlite as db
from infra import sqlite_trace as trace

SECRET = "sk-TRACE-SECRET-4242"


@pytest.fixture()
def sink(tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "sqlite_lock.jsonl"
    trace.configure_for_tests(path)
    with db.transaction() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS lock_probe (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT OR IGNORE INTO lock_probe (id, v) VALUES (1, 'x')")
    yield path
    trace.configure_for_tests(None)


def events(path: Path) -> List[Dict[str, Any]]:
    assert trace.flush(10)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_thread(fn: Any) -> threading.Thread:
    t = threading.Thread(target=fn, name=f"probe-{fn.__name__}")
    t.start()
    return t


def short_busy(ms: int) -> None:
    db.get_conn().execute(f"PRAGMA busy_timeout = {ms}")


def test_same_process_holder_is_confirmed(sink: Path) -> None:
    acquired = threading.Event()
    holder_tid: List[int] = []

    def holder() -> None:
        holder_tid.append(threading.get_native_id())
        with db.transaction(immediate=True) as conn:
            conn.execute("UPDATE lock_probe SET v = ? WHERE id = 1", (SECRET,))
            acquired.set()
            time.sleep(0.8)

    errors: List[BaseException] = []

    def waiter() -> None:
        acquired.wait(5)
        short_busy(200)
        try:
            with db.transaction() as conn:  # deferred BEGIN + first write, like the incident
                conn.execute("UPDATE lock_probe SET v = v WHERE id = 1")
        except sqlite3.OperationalError as exc:
            errors.append(exc)

    h, w = run_thread(holder), run_thread(waiter)
    h.join(10), w.join(10)

    assert len(errors) == 1 and str(errors[0]) == "database is locked"
    evs = events(sink)
    failure = next(e for e in evs if e["event"] == "lock_failure")
    assert failure["stage"] == "first_write"
    assert failure["acquire_wait_separable"] is False
    assert failure["op_ms"] >= 150
    assert failure["returned_before_busy_timeout"] is False or failure["busy_timeout_ms"] == 5000
    [held] = failure["in_process_holders"]
    assert held["thread_id"] == holder_tid[0] and held["acquire_op"] == "begin_immediate"
    assert any("test_sqlite_lock_trace.py" in frame for frame in held["callsite"])
    os_locks = failure["os_locks"]
    assert os_locks["attribution_at_observation"] == "in_process_registered"
    assert os.getpid() in os_locks["wal_write_pids"]

    txn = next(e for e in evs if e["event"] == "write_txn" and e["txn_id"] == held["txn_id"])
    assert txn["acquire_wait_separable"] is True and txn["outcome"] == "commit"
    assert txn["hold_ms"] >= 700
    assert txn["blocked_waiters"] == [
        {"event_id": failure["event_id"], "held_entire_wait": True, "attribution": "confirmed"}
    ]


def test_external_writer_pid_is_observed(sink: Path) -> None:
    child = subprocess.Popen(
        [sys.executable, "-I", "-c",
         "import sqlite3,sys\n"
         "c=sqlite3.connect(sys.argv[1],isolation_level=None)\n"
         "c.execute('BEGIN IMMEDIATE'); c.execute('UPDATE lock_probe SET v=v WHERE id=1')\n"
         "print('held',flush=True); sys.stdin.read()\n"
         "c.execute('COMMIT')\n",
         str(db.DB_PATH)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        failures: List[BaseException] = []

        def waiter() -> None:
            short_busy(150)
            try:
                with db.transaction(immediate=True):
                    pass
            except sqlite3.OperationalError as exc:
                failures.append(exc)

        run_thread(waiter).join(10)
        assert len(failures) == 1
        failure = next(e for e in events(sink) if e["event"] == "lock_failure")
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(10)
    assert failure["stage"] == "begin_immediate" and failure["acquire_wait_separable"] is True
    assert failure["in_process_holders"] == []
    os_locks = failure["os_locks"]
    assert os_locks["wal_write_pids"] == [child.pid]
    assert os_locks["attribution_at_observation"] == "external_pid"
    assert os_locks["comm"][str(child.pid)].startswith("python")


def test_brief_lock_leaves_no_events(sink: Path) -> None:
    acquired = threading.Event()

    def holder() -> None:
        with db.transaction(immediate=True) as conn:
            conn.execute("UPDATE lock_probe SET v = v WHERE id = 1")
            acquired.set()
            time.sleep(0.05)

    def waiter() -> None:
        acquired.wait(5)
        with db.transaction() as conn:
            conn.execute("UPDATE lock_probe SET v = v WHERE id = 1")

    for t in (run_thread(holder), run_thread(waiter)):
        t.join(10)
    assert [e["event"] for e in events(sink) if e["event"] != "trace_ready"] == []


def test_handoff_holder_is_only_a_candidate(sink: Path) -> None:
    for _attempt in range(3):
        sink.unlink(missing_ok=True)
        first_held, first_done = threading.Event(), threading.Event()
        failures: List[BaseException] = []

        def first() -> None:
            with db.transaction(immediate=True):
                first_held.set()
                time.sleep(0.3)
            first_done.set()

        def second() -> None:
            first_done.wait(5)
            with db.transaction(immediate=True):
                time.sleep(0.9)

        def waiter() -> None:
            first_held.wait(5)
            short_busy(700)
            try:
                with db.transaction(immediate=True):
                    pass
            except sqlite3.OperationalError as exc:
                failures.append(exc)

        threads = [run_thread(first), run_thread(waiter), run_thread(second)]
        for t in threads:
            t.join(10)
        if failures:
            break
    else:
        pytest.skip("waiter won the lock race three times; handoff not reproduced")
    evs = events(sink)
    failure = next(e for e in evs if e["event"] == "lock_failure")
    [held] = failure["in_process_holders"]
    txn = next(e for e in evs if e["event"] == "write_txn" and e["txn_id"] == held["txn_id"])
    assert txn["blocked_waiters"][0]["attribution"] == "candidate_acquired_during_wait"
    assert txn["blocked_waiters"][0]["held_entire_wait"] is False


def test_tracing_failures_never_change_business_results(sink: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("trace boom")

    monkeypatch.setattr(trace, "_callsite", broken)
    monkeypatch.setattr(trace, "_PROC_LOCKS", "/nonexistent/locks")
    monkeypatch.setattr(trace, "SLOW_HOLD_MS", 0.0)
    before = trace.stats()["errors"]
    with db.transaction() as conn:
        conn.execute("UPDATE lock_probe SET v = ? WHERE id = 1", ("y",))
    assert db.get_conn().execute("SELECT v FROM lock_probe WHERE id = 1").fetchone()[0] == "y"
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute("INSERT INTO lock_probe (id, v) VALUES (1, 'dup')")
    assert trace.stats()["errors"] > before

    acquired, done = threading.Event(), threading.Event()
    failures: List[BaseException] = []

    def holder() -> None:
        with db.transaction(immediate=True):
            acquired.set()
            done.wait(5)

    def waiter() -> None:
        acquired.wait(5)
        short_busy(100)
        try:
            with db.transaction(immediate=True):
                pass
        except sqlite3.OperationalError as exc:
            failures.append(exc)
        done.set()

    for t in (run_thread(holder), run_thread(waiter)):
        t.join(10)
    assert [str(e) for e in failures] == ["database is locked"]
    failure = next(e for e in events(sink) if e["event"] == "lock_failure")
    assert failure["os_locks"] == {"error": "FileNotFoundError"}


def test_log_contains_only_allowlisted_metadata(sink: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trace, "SLOW_HOLD_MS", 0.0)
    monkeypatch.setattr(trace, "SLOW_AUTOCOMMIT_MS", 0.0)
    trace.set_context_provider(lambda: "conv/../" + "a" * 200)
    try:
        with db.transaction() as conn:
            conn.execute(f"UPDATE lock_probe SET v = '{SECRET}' /* {SECRET} */ WHERE id = 1")
            conn.executemany("UPDATE lock_probe SET v = ? WHERE id = 1", [(SECRET,)])
        db.get_conn().execute("UPDATE lock_probe SET v = ? WHERE id = 1", (SECRET,))
        db.get_conn().executescript(f"UPDATE lock_probe SET v = '{SECRET}' WHERE id = 1;")
    finally:
        trace.set_context_provider(None)
    text = sink.read_text(encoding="utf-8") if trace.flush(10) else ""
    assert SECRET not in text
    evs = events(sink)
    allowed = {
        "event", "v", "ts", "pid", "txn_id", "thread_id", "thread", "mode", "acquire_op", "acquire_op_ms",
        "acquire_wait_separable", "acquired_at", "hold_ms", "hold_basis", "release_op", "release_op_ms",
        "outcome", "error_class", "kind", "table", "callsite", "context", "slow_acquire", "slow_hold",
        "blocked_waiters", "via", "op_ms", "note", "db", "busy_timeout_ms", "sqlite_version", "thresholds_ms",
    }
    kinds = {e["event"] for e in evs}
    assert {"write_txn", "autocommit_write"} <= kinds
    for e in evs:
        assert set(e) <= allowed, set(e) - allowed
        if e.get("context") is not None:
            assert "/" not in e["context"] and len(e["context"]) <= 80
        if e.get("table") is not None:
            assert e["table"] == "lock_probe"


def test_transaction_semantics_unchanged(sink: Path) -> None:
    conn = db.get_conn()
    assert isinstance(conn, trace.TracedConnection)
    calls: List[str] = []
    with db.transaction(immediate=True) as c:
        c.execute("UPDATE lock_probe SET v = 'outer' WHERE id = 1")
        db.after_commit(lambda: calls.append("published"))
        with pytest.raises(ValueError):
            with db.transaction() as inner:
                inner.execute("UPDATE lock_probe SET v = 'inner' WHERE id = 1")
                raise ValueError("nested rollback")
        assert c.in_transaction
    assert calls == ["published"]
    assert conn.execute("SELECT v FROM lock_probe WHERE id = 1").fetchone()["v"] == "outer"
    with pytest.raises(RuntimeError):
        with db.transaction() as c:
            c.execute("UPDATE lock_probe SET v = 'lost' WHERE id = 1")
            raise RuntimeError("rollback")
    assert not conn.in_transaction
    assert conn.execute("SELECT v FROM lock_probe WHERE id = 1").fetchone()["v"] == "outer"
    assert trace._holders == {}  # pyright: ignore[reportPrivateUsage]

    plain = sqlite3.connect(str(db.DB_PATH), factory=trace.TracedConnection)
    try:
        with plain:
            plain.execute("UPDATE lock_probe SET v = 'ctx' WHERE id = 1")
        assert not plain.in_transaction
        plain.execute("UPDATE lock_probe SET v = 'implicit' WHERE id = 1")
        assert plain.in_transaction
        plain.rollback()
        assert not plain.in_transaction
    finally:
        plain.close()
    assert conn.execute("SELECT v FROM lock_probe WHERE id = 1").fetchone()["v"] == "ctx"
    assert trace._holders == {}  # pyright: ignore[reportPrivateUsage]


def test_log_rotation_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "rot" / "sqlite_lock.jsonl"
    trace.configure_for_tests(path, max_bytes=2000)
    monkeypatch.setattr(trace, "SLOW_HOLD_MS", 0.0)
    try:
        with db.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS lock_probe (id INTEGER PRIMARY KEY, v TEXT)")
        for _ in range(200):
            with db.transaction() as conn:
                conn.execute("INSERT OR REPLACE INTO lock_probe (id, v) VALUES (2, 'r')")
        assert trace.flush(10)
    finally:
        trace.configure_for_tests(None)
    files = sorted(p.name for p in path.parent.iterdir())
    assert len(files) <= trace.LOG_BACKUP_COUNT + 1
    assert all(p.stat().st_size <= 4000 for p in path.parent.iterdir())
