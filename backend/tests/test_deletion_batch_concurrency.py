"""Force a competing WAL write between deletion preflight and the first INSERT."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from threading import Event
from uuid import uuid4

import pytest


@pytest.mark.parametrize("stage", ["begin", "lease"])
def test_deletion_batch_and_competing_writer_both_commit(monkeypatch, stage):
    from agent.conversation_system.data import deletions
    from infra.sqlite import get_conn

    uid = f"batch-test-{uuid4().hex}"
    primary, child = uuid4().hex, uuid4().hex
    conn = get_conn()
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.execute("CREATE TABLE IF NOT EXISTS batch_writer_test (marker TEXT PRIMARY KEY)")
    attempted = Event()
    original = deletions.transaction

    def other_writer():
        with closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as other:
            sql = "INSERT INTO batch_writer_test VALUES (?)"
            try:
                other.execute(sql, (uid,))  # Deferred transaction: invalidate its read snapshot.
            except sqlite3.OperationalError as exc:
                if str(exc) != "database is locked":
                    raise
                # Reservation is not success. Resume the main writer, then really commit.
                attempted.set()
                other.execute("PRAGMA busy_timeout = 5000")
                other.execute(sql, (uid,))
            else:
                attempted.set()

    verb = "INSERT INTO" if stage == "begin" else "UPDATE"

    class Interleave:
        def execute(self, sql, *args):
            if not writes and f"{verb} pending_conversation_deletions" in sql:
                writes.append(pool.submit(other_writer))
                assert attempted.wait(5), "competing write never attempted"
            return conn.execute(sql, *args)

    @contextmanager
    def transaction(**kwargs):
        with original(**kwargs) as active:
            assert active is conn
            yield Interleave()

    writes = []
    try:
        if stage == "lease":
            batch = deletions.begin_deletion_batch(uid, primary, [child])
        with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
            patch.setattr(deletions, "transaction", transaction)
            if stage == "begin":
                batch = deletions.begin_deletion_batch(uid, primary, [child])
            else:
                assert deletions.try_acquire_batch_lease(uid, batch["batch_id"], "worker-a")
            assert len(writes) == 1
            writes[0].result(timeout=10)
        assert conn.execute("SELECT COUNT(*) FROM batch_writer_test WHERE marker=?", (uid,)).fetchone()[0] == 1
        if stage == "lease":
            assert not deletions.try_acquire_batch_lease(uid, batch["batch_id"], "worker-b")
        assert [item["conversation_id"] for item in batch["items"]] == [child, primary]
        assert deletions.begin_deletion_batch(uid, primary, [child]) == batch
        assert deletions.get_pending_batch_for_conversation(uid, child) == batch
    finally:
        for cid in (child, primary):
            deletions.complete_deletion_item(uid, cid)
        conn.execute("DELETE FROM batch_writer_test WHERE marker=?", (uid,))
