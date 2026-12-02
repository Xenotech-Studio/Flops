"""Adversarial, concurrency, compatibility, and query-plan tests for the 3 hot-path fixes:

1. Zero-scan O(1) run_boundary (v2 anchor + prefix_epoch + conversation_prefix_cuts + v1 compat)
2. One-time covering-index CAS initialization of legacy history_rev IS NULL heads
3. Indexed completions.versions lookup via existing idx_msg_run(run_id)
"""
from __future__ import annotations

import concurrent.futures
import copy
import os
import subprocess
import sys
import textwrap
import time
from typing import Any
from uuid import uuid4

import pytest
import redis

from infra import redis_clients, sqlite as sql_mod
from agent.conversation_system import durable_input, store
from agent.conversation_system.data import (
    completions,
    context_policy as cp_data,
    conversation as conv_data,
    inbound as inbound_data,
    message as message_data,
    run_boundary,
)
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from flops_agent import Runtime
from flops_agent.engine import stable_compaction as stable
from flops_agent.seams.database import sync_session


def _make_conv(r: Any, *, n_messages: int = 0) -> tuple[str, str, str, FlopsDatabase, Runtime]:
    uid = "hotspot-owner-" + uuid4().hex[:6]
    cid = "hotspot-conv-" + uuid4().hex[:8]
    conv_key = store.conversation_meta_key(uid, cid)
    db = FlopsDatabase(r)
    rt = Runtime(database=db, session_class=FlopsSession)
    db.create_session(cid, meta={"id": cid, "title": "Hotspot Test", "encrypted": False}, owner_id=uid)
    if n_messages > 0:
        msgs = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"synthetic msg {i}",
                "run_id": f"run-{i // 2}",
            }
            for i in range(n_messages)
        ]
        db.append_messages(cid, msgs, owner_id=uid)
    return uid, cid, conv_key, db, rt


# ── 1. run_boundary: zero-scan, position gaps, counterexamples, concurrency, v1 compat ──


def test_run_boundary_v2_zero_scan_and_post_boundary_edits_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, conv_key, db, rt = _make_conv(r, n_messages=40)
    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None

    # Ensure zero full-prefix identity scans on both record() and resolve_latest().
    def _forbid_scan(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("v2 run_boundary must not scan historical prefix")

    monkeypatch.setattr(message_data, "iter_canonical_boundary_identities", _forbid_scan)

    # Record boundary at end=40 before appending new run's turn.
    saved = run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-v2-main",
        messages=session.messages,
        start_exclusive_end=40,
        trigger_kind="new_run",
    )
    assert saved["schema_version"] == 2
    assert saved["recorded_prefix_epoch"] == 0
    assert saved["prefix_last_storage_index"] == 39
    assert saved["prefix_history_sha256"] == ""

    # 1) Pure append after boundary: resolves in O(1).
    session.append({"role": "user", "content": "new turn"})
    session.append({"role": "assistant", "content": "draft reply"})
    sync_session(db, session)
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=session.messages)["run_id"] == "run-v2-main"

    # 2) Post-boundary in-place edit (>= 40) bumps global prefix_epoch, yet prefix [0, 40) is intact!
    store.replace_conversation_message(
        r, conv_key, 41, {"role": "assistant", "content": "edited post-boundary reply"},
    )
    reloaded = rt.load_session_sync(cid, owner_id=uid)
    assert reloaded is not None
    head_after_edit = message_data.load_head_state(cid, owner_id=uid)
    assert head_after_edit is not None and head_after_edit.prefix_epoch == 1
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=reloaded.messages)["run_id"] == "run-v2-main"

    # 3) Post-boundary splice (task_event insertion at index 41 >= 40) bumps prefix_epoch again, still valid!
    store.splice_conversation_tail(
        r,
        conv_key,
        cut_logical_index=41,
        new_tail=[
            {"_msg_id": "task-event-bg-1", "role": "user", "isMeta": True, "kind": "task_event", "content": "bg"},
            {"role": "assistant", "content": "reply after splice"},
        ],
    )
    reloaded2 = rt.load_session_sync(cid, owner_id=uid)
    assert reloaded2 is not None
    head_after_splice = message_data.load_head_state(cid, owner_id=uid)
    assert head_after_splice is not None and head_after_splice.prefix_epoch == 2
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=reloaded2.messages)["run_id"] == "run-v2-main"

    # 4) Idempotent retry of same run_id after post-boundary edits succeeds; conflicting end fails.
    again = run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-v2-main",
        messages=reloaded2.messages,
        start_exclusive_end=40,
        trigger_kind="resume",
    )
    assert again["run_id"] == "run-v2-main"
    with pytest.raises(ValueError, match="run_boundary_identity_conflict"):
        run_boundary.record(
            user_id=uid,
            conversation_id=cid,
            run_id="run-v2-main",
            messages=reloaded2.messages,
            start_exclusive_end=38,
            trigger_kind="resume",
        )


