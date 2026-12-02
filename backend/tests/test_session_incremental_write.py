"""Isolated SQLite/Redis verification for Batch 1 incremental Session writes.

Covers:
1. Typical interleaving: durable_input.deliver (send_queue) + task_event tail splice,
   preserving order, parent_msg_id chain, original ciphertexts/created_at, receipts, and replay.
2. Nested in-place mutations on MessageList (_TrackedDict / _TrackedList / _TrackedMessage).
3. Conflict detection (concurrent task_event merge, ordinary writer, branch rewind,
   truncation race, stale deliver, delete_conversation_messages) with ZERO full load_messages
   and ZERO save_merged_conversation / _write_messages fallbacks.
4. Legacy history_rev=NULL lazy head initialization.
5. Scaling invariance: identical O(k) SQLite work on small vs large encrypted conversations.
"""
from __future__ import annotations

import json
import sqlite3
from uuid import uuid4

import pytest
import redis

from infra import redis_clients
from infra.sqlite import get_conn
from agent.conversation_system import durable_input, store
from agent.conversation_system.data import inbound, message as message_data
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.message_list import MessageList
from agent.conversation_system.task_events import (
    _drain_pending_task_events_into_messages,
    poll_task_events,
)
from agent.tools.subagent.data import record_codex_receipt
from flops_agent.seams.database import sync_session


KCONV = b"s" * 32


@pytest.fixture
def env(request, monkeypatch):
    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    db = FlopsDatabase(r)
    uid = "test-incr-owner"
    cid = "test-incr-" + uuid4().hex
    db.create_session(cid, owner_id=uid, meta={"encrypted": True})
    keys = {"k_conv": KCONV}
    db.append_messages(
        cid,
        [
            {"role": "user", "content": "q0", "metadata": {"timestamp": "2026-01-01T00:00:00Z"}},
            {"role": "assistant", "content": "a0"},
        ],
        owner_id=uid,
        keys=keys,
    )
    return r, db, uid, cid, keys


def _load_session(env) -> FlopsSession:
    _, db, uid, cid, keys = env
    msgs = db.open_session_messages(cid, owner_id=uid, keys=keys)
    assert isinstance(msgs, MessageList)
    assert msgs.base_head is not None
    return FlopsSession(cid, owner_id=uid, messages=msgs, meta={"encrypted": True})


def _enqueue_task_event(env, turn: str = "turn-1", task: str = "task-1"):
    r, _, uid, cid, _ = env
    return record_codex_receipt(
        r,
        uid,
        "test-device",
        cid,
        {
            "session_id": "test-sub-sess",
            "turn_id": turn,
            "task_id": task,
            "subagent_track": "notify",
            "execution_status": "completed",
            "turn_sequence": int(turn.rsplit("-", 1)[-1]),
            "result_text": f"done {turn}",
        },
        finished=True,
    )


def _count_writes(monkeypatch):
    written: list[str] = []
    orig = message_data.save_message

    def spy(msg, *args, **kwargs):
        written.append(str(msg.get("_msg_id") or ""))
        return orig(msg, *args, **kwargs)

    monkeypatch.setattr(message_data, "save_message", spy)
    return written


def _forbid_full_paths(monkeypatch, db: FlopsDatabase):
    def boom_save(*args, **kwargs):
        raise AssertionError("save_merged_conversation fallback must not be invoked")

    def boom_write(*args, **kwargs):
        raise AssertionError("_write_messages full rewrite must not be invoked")

    def boom_load(*args, **kwargs):
        raise AssertionError("full load_messages must not be invoked during sync")

    monkeypatch.setattr(store, "save_merged_conversation", boom_save)
    monkeypatch.setattr(store, "_write_messages", boom_write)
    monkeypatch.setattr(db, "load_messages", boom_load)


