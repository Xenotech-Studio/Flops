"""Minimal hotfix regression tests for FlopsRunner._drain_task_events_at_turn_end
cold-prefix ID lookup (real isolated SQLite + isolated Redis).

Covers:
1. Production error elimination on windowed encrypted sessions (window_start > 0):
   - brand-new task events with wake=True (keep_going) and wake=False (auto),
   - cold-prefix duplicate dedup with zero prefix materialization and zero body decryption.
2. No-prefix short-circuit (window_start == 0) + active event-loop guardrail preserved (window_start > 0).
3. Cancellation during off-loop read-only ID lookup causes zero side effects (Session, SQLite, Redis untouched).
4. Cross-await ID re-verification catches:
   - in-place dict _msg_id addition (without any structural list mutation),
   - in-place dict _msg_id removal of a previously-loaded ID,
   - cold-prefix truncation and in-place truncation anchor _msg_id mutation.
5. Truncated prefix lookup uses a single SQLite read transaction snapshot.
6. Transient persistence failure followed by retry persists exactly once with baseline write semantics.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from typing import Any, Dict, List

import pytest
import redis

from flops_agent import TurnDecision
from flops_agent.engine import compaction, stable_compaction as stable
from flops_agent.engine.runtime import Runtime
from flops_agent.seams.compaction_store import CompactionRecord

from agent.conversation_system import message_crypto, message_list as ml_mod
from agent.conversation_system.data import (
    context_policy as cp_data,
    hybrid_store,
    message as message_data,
)
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_runner import FlopsRunner
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.inbox import FlopsInbox
from agent.conversation_system.message_list import MessageList
from agent.conversation_system.message_metadata import format_message_metadata
from agent.conversation_system.store import (
    conversation_meta_key,
    pending_task_events_key,
    save_merged_conversation,
)
from agent.crypto_system import crypto_context
from infra import redis_clients, sqlite as sqlite_mod


@pytest.fixture
def isolated_redis(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> redis.Redis:
    sock = getattr(request.config, "_flops_test_redis_socket")
    r = redis.Redis(unix_socket_path=sock)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    return r


def _seed_windowed_encrypted_conv(
    r: redis.Redis,
    *,
    n_turns: int = 30,
    tail_turns: int = 3,
    cold_task_event_notif_id: str | None = None,
) -> Dict[str, Any]:
    uid = f"u_min_{uuid.uuid4().hex[:8]}"
    cid = f"c_min_{uuid.uuid4().hex[:8]}"
    conv_key = conversation_meta_key(uid, cid)
    kconv = os.urandom(32)
    keys = {"k_conv": kconv}

    history: List[Dict[str, Any]] = []
    for t in range(n_turns):
        history.append({"role": "user", "content": f"user turn {t}", "arrival": "trigger"})
        if cold_task_event_notif_id and t == 2:
            history.append({
                "_msg_id": f"task-event-{cold_task_event_notif_id}",
                "role": "user",
                "isMeta": True,
                "kind": "task_event",
                "arrival": "injection",
                "content": f"[background task {cold_task_event_notif_id} done]",
                "task_event": {
                    "kind": "subagent",
                    "notification_id": cold_task_event_notif_id,
                    "task_id": "sub-cold-1",
                    "status": "completed",
                    "summary": "cold prefix event",
                },
            })
        history.append({"role": "assistant", "content": f"assistant reply {t}"})

    tok = crypto_context.set_active_kconv(kconv)
    try:
        save_merged_conversation(
            r,
            conv_key,
            {
                "id": cid,
                "user_id": uid,
                "title": "minimal-drain-test",
                "encrypted": True,
                "messages": history,
                "context_summaries": [],
            },
        )
        full = hybrid_store.load_merged_conversation(r, uid, cid)
        assert full is not None
        msgs = full["messages"]
        cov_end = len(msgs) - (2 * tail_turns)
        assert cov_end > 10

        cfg = compaction.ProjectionConfig()
        policy = compaction.CompactionPolicy(enabled=True, reserved_tail_messages=4)
        state = stable.initial_state(
            cfg,
            policy,
            msgs[:cov_end],
            None,
            format_metadata=format_message_metadata,
            identity_field="_msg_id",
        )
        rec = CompactionRecord(
            id=f"cmp-{uuid.uuid4().hex[:8]}",
            summary_text="Synthetic summary covering cold prefix.",
            covers_exclusive_end=cov_end,
            supersedes=None,
            created_at=time.time(),
        )
        next_state = stable.next_generation(
            cfg,
            policy,
            msgs,
            state,
            rec,
            format_metadata=format_message_metadata,
            target_tokens=80_000,
            fixed_overhead_tokens=100,
        )
        head = message_data.load_head_state(cid, owner_id=uid)
        assert head is not None
        slot = message_data.canonical_slot_at_logical_index(cid, cov_end - 1, owner_id=uid)
        assert slot is not None
        ok = cp_data.compare_and_swap(
            uid,
            cid,
            None,
            next_state,
            record=rec,
            expected_prefix_guard=(head.prefix_epoch, cov_end, slot[0], slot[1]),
        )
        assert ok is True
        return {
            "uid": uid,
            "cid": cid,
            "conv_key": conv_key,
            "kconv": kconv,
            "keys": keys,
            "total": len(msgs),
            "cov_end": cov_end,
        }
    finally:
        crypto_context.clear_active_kconv(tok)


def _enqueue_task_event(
    r: redis.Redis,
    uid: str,
    cid: str,
    notification_id: str,
    *,
    wake: bool = True,
    observed_at: str = "2026-12-02T21:18:50+00:00",
) -> str:
    ev = {
        "kind": "subagent",
        "notification_id": notification_id,
        "task_id": f"task-{notification_id}",
        "status": "completed",
        "summary": f"done {notification_id}",
        "wake": wake,
        "observed_at": observed_at,
    }
    raw = json.dumps(ev, ensure_ascii=False)
    r.rpush(pending_task_events_key(uid, cid), raw)
    return raw


def _make_runner(
    r: redis.Redis,
    seeded: Dict[str, Any],
) -> tuple[FlopsRunner, List[Any], List[int]]:
    uid, cid, keys = seeded["uid"], seeded["cid"], seeded["keys"]
    db = FlopsDatabase(r)
    rt = Runtime(database=db, inbox=FlopsInbox(), session_class=FlopsSession)
    session = asyncio.run(rt.load_session(cid, owner_id=uid, keys=keys))
    assert isinstance(session, FlopsSession)
    assert isinstance(session.messages, MessageList)
    assert session.messages.is_windowed
    assert session.messages.window_start > 0

    prefix_loads: List[int] = []
    orig_loader = session.messages._slot_loader  # pyright: ignore[reportPrivateUsage]

    def _spy_loader(idx: int) -> Dict[str, Any]:
        prefix_loads.append(idx)
        assert orig_loader is not None
        return orig_loader(idx)

    session.messages._slot_loader = _spy_loader  # pyright: ignore[reportPrivateUsage]

    runner = FlopsRunner.__new__(FlopsRunner)
    runner.runtime = rt
    runner.session = session
    runner.keys = keys
    runner.user_id = uid
    runner.conversation_id = cid
    runner.conv_key = seeded["conv_key"]
    runner.request_id = "req-min"
    runner.request_start_time = time.time()
    runner.chat_run_id = f"run-{uuid.uuid4().hex[:8]}"
    runner.chat_messages = session.messages
    runner.had_tools = False
    runner.model_for_user = "test-model"
    runner.stream_initial_title = None
    runner._step_arrivals = []
    runner._thinking_selection = None
    runner._pending_history_revision = None
    runner._context_usage_persisted_sig = None

    emitted: List[Any] = []

    async def _capture_emit(ev: Any) -> None:
        emitted.append(ev)

    runner.emit = _capture_emit  # type: ignore[method-assign]
    return runner, emitted, prefix_loads


def test_turn_end_drain_cold_prefix_dedup_wake_states_and_zero_materialization(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    cold_notif = "cold-old-1"
    seeded = _seed_windowed_encrypted_conv(
        isolated_redis, n_turns=30, tail_turns=3, cold_task_event_notif_id=cold_notif,
    )
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    decrypt_calls: List[str] = []
    orig_dec = message_crypto.decrypt_message_for_use

    def _spy_dec(msg: Dict[str, Any], key: bytes) -> Dict[str, Any]:
        decrypt_calls.append(str(msg.get("_msg_id") or ""))
        return orig_dec(msg, key)

    monkeypatch.setattr(message_crypto, "decrypt_message_for_use", _spy_dec)

    tok = crypto_context.set_active_kconv(kconv)
    try:
        runner, emitted, prefix_loads = _make_runner(isolated_redis, seeded)
        decrypt_calls.clear()
        initial_len = len(runner.chat_messages)

        async def _verify() -> None:
            # 1. Brand-new wake=True event -> keep_going, persisted, Redis acked, 0 cold loads.
            _enqueue_task_event(isolated_redis, uid, cid, "new-wake-1", wake=True)
            assert await runner._turn_end() == TurnDecision.keep_going()  # pyright: ignore[reportPrivateUsage]
            assert len(runner.chat_messages) == initial_len + 1
            assert runner.chat_messages[-1]["_msg_id"] == "task-event-new-wake-1"
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0

            # 2. Brand-new wake=False event -> auto, persisted, Redis acked.
            _enqueue_task_event(isolated_redis, uid, cid, "new-quiet-2", wake=False)
            assert await runner._turn_end() == TurnDecision.auto()  # pyright: ignore[reportPrivateUsage]
            assert len(runner.chat_messages) == initial_len + 2
            assert runner.chat_messages[-1]["_msg_id"] == "task-event-new-quiet-2"
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0

            # 3. Duplicate cold-prefix event -> zero duplicate inserted, stale Redis receipt acked.
            _enqueue_task_event(isolated_redis, uid, cid, cold_notif, wake=True)
            assert await runner._turn_end() == TurnDecision.keep_going()  # pyright: ignore[reportPrivateUsage]
            assert len(runner.chat_messages) == initial_len + 2
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0

        asyncio.run(_verify())
        assert prefix_loads == []
        assert decrypt_calls == []
        assert len(emitted) == 3
    finally:
        crypto_context.clear_active_kconv(tok)


def test_contains_id_short_circuits_without_prefix_and_preserves_event_loop_guardrail(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    seeded = _seed_windowed_encrypted_conv(isolated_redis, n_turns=25, tail_turns=3)
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    tok = crypto_context.set_active_kconv(kconv)
    try:
        db = FlopsDatabase(isolated_redis)
        rt = Runtime(database=db, session_class=FlopsSession)
        windowed_session = asyncio.run(rt.load_session(cid, owner_id=uid, keys=seeded["keys"]))
        assert isinstance(windowed_session, FlopsSession)
        assert isinstance(windowed_session.messages, MessageList)
        assert windowed_session.messages.window_start > 0

        full_msgs = hybrid_store.get_conv_messages(cid)
        head = message_data.load_head_state(cid, owner_id=uid)
        assert head is not None
        full_ml = MessageList(full_msgs, head=head, window_start=0, conversation_id=cid, owner_id=uid)
        full_session = FlopsSession(cid, owner_id=uid, messages=full_ml, meta={"encrypted": True})

        async def _verify() -> None:
            conn = sqlite_mod.get_conn()
            traced: List[str] = []
            conn.set_trace_callback(traced.append)
            try:
                assert full_ml.contains_id("nonexistent-id") is False
                assert await full_session.existing_message_ids_async(["nonexistent-id"]) == set()
                assert traced == []
            finally:
                conn.set_trace_callback(None)

            # Active guardrail MUST still reject sync contains_id when window_start > 0!
            with pytest.raises(RuntimeError, match="Synchronous cache-miss I/O on asyncio event loop is forbidden"):
                windowed_session.messages.contains_id("nonexistent-id")

            cold_id = str(full_msgs[0]["_msg_id"])
            tail_id = str(full_msgs[-1]["_msg_id"])
            assert await windowed_session.existing_message_ids_async([cold_id, tail_id, "nonexistent-id"]) == {
                cold_id, tail_id,
            }

        asyncio.run(_verify())
    finally:
        crypto_context.clear_active_kconv(tok)


def test_cancel_during_offloop_prefix_lookup_has_zero_side_effects(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    seeded = _seed_windowed_encrypted_conv(isolated_redis, n_turns=25, tail_turns=3)
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    tok = crypto_context.set_active_kconv(kconv)
    try:
        runner, _emitted, prefix_loads = _make_runner(isolated_redis, seeded)
        assert isinstance(runner.chat_messages, MessageList)
        orig_len = len(runner.chat_messages)
        orig_head = runner.chat_messages.base_head
        assert orig_head is not None

        _enqueue_task_event(isolated_redis, uid, cid, "cancel-read-1", wake=True)

        entered = threading.Event()
        release = threading.Event()
        orig_cpm = message_data.canonical_prefix_membership
        block_once = {"flag": True}

        def _blocked_cpm(*args: Any, **kwargs: Any) -> Any:
            if block_once["flag"]:
                block_once["flag"] = False
                entered.set()
                assert release.wait(timeout=5.0)
            return orig_cpm(*args, **kwargs)

        monkeypatch.setattr(ml_mod, "canonical_prefix_membership", _blocked_cpm)

        async def _verify() -> None:
            task = asyncio.create_task(runner._drain_task_events_at_turn_end())  # pyright: ignore[reportPrivateUsage]
            while not entered.is_set():
                await asyncio.sleep(0.005)
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

            # Zero side effects across Session, SQLite, and Redis!
            assert len(runner.chat_messages) == orig_len
            assert isinstance(runner.chat_messages, MessageList)
            assert runner.chat_messages.base_head == orig_head
            assert not runner.chat_messages.has_pending_changes
            assert message_data.load_head_state(cid, owner_id=uid) == orig_head
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 1

            # Subsequent call drains and persists cleanly.
            drained = await runner._drain_task_events_at_turn_end()  # pyright: ignore[reportPrivateUsage]
            assert drained is not None and len(drained) == 1
            assert len(runner.chat_messages) == orig_len + 1
            assert runner.chat_messages[-1]["_msg_id"] == "task-event-cancel-read-1"
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0

        asyncio.run(_verify())
        assert prefix_loads == []
    finally:
        crypto_context.clear_active_kconv(tok)


def test_cross_await_in_place_dict_id_mutations_and_truncation_reverified(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    cold_notif = "cold-trunc-1"
    seeded = _seed_windowed_encrypted_conv(
        isolated_redis, n_turns=25, tail_turns=3, cold_task_event_notif_id=cold_notif,
    )
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    tok = crypto_context.set_active_kconv(kconv)
    try:
        runner, _emitted, prefix_loads = _make_runner(isolated_redis, seeded)
        assert isinstance(runner.session, FlopsSession)
        assert isinstance(runner.chat_messages, MessageList)
        orig_cpm = message_data.canonical_prefix_membership

        async def _verify() -> None:
            # Subcase A: in-place dict _msg_id mutation ADDS candidate ID while off-loop lookup is running
            # (zero structural list mutation!). Verified end-to-end through _drain_task_events_at_turn_end!
            _enqueue_task_event(isolated_redis, uid, cid, "inplace-add-1", wake=True)
            uncommitted_tail = {
                "_msg_id": "placeholder-id",
                "role": "user",
                "isMeta": True,
                "kind": "task_event",
                "content": "uncommitted tail dict",
                "task_event": {"notification_id": "inplace-add-1"},
            }
            runner.chat_messages.append(uncommitted_tail)
            orig_len = len(runner.chat_messages)

            entered_a = threading.Event()
            release_a = threading.Event()
            once_a = {"flag": True}

            def _blocked_a(*args: Any, **kwargs: Any) -> Any:
                if once_a["flag"]:
                    once_a["flag"] = False
                    entered_a.set()
                    assert release_a.wait(timeout=5.0)
                return orig_cpm(*args, **kwargs)

            monkeypatch.setattr(ml_mod, "canonical_prefix_membership", _blocked_a)
            task_a = asyncio.create_task(runner._drain_task_events_at_turn_end())  # pyright: ignore[reportPrivateUsage]
            while not entered_a.is_set():
                await asyncio.sleep(0.005)
            # Pure in-place dict mutation (no append/pop/setitem on MessageList!).
            uncommitted_tail["_msg_id"] = "task-event-inplace-add-1"
            release_a.set()
            drained_a = await task_a
            assert drained_a is not None and len(drained_a) == 1
            # Drain detected in-place dict mutation and did NOT splice a duplicate!
            assert len(runner.chat_messages) == orig_len
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0

            tail_dict = runner.chat_messages.raw_at(-1)
            orig_tail_id = tail_dict["_msg_id"]

            # Subcase B: in-place dict _msg_id mutation REMOVES a previously-loaded ID across await.
            # existing_message_ids_async must detect loaded_now no longer covers found, retry, and omit it!
            tail_dict["_msg_id"] = "task-event-inplace-removed"
            entered_b = threading.Event()
            release_b = threading.Event()
            calls_b = {"n": 0}

            def _blocked_b(*args: Any, **kwargs: Any) -> Any:
                calls_b["n"] += 1
                if calls_b["n"] == 1:
                    entered_b.set()
                    assert release_b.wait(timeout=5.0)
                return orig_cpm(*args, **kwargs)

            monkeypatch.setattr(ml_mod, "canonical_prefix_membership", _blocked_b)
            task_b = asyncio.create_task(
                runner.session.existing_message_ids_async(
                    ["task-event-inplace-removed", "task-event-still-missing"]
                )
            )
            while not entered_b.is_set():
                await asyncio.sleep(0.005)
            # Mutate the loaded dict's _msg_id away in-place while lookup is in flight!
            tail_dict["_msg_id"] = orig_tail_id
            release_b.set()
            hits_b = await task_b
            assert hits_b == set()
            assert calls_b["n"] == 2

            # Subcase C: cold-prefix truncation across await must re-verify prefix_boundary_snapshot()
            # and MUST NOT return the truncated cold-prefix ID.
            entered_c = threading.Event()
            release_c = threading.Event()
            calls_c = {"n": 0}

            def _blocked_c(*args: Any, **kwargs: Any) -> Any:
                calls_c["n"] += 1
                res = orig_cpm(*args, **kwargs)
                if calls_c["n"] == 1:
                    entered_c.set()
                    assert release_c.wait(timeout=5.0)
                return res

            monkeypatch.setattr(ml_mod, "canonical_prefix_membership", _blocked_c)
            task_c = asyncio.create_task(
                runner.session.existing_message_ids_async([f"task-event-{cold_notif}"])
            )
            while not entered_c.is_set():
                await asyncio.sleep(0.005)
            del runner.chat_messages[2:]
            release_c.set()
            hits_c = await task_c
            assert hits_c == set()
            assert calls_c["n"] == 2

        asyncio.run(_verify())
        assert prefix_loads == []
    finally:
        crypto_context.clear_active_kconv(tok)


def test_prefix_lookup_snapshot_single_read_transaction(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    cold_notif = "snap-cold-1"
    seeded = _seed_windowed_encrypted_conv(
        isolated_redis, n_turns=25, tail_turns=3, cold_task_event_notif_id=cold_notif,
    )
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    tok = crypto_context.set_active_kconv(kconv)
    try:
        db = FlopsDatabase(isolated_redis)
        rt = Runtime(database=db, session_class=FlopsSession)
        session = asyncio.run(rt.load_session(cid, owner_id=uid, keys=seeded["keys"]))
        assert isinstance(session, FlopsSession)
        assert isinstance(session.messages, MessageList)
        del session.messages[10:]
        lookup = session.messages.prefix_lookup_snapshot([f"task-event-{cold_notif}"])
        assert lookup is not None

        seen_conns: List[tuple[int, bool]] = []
        entered_slots = threading.Event()
        writer_committed = threading.Event()
        orig_slots = message_data.canonical_message_slots
        orig_at_idx = message_data.canonical_slot_at_logical_index

        def _spy_slots(*args: Any, **kwargs: Any) -> Any:
            conn = kwargs.get("connection")
            assert conn is not None
            seen_conns.append((id(conn), bool(conn.in_transaction)))
            res = orig_slots(*args, **kwargs)
            entered_slots.set()
            assert writer_committed.wait(timeout=5.0)
            return res

        def _spy_at_idx(*args: Any, **kwargs: Any) -> Any:
            conn = kwargs.get("connection")
            assert conn is not None
            seen_conns.append((id(conn), bool(conn.in_transaction)))
            return orig_at_idx(*args, **kwargs)

        monkeypatch.setattr(message_data, "canonical_message_slots", _spy_slots)
        monkeypatch.setattr(message_data, "canonical_slot_at_logical_index", _spy_at_idx)

        def _concurrent_writer() -> None:
            assert entered_slots.wait(timeout=5.0)
            db.truncate_messages(cid, keep=0, owner_id=uid)
            writer_committed.set()

        writer = threading.Thread(target=_concurrent_writer)
        writer.start()
        try:
            hits = lookup()
        finally:
            writer.join(timeout=5.0)

        assert len(seen_conns) == 2
        assert seen_conns[0][0] == seen_conns[1][0]
        assert seen_conns[0][1] is True and seen_conns[1][1] is True
        assert hits == {f"task-event-{cold_notif}"}
    finally:
        crypto_context.clear_active_kconv(tok)


def test_turn_end_drain_sync_failure_retry_is_idempotent_with_baseline_write_semantics(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    seeded = _seed_windowed_encrypted_conv(isolated_redis, n_turns=25, tail_turns=3)
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    tok = crypto_context.set_active_kconv(kconv)
    try:
        runner, _emitted, prefix_loads = _make_runner(isolated_redis, seeded)
        orig_len = len(runner.chat_messages)
        orig_sync = runner._sync_messages_and_touch  # pyright: ignore[reportPrivateUsage]
        _enqueue_task_event(isolated_redis, uid, cid, "retry-min-1", wake=True)

        async def _verify() -> None:
            # 1. Transient failure in baseline _sync_messages_and_touch leaves Redis unacked.
            async def _fail_sync() -> None:
                raise RuntimeError("transient sqlite busy")

            runner._sync_messages_and_touch = _fail_sync  # type: ignore[method-assign]
            with pytest.raises(RuntimeError, match="transient sqlite busy"):
                await runner._drain_task_events_at_turn_end()  # pyright: ignore[reportPrivateUsage]
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 1
            assert len(runner.chat_messages) == orig_len + 1

            # 2. Retry detects staged ID in memory (zero duplicate), commits once, acks Redis!
            runner._sync_messages_and_touch = orig_sync  # type: ignore[method-assign]
            drained = await runner._drain_task_events_at_turn_end()  # pyright: ignore[reportPrivateUsage]
            assert drained is not None and len(drained) == 1
            assert len(runner.chat_messages) == orig_len + 1
            assert runner.chat_messages[-1]["_msg_id"] == "task-event-retry-min-1"
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0
            db_head = message_data.load_head_state(cid, owner_id=uid)
            assert db_head is not None and db_head.canonical_count == orig_len + 1

        asyncio.run(_verify())
        assert prefix_loads == []
    finally:
        crypto_context.clear_active_kconv(tok)


def test_turn_end_drain_aborts_on_session_messages_replacement_and_retries_after_realign(
    isolated_redis: redis.Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ``session.messages`` is replaced during the real off-loop prefix lookup await,
    ``_drain_task_events_at_turn_end`` MUST abort with zero side effects (no splice into
    either old ``chat_messages`` or new ``session.messages``, no SQLite write, no Redis
    ack, returning ``None``). Once ``chat_messages`` is realigned with ``session.messages``,
    retrying drains and commits the event exactly once.
    """
    monkeypatch.setattr(redis_clients, "redis_client_user", isolated_redis)
    seeded = _seed_windowed_encrypted_conv(isolated_redis, n_turns=25, tail_turns=3)
    uid, cid, kconv = seeded["uid"], seeded["cid"], seeded["kconv"]

    tok = crypto_context.set_active_kconv(kconv)
    try:
        runner, _emitted, prefix_loads = _make_runner(isolated_redis, seeded)
        old_messages = runner.chat_messages
        assert isinstance(old_messages, MessageList)
        orig_len = len(old_messages)
        orig_head = message_data.load_head_state(cid, owner_id=uid)
        assert orig_head is not None

        # Open a second independent windowed MessageList to serve as the replacement.
        db = runner.runtime.database
        assert isinstance(db, FlopsDatabase)
        new_messages = db.open_session_messages(
            cid, owner_id=uid, keys=runner.keys, meta=runner.session.meta,
        )
        assert isinstance(new_messages, MessageList)
        assert new_messages is not old_messages
        assert new_messages.is_windowed and len(new_messages) == orig_len
        orig_new_loader = new_messages._slot_loader  # pyright: ignore[reportPrivateUsage]

        def _spy_new_loader(idx: int) -> Dict[str, Any]:
            prefix_loads.append(idx)
            assert orig_new_loader is not None
            return orig_new_loader(idx)

        new_messages._slot_loader = _spy_new_loader  # pyright: ignore[reportPrivateUsage]

        _enqueue_task_event(isolated_redis, uid, cid, "replace-abort-1", wake=True)

        sync_calls = {"n": 0}
        orig_sync = runner._sync_messages_and_touch  # pyright: ignore[reportPrivateUsage]

        async def _spy_sync() -> None:
            sync_calls["n"] += 1
            await orig_sync()

        runner._sync_messages_and_touch = _spy_sync  # type: ignore[method-assign]

        entered = threading.Event()
        release = threading.Event()
        orig_cpm = message_data.canonical_prefix_membership
        block_once = {"flag": True}

        def _blocked_cpm(*args: Any, **kwargs: Any) -> Any:
            if block_once["flag"]:
                block_once["flag"] = False
                entered.set()
                assert release.wait(timeout=5.0)
            return orig_cpm(*args, **kwargs)

        monkeypatch.setattr(ml_mod, "canonical_prefix_membership", _blocked_cpm)

        async def _verify() -> None:
            task = asyncio.create_task(runner._drain_task_events_at_turn_end())  # pyright: ignore[reportPrivateUsage]
            while not entered.is_set():
                await asyncio.sleep(0.005)
            # Replace session.messages while real off-loop prefix lookup is awaiting!
            runner.session.messages = new_messages
            release.set()
            result = await task

            # Aborted cleanly with zero side effects anywhere!
            assert result is None
            assert sync_calls["n"] == 0
            assert len(old_messages) == orig_len
            assert not old_messages.has_pending_changes
            assert len(new_messages) == orig_len
            assert not new_messages.has_pending_changes
            assert message_data.load_head_state(cid, owner_id=uid) == orig_head
            assert message_data.canonical_message_slot(cid, "task-event-replace-abort-1", owner_id=uid) is None
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 1

            # Calling again while still diverged also aborts immediately with zero side effects.
            assert await runner._drain_task_events_at_turn_end() is None  # pyright: ignore[reportPrivateUsage]
            assert sync_calls["n"] == 0
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 1

            # Realign chat_messages with session.messages -> retry commits exactly once!
            runner.chat_messages = runner.session.messages
            drained = await runner._drain_task_events_at_turn_end()  # pyright: ignore[reportPrivateUsage]
            assert drained is not None and len(drained) == 1
            assert sync_calls["n"] == 1
            assert len(old_messages) == orig_len
            assert len(new_messages) == orig_len + 1
            assert new_messages[-1]["_msg_id"] == "task-event-replace-abort-1"
            db_head = message_data.load_head_state(cid, owner_id=uid)
            assert db_head is not None and db_head.canonical_count == orig_len + 1
            assert message_data.canonical_message_slot(cid, "task-event-replace-abort-1", owner_id=uid) is not None
            assert isolated_redis.llen(pending_task_events_key(uid, cid)) == 0

        asyncio.run(_verify())
        assert prefix_loads == []
    finally:
        crypto_context.clear_active_kconv(tok)