def test_run_boundary_v2_rejects_same_role_mid_prefix_edit_and_truncate_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, conv_key, db, rt = _make_conv(r, n_messages=10)
    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None

    run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-mid-edit",
        messages=session.messages,
        start_exclusive_end=8,
        trigger_kind="new_run",
    )
    boundary_last_id = session.messages[7]["_msg_id"]

    # Counterexample A: same-role in-place edit strictly before E-1 (index 0), keeping len>=8 AND msg[7]._msg_id intact!
    store.replace_conversation_message(
        r, conv_key, 0, {"role": "user", "content": "secretly rewritten turn 0"},
    )
    reloaded = rt.load_session_sync(cid, owner_id=uid)
    assert reloaded is not None
    assert len(reloaded.messages) == 10
    assert reloaded.messages[7]["_msg_id"] == boundary_last_id  # tail anchor unchanged!
    with pytest.raises(run_boundary.BoundaryUnavailable, match="stale"):
        run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=reloaded.messages)

    # Counterexample B: truncate < E then re-append identical roles back to original length.
    run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-trunc-restore",
        messages=reloaded.messages,
        start_exclusive_end=8,
        trigger_kind="new_run",
    )
    store.truncate_conversation_messages(r, conv_key, keep=4)
    db.append_messages(
        cid,
        [{"role": "user" if i % 2 == 0 else "assistant", "content": f"replacement {i}"} for i in range(4, 10)],
        owner_id=uid,
    )
    reloaded2 = rt.load_session_sync(cid, owner_id=uid)
    assert reloaded2 is not None and len(reloaded2.messages) == 10
    with pytest.raises(run_boundary.BoundaryUnavailable, match="stale"):
        run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=reloaded2.messages)


def test_run_boundary_v2_handles_position_gaps_and_gap_fill_attack(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, conv_key, _db, rt = _make_conv(r, n_messages=0)

    # Insert canonical rows with physical storage gaps: [0, 1, 5, 6, 10].
    for pos, role in [(0, "user"), (1, "assistant"), (5, "user"), (6, "assistant"), (10, "user")]:
        message_data.save_message({
            "_msg_id": f"gap-m-{pos}",
            "conversation_id": cid,
            "user_id": uid,
            "role": role,
            "content": f"at {pos}",
            "_msg_index": pos,
            "created_at": 100.0 + pos,
        })
    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None and len(session.messages) == 5

    # Boundary at logical end=3 -> physical slots [0, 1, 5], prefix_last_storage_index=5.
    saved = run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-gaps",
        messages=session.messages,
        start_exclusive_end=3,
        trigger_kind="new_run",
    )
    assert saved["prefix_last_msg_id"] == "gap-m-5"
    assert saved["prefix_last_storage_index"] == 5

    # Post-boundary edit at physical 6 (> 5): still valid!
    store.replace_conversation_message(r, conv_key, 3, {"role": "assistant", "content": "edited at 6"})
    s1 = rt.load_session_sync(cid, owner_id=uid)
    assert s1 is not None
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=s1.messages)["run_id"] == "run-gaps"

    # Malicious/anomalous gap-fill insert at physical 3 (<= 5): MUST invalidate boundary!
    message_data.save_message({
        "_msg_id": "gap-fill-3",
        "conversation_id": cid,
        "user_id": uid,
        "role": "user",
        "content": "inserted into gap 3",
        "_msg_index": 3,
        "created_at": 200.0,
    })
    s2 = rt.load_session_sync(cid, owner_id=uid)
    assert s2 is not None
    with pytest.raises(run_boundary.BoundaryUnavailable, match="stale"):
        run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=s2.messages)


def test_run_boundary_v2_fail_closed_if_cut_watermark_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, _conv_key, _db, rt = _make_conv(r, n_messages=6)
    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None
    run_boundary.record(
        user_id=uid,
        conversation_id=cid,
        run_id="run-old-worker-sim",
        messages=session.messages,
        start_exclusive_end=4,
        trigger_kind="new_run",
    )
    # Simulate an unupgraded worker bumping prefix_epoch without inserting into conversation_prefix_cuts.
    with sql_mod.transaction(immediate=True) as conn:
        conn.execute("UPDATE conversations SET prefix_epoch = prefix_epoch + 1 WHERE id=?", (cid,))
    reloaded = rt.load_session_sync(cid, owner_id=uid)
    assert reloaded is not None
    with pytest.raises(run_boundary.BoundaryUnavailable, match="stale"):
        run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=reloaded.messages)