def test_send_queue_deliver_plus_task_event_tail_splice_is_incremental(env, monkeypatch):
    """Exact flops_runner.py:1139-1175 sequence: deliver -> append+sync(no-op) -> task_event splice -> sync(2 rows)."""
    r, db, uid, cid, keys = env
    # Seed 20 historical messages so prefix != 2.
    db.append_messages(
        cid,
        [{"role": "user" if i % 2 == 0 else "assistant", "content": f"hist-{i}"} for i in range(20)],
        owner_id=uid,
        keys=keys,
    )
    session = _load_session(env)
    prefix_before = message_data.list_conv_messages(cid, page_size=100)
    prefix_ciphers = {m["_msg_id"]: m["content_ciphertext"] for m in prefix_before}
    prev_leaf_id = prefix_before[-1]["_msg_id"]
    assert len(session.messages) == 22

    # 1. Queue a durable user input and deliver it transactionally.
    durable_input.receive(
        uid,
        cid,
        "client-sq-1",
        {"role": "user", "content": "queued prompt", "metadata": {"timestamp": "2099-01-01T12:00:00Z"}},
        KCONV,
    )
    item = inbound.next_input(uid, cid)
    assert item is not None

    _forbid_full_paths(monkeypatch, db)
    writes_deliver = _count_writes(monkeypatch)
    delivered = durable_input.deliver(item, session=session, key=KCONV, redis=r, arrival="trigger")
    assert len(delivered) == 1
    assert len(writes_deliver) == 1
    sq_id = delivered[0]["_msg_id"]
    sq_stored_before = message_data.get_message(cid, sq_id)
    assert sq_stored_before is not None
    sq_orig_cipher = sq_stored_before["content_ciphertext"]
    sq_orig_created = sq_stored_before["created_at"]

    # 2. flops_runner appends delivered msg to session and calls sync -> O(1) no-op (0 SQLite writes!).
    writes_after_append = _count_writes(monkeypatch)
    session.append(delivered[0])
    assert sync_session(db, session, keys=keys) == 0
    assert writes_after_append == []

    # 3. A background task_event (earlier observed_at) drains right before _sq!
    _enqueue_task_event(env, "turn-1", "task-1")
    drained = _drain_pending_task_events_into_messages(uid, cid, session.messages, arrival="injection")
    assert len(drained) == 1
    assert session.messages[-2]["kind"] == "task_event"
    assert session.messages[-1]["_msg_id"] == sq_id
    te_id = session.messages[-2]["_msg_id"]

    # 4. sync_session splices ONLY [task_event, _sq] (2 SQLite writes, 0 prefix writes!).
    writes_splice = _count_writes(monkeypatch)
    delta_count = sync_session(db, session, keys=keys)
    assert delta_count == 1
    assert writes_splice == [te_id, sq_id]

    # Verify exact DB state: order, parent chain, preserved ciphertexts & created_at, receipt cleared.
    after_rows = message_data.list_conv_messages(cid, page_size=100)
    assert len(after_rows) == 24
    assert after_rows[-2]["_msg_id"] == te_id
    assert after_rows[-2]["_parent_msg_id"] == prev_leaf_id
    assert after_rows[-1]["_msg_id"] == sq_id
    assert after_rows[-1]["_parent_msg_id"] == te_id
    assert after_rows[-1]["content_ciphertext"] == sq_orig_cipher
    assert after_rows[-1]["created_at"] == sq_orig_created
    # Untouched prefix ciphertexts 100% preserved.
    for row in after_rows[:-2]:
        assert row["content_ciphertext"] == prefix_ciphers[row["_msg_id"]]
    # Redis message_order matches SQLite canonical IDs.
    order_ids = [x.decode() for x in r.lrange(store.message_order_key(uid, cid), 0, -1)]
    assert order_ids == [row["_msg_id"] for row in after_rows]
    # Receipt acknowledged.
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0
    # Replay of same sync is a pure 0-write no-op.
    writes_replay = _count_writes(monkeypatch)
    assert sync_session(db, session, keys=keys) == 0
    assert writes_replay == []


def test_nested_in_place_mutations_persist_single_slot(env, monkeypatch):
    """Direct and nested dict/list mutations trigger single-slot replace without touching prefix."""
    _, db, uid, cid, keys = env
    db.append_messages(
        cid,
        [
            {
                "role": "assistant",
                "content": "calling tool",
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                    {"id": "tc2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
                ],
                "metadata": {"nested": {"k": 1}},
            }
        ],
        owner_id=uid,
        keys=keys,
    )
    session = _load_session(env)
    _forbid_full_paths(monkeypatch, db)

    # 1. Nested metadata dict mutation (non-model-visible -> keeps same _msg_id).
    orig_id = session.messages[-1]["_msg_id"]
    session.messages[-1]["metadata"]["nested"]["k"] = 2
    session.messages[-1].setdefault("metadata", {})["extra"] = "yes"
    writes1 = _count_writes(monkeypatch)
    assert sync_session(db, session, keys=keys) == 0
    assert writes1 == [orig_id]
    stored = message_data.get_message(cid, orig_id)
    assert stored is not None
    assert stored["metadata"]["nested"]["k"] == 2
    assert stored["metadata"]["extra"] == "yes"

    # 2. Nested tool_calls list mutation + ciphertext pop (model-visible -> reissues id cleanly!).
    session.messages[-1]["tool_calls"].pop()
    session.messages[-1].pop("tool_calls_ciphertext", None)
    writes2 = _count_writes(monkeypatch)
    assert sync_session(db, session, keys=keys) == 0
    assert len(writes2) == 1
    new_id = session.messages[-1]["_msg_id"]
    assert new_id != orig_id
    assert message_data.current_successor(cid, orig_id, owner_id=uid) == new_id

    # Verify reload sees truncated tool_calls cleanly.
    reloaded = FlopsDatabase(env[0]).load_messages(cid, owner_id=uid, keys=keys)
    assert len(reloaded[-1]["tool_calls"]) == 1
    assert reloaded[-1]["tool_calls"][0]["id"] == "tc1"


def test_conflicts_and_merges_never_fallback_to_full_read_or_rewrite(env, monkeypatch):
    """Concurrent task_event merge, ordinary writer, branch rewind, and truncation race all stay O(k)."""
    r, db, uid, cid, keys = env

    # Case 1: concurrent task_event publish merges cleanly with 0 full load_messages and 0 full rewrite.
    stale1 = _load_session(env)
    _enqueue_task_event(env, "turn-1", "task-1")
    db.append_messages(cid, poll_task_events(uid, cid, arrival="trigger"), owner_id=uid, keys=keys)
    stale1.append({"role": "assistant", "content": "merged answer"})
    _forbid_full_paths(monkeypatch, db)
    writes = _count_writes(monkeypatch)
    assert sync_session(db, stale1, keys=keys) == 1
    assert len(writes) == 1
    assert [m["role"] for m in stale1.messages] == ["user", "assistant", "user", "assistant"]
    assert stale1.messages[2]["kind"] == "task_event"
    assert r.llen(store.pending_task_events_key(uid, cid)) == 0

    # Case 2: concurrent ordinary writer -> raises ValueError without writing.
    monkeypatch.undo()
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    stale2 = _load_session(env)
    db.append_messages(cid, [{"role": "user", "content": "competing user"}], owner_id=uid, keys=keys)
    stale2.append({"role": "assistant", "content": "stale reply"})
    _forbid_full_paths(monkeypatch, db)
    writes2 = _count_writes(monkeypatch)
    with pytest.raises(ValueError, match="concurrent history writer"):
        sync_session(db, stale2, keys=keys)
    assert writes2 == []

    # Case 3: competing branch rewind -> raises ValueError("session branch changed") without writing.
    monkeypatch.undo()
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    stale3 = _load_session(env)
    db.truncate_messages(cid, keep=1, owner_id=uid)
    stale3.append({"role": "assistant", "content": "resurrect attempt"})
    _forbid_full_paths(monkeypatch, db)
    writes3 = _count_writes(monkeypatch)
    with pytest.raises(ValueError, match="session branch changed"):
        sync_session(db, stale3, keys=keys)
    assert writes3 == []

    # Case 4: history changed during truncation -> raises ValueError without writing.
    monkeypatch.undo()
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    db.append_messages(cid, [{"role": "assistant", "content": "a1"}], owner_id=uid, keys=keys)
    stale4 = _load_session(env)
    _enqueue_task_event(env, "turn-2", "task-2")
    db.append_messages(cid, poll_task_events(uid, cid, arrival="trigger"), owner_id=uid, keys=keys)
    del stale4.messages[1:]
    _forbid_full_paths(monkeypatch, db)
    writes4 = _count_writes(monkeypatch)
    with pytest.raises(ValueError, match="history changed during truncation"):
        sync_session(db, stale4, keys=keys)
    assert writes4 == []


def test_stale_bound_session_deliver_and_delete_conversation_messages_bump_head(env):
    """durable_input.deliver rejects stale bound MessageList in O(1); delete_conversation_messages bumps rev."""
    r, db, uid, cid, keys = env
    session = _load_session(env)
    # Pending local append on session must reject deliver.
    session.append({"role": "assistant", "content": "unpersisted"})
    durable_input.receive(uid, cid, "sq-conflict", {"role": "user", "content": "hi"}, KCONV)
    item = inbound.next_input(uid, cid)
    assert item is not None
    with pytest.raises(inbound.Conflict, match="history changed"):
        durable_input.deliver(item, session=session, key=KCONV, redis=r)

    # delete_conversation_messages advances history_rev & prefix_epoch atomically.
    fresh = _load_session(env)
    head_before = message_data.load_head_state(cid, owner_id=uid)
    assert head_before is not None
    deleted = message_data.delete_conversation_messages(cid)
    assert deleted == 2
    head_after = message_data.load_head_state(cid, owner_id=uid)
    assert head_after is not None
    assert head_after.history_rev == head_before.history_rev + 1
    assert head_after.prefix_epoch == head_before.prefix_epoch + 1
    assert head_after.canonical_count == 0
    assert head_after.leaf_msg_id is None
    fresh.append({"role": "assistant", "content": "after wipe"})
    with pytest.raises(ValueError, match="session branch changed"):
        sync_session(db, fresh, keys=keys)