def test_run_boundary_unbound_in_memory_detects_first_msg_id_change() -> None:
    uid = "unbound-owner-" + uuid4().hex[:6]
    cid = "unbound-conv-" + uuid4().hex[:6]
    conv_data.save_conversation({"id": cid, "user_id": uid})
    msgs = [
        {"_msg_id": "m0", "_msg_index": 0, "role": "user", "content": "a"},
        {"_msg_id": "m1", "_msg_index": 1, "role": "assistant", "content": "b"},
        {"_msg_id": "m2", "_msg_index": 2, "role": "user", "content": "c"},
    ]
    saved = run_boundary.record(
        user_id=uid, conversation_id=cid, run_id="run-mem",
        messages=msgs, start_exclusive_end=2, trigger_kind="new_run",
    )
    assert saved["schema_version"] == 2
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=msgs)["run_id"] == "run-mem"
    # Mutating index 0 _msg_id while keeping role & index 1 _msg_id identical MUST be rejected!
    tampered = copy.deepcopy(msgs)
    tampered[0]["_msg_id"] = "m0-different"
    with pytest.raises(run_boundary.BoundaryUnavailable, match="stale"):
        run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=tampered)


def test_run_boundary_v1_legacy_row_compatibility_and_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, conv_key, db, rt = _make_conv(r, n_messages=6)
    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None
    run_boundary.init_schema()

    # Insert a genuine pre-upgrade v1 row (role-only digest, NULL new columns).
    v1_digest = stable.history_digest([{"role": m["role"]} for m in session.messages[:4]])
    with sql_mod.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO conversation_run_boundaries(
                run_id, schema_version, user_id, conversation_id, start_exclusive_end,
                prefix_last_msg_id, prefix_history_sha256, trigger_kind, created_at
            ) VALUES(?, 1, ?, ?, ?, ?, ?, 'new_run', ?)
            """,
            ("run-legacy-v1", uid, cid, 4, session.messages[3]["_msg_id"], v1_digest, time.time() - 10.0),
        )

    # Pre-upgrade v1 row still resolves cleanly (extreme compaction does not break).
    resolved = run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=session.messages)
    assert resolved["run_id"] == "run-legacy-v1"
    assert resolved["schema_version"] == 1

    # New run writes schema_version=2 and supersedes v1 as latest().
    new_row = run_boundary.record(
        user_id=uid, conversation_id=cid, run_id="run-upgraded-v2",
        messages=session.messages, start_exclusive_end=6, trigger_kind="new_run",
    )
    assert new_row["schema_version"] == 2
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=session.messages)["run_id"] == "run-upgraded-v2"

    # Prior in-flight run CAS guard rejects old run_id now that new_row is latest.
    assert not cp_data.compare_and_swap(
        uid, cid, expected_projection_id=None, state={"projection_id": "p-stale"},
        expected_latest_run_id="run-legacy-v1",
    )

    # Verify idx_run_boundary_latest_v2 eliminates temp B-tree on latest() query.
    eqp = [
        str(row[-1])
        for row in sql_mod.get_conn().execute(
            "EXPLAIN QUERY PLAN SELECT * FROM conversation_run_boundaries "
            "WHERE user_id=? AND conversation_id=? ORDER BY created_at DESC, run_id DESC LIMIT 1",
            (uid, cid),
        ).fetchall()
    ]
    assert not any("TEMP B-TREE" in line.upper() for line in eqp), f"Unexpected temp sort: {eqp}"


def test_run_boundary_concurrent_record_and_append(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, _conv_key, db, rt = _make_conv(r, n_messages=20)
    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None

    def _writer() -> None:
        for i in range(5):
            db.append_messages(cid, [{"role": "user", "content": f"bg-{i}"}], owner_id=uid)

    def _recorder() -> dict[str, Any]:
        return run_boundary.record(
            user_id=uid, conversation_id=cid, run_id="run-concurrent",
            messages=session.messages, start_exclusive_end=20, trigger_kind="new_run",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_w = pool.submit(_writer)
        f_r = pool.submit(_recorder)
        f_w.result()
        row = f_r.result()
    assert row["start_exclusive_end"] == 20
    assert row["prefix_last_storage_index"] == 19
    reloaded = rt.load_session_sync(cid, owner_id=uid)
    assert reloaded is not None and len(reloaded.messages) == 25
    assert run_boundary.resolve_latest(user_id=uid, conversation_id=cid, messages=reloaded.messages)["run_id"] == "run-concurrent"


# ── 2. history_rev=NULL one-time covering-index CAS init ───────────────────────


def test_legacy_null_history_rev_initializes_once_with_covering_index_and_concurrent_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, _conv_key, db, rt = _make_conv(r, n_messages=300)

    # Reset to legacy pre-upgrade state (history_rev = NULL).
    with sql_mod.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE conversations SET history_rev=NULL, history_count=0, leaf_msg_id=NULL, leaf_storage_index=-1 WHERE id=?",
            (cid,),
        )

    # Verify covering index is used for COUNT(*) (no table lookup).
    eqp = [
        str(row[-1])
        for row in sql_mod.get_conn().execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1",
            (cid,),
        ).fetchall()
    ]
    assert any("COVERING INDEX" in line.upper() for line in eqp), f"Expected COVERING INDEX, got {eqp}"

    # Track calls to _compute_head_from_messages: must execute ONCE across repeated loads + deliver!
    compute_calls = 0
    orig_compute = message_data._compute_head_from_messages  # pyright: ignore[reportPrivateUsage]

    def _spy_compute(*a: Any, **kw: Any) -> Any:
        nonlocal compute_calls
        compute_calls += 1
        return orig_compute(*a, **kw)

    monkeypatch.setattr(message_data, "_compute_head_from_messages", _spy_compute)

    h1 = message_data.load_head_state(cid, owner_id=uid)
    assert h1 is not None and h1.history_rev == 0 and h1.canonical_count == 300
    assert compute_calls == 1

    # Subsequent reads & session open & durable_input.deliver must NOT recompute COUNT(*).
    h2 = message_data.load_head_state(cid, owner_id=uid)
    assert h2 == h1 and compute_calls == 1

    session = rt.load_session_sync(cid, owner_id=uid)
    assert session is not None and len(session.messages) == 300
    assert compute_calls == 1

    durable_input.receive(uid, cid, "legacy-q-1", {"role": "user", "content": "queued", "arrival": "injection"}, None)
    item = inbound_data.next_input(uid, cid, client_msg_id="legacy-q-1")
    assert item is not None
    delivered = durable_input.deliver(item, session=session, key=None, redis=r, run_id="r1", arrival="injection")
    assert len(delivered) == 1
    assert compute_calls == 1

    # Concurrent threads racing load_head_state + append on a fresh history_rev=NULL conversation.
    uid2, cid2, _k2, db2, _rt2 = _make_conv(r, n_messages=100)
    with sql_mod.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE conversations SET history_rev=NULL, history_count=0, leaf_msg_id=NULL, leaf_storage_index=-1 WHERE id=?",
            (cid2,),
        )
    compute_calls = 0

    def _reader() -> message_data.HistoryHead | None:
        return message_data.load_head_state(cid2, owner_id=uid2)

    def _appender(idx: int) -> None:
        db2.append_messages(cid2, [{"role": "user", "content": f"concurrent-{idx}"}], owner_id=uid2)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs: list[concurrent.futures.Future[Any]] = [
            pool.submit(_reader),
            pool.submit(_reader),
            pool.submit(_appender, 1),
            pool.submit(_reader),
            pool.submit(_appender, 2),
            pool.submit(_reader),
        ]
        for f in futs:
            f.result()

    assert compute_calls == 1
    final_head = message_data.load_head_state(cid2, owner_id=uid2)
    assert final_head is not None
    assert final_head.canonical_count == 102
    assert final_head.history_rev == 2
    assert message_data.count_canonical_messages(cid2, owner_id=uid2) == 102


# ── 3. completions.versions indexed lookup via idx_msg_run ─────────────────────


def test_completions_versions_uses_idx_msg_run_and_preserves_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    completions.init_schema()
    uid, cid, _conv_key, db, _rt = _make_conv(r, n_messages=400)

    # Another conversation / user with the SAME run_id must be isolated!
    other_uid = "other-user-" + uuid4().hex[:6]
    other_cid = "other-conv-" + uuid4().hex[:6]
    db.create_session(other_cid, meta={"id": other_cid, "encrypted": False}, owner_id=other_uid)
    target_run = "run-shared-id-" + uuid4().hex[:8]
    db.append_messages(other_cid, [{"role": "assistant", "content": "foreign", "run_id": target_run}], owner_id=other_uid)

    # Target conversation: tool msg + 2 canonical assistants + 1 orphaned assistant under target_run.
    db.append_messages(
        cid,
        [
            {"_msg_id": "r-a1", "role": "assistant", "content": "step1", "run_id": target_run},
            {"_msg_id": "r-t1", "role": "tool", "tool_call_id": "tc1", "content": "out", "run_id": target_run},
            {"_msg_id": "r-a2", "role": "assistant", "content": "step2", "run_id": target_run},
        ],
        owner_id=uid,
    )
    # Add an orphan assistant row under target_run (must be excluded).
    message_data.save_message({
        "_msg_id": "r-orphan",
        "conversation_id": cid,
        "user_id": uid,
        "role": "assistant",
        "content": "orphaned",
        "run_id": target_run,
        "_msg_index": 999,
        "is_canonical": 0,
    })

    # Verify EXPLAIN QUERY PLAN uses idx_msg_run(run_id=?), NOT idx_msg_conv_canon_idx.
    eqp = [
        str(row[-1])
        for row in sql_mod.get_conn().execute(
            """
            EXPLAIN QUERY PLAN
            SELECT m.msg_id, COALESCE(v.version, 0) AS version FROM messages m
            LEFT JOIN completion_message_versions v ON m.conversation_id=v.conversation_id AND m.msg_id=v.msg_id
            WHERE m.run_id=? AND +m.conversation_id=? AND +m.user_id=? AND m.role='assistant' AND +m.is_canonical=1
            ORDER BY m.msg_index
            """,
            (target_run, cid, uid),
        ).fetchall()
    ]
    assert any("idx_msg_run" in line for line in eqp), f"Expected idx_msg_run, got {eqp}"
    assert not any("idx_msg_conv_canon_idx" in line for line in eqp), f"Unexpected full conv scan: {eqp}"

    # Verify exact results, ordering, ownership isolation, and empty rid guard.
    assert completions.versions(uid, cid, target_run) == [["r-a1", 1], ["r-a2", 1]]
    assert completions.versions(other_uid, cid, target_run) == []
    assert completions.versions(uid, other_cid, target_run) == []
    assert completions.versions(uid, cid, "") == []

    # Verify bounded VM steps (must not scale with the 400 older messages).
    conn = sql_mod.get_conn()
    ticks = [0]
    conn.set_progress_handler(lambda: (ticks.__setitem__(0, ticks[0] + 1) or 0), 10)
    try:
        res = completions.versions(uid, cid, target_run)
    finally:
        conn.set_progress_handler(None, 0)
    assert res == [["r-a1", 1], ["r-a2", 1]]
    assert ticks[0] * 10 < 1000, f"completions.versions took too many VM steps: {ticks[0] * 10}"


def test_legacy_null_history_rev_cross_process_cas_consistency(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two separate OS processes concurrently reading & writing a legacy history_rev=NULL conversation."""
    r = redis.Redis(decode_responses=False)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid, cid, _conv_key, db, _rt = _make_conv(r, n_messages=120)
    with sql_mod.transaction(immediate=True) as conn:
        conn.execute(
            "UPDATE conversations SET history_rev=NULL, history_count=0, leaf_msg_id=NULL, leaf_storage_index=-1 WHERE id=?",
            (cid,),
        )

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    backend_dir = os.path.join(repo_root, "backend")
    agent_src = os.path.join(backend_dir, "flops_agent", "src")
    child_code = textwrap.dedent(f"""
        import sys
        sys.path[:0] = [{agent_src!r}, {backend_dir!r}, {repo_root!r}]
        from agent.conversation_system.data import message as message_data
        h = message_data.load_head_state({cid!r}, owner_id={uid!r})
        assert h is not None and h.canonical_count >= 120 and h.history_rev >= 0
        print("CHILD_OK", h.history_rev, h.canonical_count)
    """)
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "FLOPS_SQLITE_PATH": str(sql_mod.DB_PATH),
    }
    proc = subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    # Concurrently append from the parent process while the child process races lazy head init.
    db.append_messages(cid, [{"role": "user", "content": "parent-concurrent-append"}], owner_id=uid)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err[-1500:]
    assert "CHILD_OK" in out, out

    final_head = message_data.load_head_state(cid, owner_id=uid)
    assert final_head is not None
    assert final_head.canonical_count == 121
    assert final_head.history_rev == 1
    assert message_data.count_canonical_messages(cid, owner_id=uid) == 121