def test_legacy_null_history_rev_initializes_lazily_and_contains_message_o1(env):
    """Pre-upgrade conversations with history_rev=NULL initialize head lazily and work incrementally."""
    _, db, uid, cid, keys = env
    get_conn().execute("UPDATE conversations SET history_rev=NULL WHERE id=?", (cid,))
    head = message_data.load_head_state(cid, owner_id=uid)
    assert head is not None
    assert head.history_rev == 0
    assert head.canonical_count == 2
    session = _load_session(env)
    first_id = session.messages[0]["_msg_id"]
    second_id = session.messages[1]["_msg_id"]
    assert session.contains_message(first_id) is True
    assert session.contains_message(second_id) is True
    assert session.contains_message("nonexistent") is False

    # Staged append is visible in contains_message before commit.
    session.append({"role": "user", "content": "staged", "_msg_id": "m_staged_1"})
    assert session.contains_message("m_staged_1") is True
    sync_session(db, session, keys=keys)
    new_head = message_data.load_head_state(cid, owner_id=uid)
    assert new_head is not None and new_head.history_rev == 1 and new_head.canonical_count == 3

    # Truncated message is immediately invisible in contains_message before commit.
    del session.messages[1:]
    assert session.contains_message(first_id) is True
    assert session.contains_message(second_id) is False
    assert session.contains_message("m_staged_1") is False


def test_sqlite_work_is_constant_between_small_and_large_history(env, monkeypatch):
    """Identical tail append / edit / splice perform the exact same O(k) SQLite work at N=20 and N=1000."""
    r, db, uid, _, keys = env

    def measure(n_seed: int) -> dict[str, int]:
        cid = f"test-scale-{n_seed}-" + uuid4().hex
        db.create_session(cid, owner_id=uid, meta={"encrypted": True})
        # Bulk seed directly to keep unit test fast.
        seed_msgs = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i}"}
            for i in range(n_seed)
        ]
        db.append_messages(cid, seed_msgs, owner_id=uid, keys=keys)
        session = FlopsSession(
            cid, owner_id=uid, messages=db.load_messages(cid, owner_id=uid, keys=keys), meta={"encrypted": True}
        )

        # Trace SQLite statements touching messages table during tail operations.
        sql_counts: dict[str, int] = {"append_writes": 0, "edit_writes": 0, "splice_writes": 0, "full_scans": 0}
        orig_save = message_data.save_message
        orig_ids = message_data.canonical_message_ids
        orig_pos = message_data.canonical_message_positions
        current_op = [""]

        def spy_save(msg, *args, **kwargs):
            sql_counts[current_op[0]] += 1
            return orig_save(msg, *args, **kwargs)

        def spy_scan(*args, **kwargs):
            sql_counts["full_scans"] += 1
            return orig_ids(*args, **kwargs)

        def spy_pos(*args, **kwargs):
            sql_counts["full_scans"] += 1
            return orig_pos(*args, **kwargs)

        monkeypatch.setattr(message_data, "save_message", spy_save)
        monkeypatch.setattr(message_data, "canonical_message_ids", spy_scan)
        monkeypatch.setattr(message_data, "canonical_message_positions", spy_pos)
        try:
            # 1. Pure append
            current_op[0] = "append_writes"
            session.append({"role": "user", "content": "tail user", "metadata": {"timestamp": "2026-06-01T12:00:00Z"}})
            sync_session(db, session, keys=keys)

            # 2. Nested metadata edit on tail
            current_op[0] = "edit_writes"
            session.messages[-1]["metadata"]["edited"] = True
            sync_session(db, session, keys=keys)

            # 3. Tail splice (task_event inserted before tail user message)
            current_op[0] = "splice_writes"
            te = {
                "role": "user",
                "isMeta": True,
                "kind": "task_event",
                "content": "bg done",
                "task_event": {"task_id": "t1"},
                "_msg_id": f"task-event-{uuid4().hex}",
            }
            session.messages[-1:-1] = [te]
            sync_session(db, session, keys=keys)
        finally:
            monkeypatch.undo()
            monkeypatch.setattr(redis_clients, "redis_client_user", r)
        return sql_counts

    small = measure(20)
    large = measure(1000)
    assert small == {"append_writes": 1, "edit_writes": 1, "splice_writes": 2, "full_scans": 0}
    assert large == small
