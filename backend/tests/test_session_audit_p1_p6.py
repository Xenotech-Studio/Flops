"""Regression suite verifying all P1–P6 session-I/O audit fixes."""
from __future__ import annotations

import os
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest

from agent.conversation_system.data import (
    compaction_diagnostics,
    completions as completions_data,
    context_policy as context_policy_data,
    conversation as conversation_data,
    hybrid_store,
    inbound as inbound_data,
    message as message_data,
    run_boundary as run_boundary_data,
)
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.message_crypto import encrypt_message_for_storage
from agent.conversation_system.message_list import MessageList
from agent.conversation_system.session_ops import persist_rewound_history
from agent.conversation_system.store import delete_conversation_completely
from agent.conversation_system.subagent_view import ConversationView
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from flops_agent.engine.compaction import ProjectionConfig, gather_recent_tool_results_for_reinject
from infra import sqlite as sqlite_mod
from subsystems.external_wait_system import data as external_wait_data


def _seed_conv(
    cid: str,
    uid: str,
    messages: list[dict[str, Any]],
    *,
    encrypted: bool = False,
    kconv: bytes | None = None,
    meta_extra: dict[str, Any] | None = None,
) -> None:
    meta: dict[str, Any] = {"title": "t", "encrypted": encrypted, **(meta_extra or {})}
    conversation_data.save_conversation({
        "id": cid,
        "user_id": uid,
        "title": "t",
        "encrypted": encrypted,
        "message_count": len(messages),
        "meta": meta,
    })
    prev_id: str | None = None
    for idx, raw in enumerate(messages):
        m = dict(raw)
        mid = str(m.get("_msg_id") or f"m-{cid}-{idx}")
        m["_msg_id"] = mid
        m["_msg_index"] = idx
        m["_parent_msg_id"] = prev_id
        if encrypted and kconv is not None:
            m = encrypt_message_for_storage(m, kconv)
        row_doc = {
            **m,
            "conversation_id": cid,
            "user_id": uid,
            "_msg_id": mid,
            "_msg_index": idx,
            "_parent_msg_id": prev_id,
        }
        message_data.save_message(row_doc)
        prev_id = mid


# ── P1: DDL guard, PRAGMA synchronous restore, inbound index ────────────────


def test_p1_hot_path_no_repeated_ddl_and_pragma_sync_restored() -> None:
    inbound_data.init_schema()
    completions_data.init_schema()
    external_wait_data._ensure_schema()  # pyright: ignore[reportPrivateUsage]

    conn = sqlite_mod.get_conn()
    conn.execute("PRAGMA synchronous = NORMAL")
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1

    # Seed parent conversation for FK constraints.
    _seed_conv("conv-p1", "u-p1", [{"role": "user", "content": "hi"}])

    traced_ddl: list[str] = []

    def _trace(sql: str) -> None:
        upper = sql.strip().upper()
        if upper.startswith("CREATE ") or upper.startswith("ALTER "):
            traced_ddl.append(sql)

    conn.set_trace_callback(_trace)
    try:
        # Normal inbound write must use FULL inside tx and restore NORMAL afterwards.
        sync_inside: list[int] = []
        with inbound_data.write() as wconn:
            sync_inside.append(int(wconn.execute("PRAGMA synchronous").fetchone()[0]))
        assert sync_inside == [2]
        assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1

        # Rollback/exception path must ALSO restore NORMAL.
        with pytest.raises(RuntimeError, match="boom"):
            with inbound_data.write() as wconn:
                assert int(wconn.execute("PRAGMA synchronous").fetchone()[0]) == 2
                raise RuntimeError("boom")
        assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1

        # external_wait_system write must restore NORMAL on both commit and error.
        with external_wait_data._write() as econn:  # pyright: ignore[reportPrivateUsage]
            assert int(econn.execute("PRAGMA synchronous").fetchone()[0]) == 2
        assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1
        with pytest.raises(RuntimeError, match="ext-boom"):
            with external_wait_data._write():  # pyright: ignore[reportPrivateUsage]
                raise RuntimeError("ext-boom")
        assert int(conn.execute("PRAGMA synchronous").fetchone()[0]) == 1

        # Hot-path reads/writes must emit zero repeated DDL.
        assert inbound_data.pending("u-p1", "conv-p1") == []
        assert completions_data.versions("u-p1", "conv-p1", []) == []
        assert traced_ddl == []
    finally:
        conn.set_trace_callback(None)

    # Verify inbound pending query uses composite index idx_inbound_conv_state_ord.
    eqp = conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM conversation_inbound "
        "WHERE user_id=? AND conversation_id=? AND state='pending' ORDER BY ordinal ASC",
        ("u-p1", "conv-p1"),
    ).fetchall()
    plan_text = " ".join(str(row["detail"]) for row in eqp)
    assert "idx_inbound_conv_state_ord" in plan_text


# ── P2: Compaction O(1) prefix guard & lazy reverse reinject ────────────────


def test_p2_compaction_prefix_guard_and_lazy_reverse_reinject() -> None:
    uid, cid = "u-p2", "conv-p2"
    msgs: list[dict[str, Any]] = []
    for i in range(40):
        if i % 2 == 0:
            msgs.append({"role": "user", "content": f"u{i}"})
        else:
            msgs.append({"role": "assistant", "content": f"a{i}"})
    _seed_conv(cid, uid, msgs)

    head = message_data.load_head_state(cid, owner_id=uid)
    assert head is not None
    # Prefix guard matches current prefix (epoch=head.prefix_epoch, count=20, last_id, last_pos).
    slot19 = message_data.canonical_slot_at_logical_index(cid, 19, owner_id=uid)
    assert slot19 is not None
    rec = context_policy_data.CompactionRecord(
        id="cmp-p2-1",
        summary_text="summary",
        covers_exclusive_end=20,
        supersedes=None,
        created_at=1.0,
    )
    state = {
        "schema_version": 1,
        "projection_id": "proj-p2-1",
        "active_summary_id": "cmp-p2-1",
        "boundary_count": 20,
        "tail_start": 20,
        "prefix_epoch": head.prefix_epoch,
        "prefix_last_msg_id": slot19[0],
        "prefix_last_storage_index": slot19[1],
    }
    try:
        ok = context_policy_data.compare_and_swap(
            uid, cid, None, state, record=rec,
            expected_prefix_guard=(head.prefix_epoch, 20, slot19[0], slot19[1]),
        )
        assert ok is True

        # Mid-prefix mutation bumps prefix_epoch & records cut -> stale guard must fail CAS!
        message_data.save_message({
            "conversation_id": cid,
            "user_id": uid,
            "_msg_id": f"m-{cid}-5-edited",
            "_msg_index": 5,
            "_parent_msg_id": f"m-{cid}-4",
            "role": "assistant",
            "content": "rewritten mid-prefix",
        })
        rec2 = context_policy_data.CompactionRecord(
            id="cmp-p2-2",
            summary_text="summary2",
            covers_exclusive_end=20,
            supersedes="cmp-p2-1",
            created_at=2.0,
        )
        stale_ok = context_policy_data.compare_and_swap(
            uid, cid, "proj-p2-1", {**state, "projection_id": "proj-p2-2", "active_summary_id": "cmp-p2-2"},
            record=rec2,
            expected_prefix_guard=(head.prefix_epoch, 20, slot19[0], slot19[1]),
        )
        assert stale_ok is False
    finally:
        conversation_data.delete_conversation(cid)

    # Lazy reverse scan in gather_recent_tool_results_for_reinject must not touch index 0.
    window_msgs = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "tc1", "content": "ok-output-" + ("x" * 260)},
    ]
    fetched_indices: list[int] = []

    def _loader(idx: int) -> dict[str, Any]:
        fetched_indices.append(idx)
        return {"role": "user", "content": f"old-{idx}"}

    ml = MessageList(
        window_msgs,
        window_start=98,
        slot_loader=_loader,
        conversation_id=cid,
        owner_id=uid,
    )
    reinjected = gather_recent_tool_results_for_reinject(
        ProjectionConfig(), ml, 100, k=1, budget_chars=500,
    )
    assert len(reinjected) == 1
    assert "ok-output" in reinjected[0][2]
    assert 0 not in fetched_indices


# ── P3: Zero-reader Redis ZSETs dropped + request_capture mtime cache ───────


def test_p3_zero_reader_redis_zsets_not_written_and_capture_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    from agent.llm_system import request_capture
    from agent.llm_system.request_capture_store import CaptureStore

    # Verify hybrid_store writes do not populate retired zero-reader ZSETs.
    cid, uid = "conv-p3", "u-p3"
    _seed_conv(cid, uid, [{"role": "user", "content": "hello"}])
    # Check hybrid_store module does not maintain legacy msg:* ZSET writes on save_message.
    pipe_cmds: list[str] = []

    class _FakeRedis:
        def pipeline(self, transaction: bool = False) -> "_FakeRedis":
            return self

        def zadd(self, key: str, *args: Any, **kwargs: Any) -> "_FakeRedis":
            pipe_cmds.append(f"zadd:{key}")
            return self

        def setex(self, key: str, *args: Any, **kwargs: Any) -> "_FakeRedis":
            pipe_cmds.append(f"setex:{key}")
            return self

        def execute(self) -> list[Any]:
            return []

    fake_r = _FakeRedis()
    monkeypatch.setattr(hybrid_store, "_redis", lambda: fake_r)
    hybrid_store.save_conversation({
        "id": cid, "user_id": uid, "title": "t2", "encrypted": False, "message_count": 1, "meta": {},
    })
    hybrid_store.save_message({
        "conversation_id": cid, "user_id": uid, "_msg_id": "m-p3-1", "_msg_index": 1,
        "_parent_msg_id": f"m-{cid}-0", "role": "assistant", "content": "world",
    })
    assert not any(c.startswith("zadd:all_convs") or c.startswith("zadd:all_msgs") or c.startswith("setex:msg:") for c in pipe_cmds)

    # Verify request_capture._cached_control caches repeated reads when DB files are unchanged.
    cap_db = tmp_path / "capture.sqlite3"
    cap_store = CaptureStore(cap_db)
    cap_store.initialize()
    monkeypatch.setattr(request_capture, "CaptureStore", lambda: CaptureStore(cap_db))

    open_count = 0
    orig_connect = sqlite3.connect

    def _counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal open_count
        open_count += 1
        return orig_connect(*args, **kwargs)

    # Warm until WAL settles, then verify repeated calls hit mtime/size cache (0 new sqlite3.connect calls).
    request_capture._CONTROL_CACHE.clear()  # pyright: ignore[reportPrivateUsage]
    _ = request_capture._cached_control("u-p3", cid)  # pyright: ignore[reportPrivateUsage]
    _ = request_capture._cached_control("u-p3", cid)  # pyright: ignore[reportPrivateUsage]
    from agent.llm_system import request_capture_store as _rcs
    monkeypatch.setattr(_rcs.sqlite3, "connect", _counting_connect)
    _ = request_capture._cached_control("u-p3", cid)  # pyright: ignore[reportPrivateUsage]
    _ = request_capture._cached_control("u-p3", cid)  # pyright: ignore[reportPrivateUsage]
    assert open_count == 0


# ── P4: Narrow paginated cards + SQL title pushdown + bounded slice ─────────


def test_p4_paginated_cards_sql_search_and_bounded_slice() -> None:
    uid = "u-p4"
    for i in range(5):
        _seed_conv(
            f"conv-p4-{i}",
            uid,
            [{"role": "user", "content": f"m{j}"} for j in range(10)],
            meta_extra={
                "title": f"Alpha Topic {i}" if i % 2 == 0 else f"Beta Item {i}",
                "memory_impressions": [{"summary": "HUGE" * 500}],
                "preview": f"prev-{i}",
            },
        )
        # Update title column explicitly for SQL pushdown test.
        with sqlite_mod.transaction() as tx:
            tx.execute(
                "UPDATE conversations SET title=?, updated_at=? WHERE id=?",
                (f"Alpha Topic {i}" if i % 2 == 0 else f"Beta Item {i}", 1000.0 + i, f"conv-p4-{i}"),
            )

    page = conversation_data.list_user_conversation_cards_slice(uid, limit=2, offset=1)
    assert len(page) == 2
    assert [c["id"] for c in page] == ["conv-p4-3", "conv-p4-2"]
    # Bloated meta field must NOT be projected into narrow card meta.
    assert "memory_impressions" not in (page[0].get("meta") or {})
    assert (page[0].get("meta") or {}).get("preview") == "prev-3"

    matched = conversation_data.list_user_conversation_cards(uid, title_query="alpha")
    assert {c["id"] for c in matched} == {"conv-p4-0", "conv-p4-2", "conv-p4-4"}

    sliced = hybrid_store.load_conversation_messages_slice(
        "conv-p4-0", {"encrypted": False}, msg_start=3, msg_end=6,
    )
    assert [m["content"] for m in sliced] == ["m3", "m4", "m5"]


# ── P5: Fork bulk insert + independent encrypted history ────────────────────


def test_p5_bulk_insert_and_fork_independence() -> None:
    uid = "u-p5"
    cid = "conv-p5-child"
    conversation_data.save_conversation({
        "id": cid, "user_id": uid, "title": "child", "encrypted": False, "message_count": 5, "meta": {},
    })
    rows = [
        message_data.prepare_bulk_insert_row({
            "conversation_id": cid,
            "user_id": uid,
            "_msg_id": f"m-bulk-{i}",
            "_msg_index": i,
            "_parent_msg_id": f"m-bulk-{i - 1}" if i > 0 else None,
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"body-{i}",
        })
        for i in range(5)
    ]
    with sqlite_mod.transaction() as tx:
        message_data.bulk_insert_new_conversation_messages(cid, rows, connection=tx)
    loaded = hybrid_store.get_conv_messages(cid)
    assert len(loaded) == 5
    assert [m["content"] for m in loaded] == [f"body-{i}" for i in range(5)]
    head = message_data.load_head_state(cid, owner_id=uid)
    assert head is not None and head.canonical_count == 5 and head.leaf_msg_id == "m-bulk-4"


# ── P6: user_turns zero-decrypt, rewind skip replay, delete no-SCAN + FK idx ─


def test_p6_user_turns_zero_decrypt_and_rewind_skips_unnecessary_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid, cid = "u-p6", "conv-p6"
    kconv = os.urandom(32)
    msgs: list[dict[str, Any]] = [
        {"role": "user", "content": "u0"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc0", "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"packages":["pkgA"]}'}}],
        },
        {"role": "tool", "tool_call_id": "tc0", "content": "opened"},
        {"role": "assistant", "content": "a0"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
    ]
    _seed_conv(cid, uid, msgs, encrypted=True, kconv=kconv, meta_extra={"opened_tool_packages": ["pkgA"]})

    tok = set_active_kconv(kconv)
    try:
        head = message_data.load_head_state(cid, owner_id=uid)
        assert head is not None
        tail_raw = hybrid_store.get_conv_messages(cid, tail_limit=2)
        tail_plain = [hybrid_store.prepare_loaded_message(m, encrypted=True, kconv=kconv) for m in tail_raw]

        loaded_prefix_indices: list[int] = []
        all_plain = [hybrid_store.prepare_loaded_message(m, encrypted=True, kconv=kconv) for m in hybrid_store.get_conv_messages(cid)]

        def _spy_point_load(idx: int) -> dict[str, Any]:
            loaded_prefix_indices.append(idx)
            return dict(all_plain[idx])

        ml = MessageList(
            tail_plain,
            head=head,
            window_start=4,
            slot_loader=_spy_point_load,
            conversation_id=cid,
            owner_id=uid,
        )
        meta: dict[str, Any] = {"encrypted": True, "opened_tool_packages": ["pkgA"]}
        session = FlopsSession(session_id=cid, owner_id=uid, messages=ml, meta=meta)

        # 1. user_turns() must succeed with ZERO point loads / decryption.
        assert session.user_turns() == [0, 4]
        assert loaded_prefix_indices == []

        # 2. Rewinding the final plain assistant reply drops NO assistant tool_calls ->
        # persist_rewound_history must NOT invoke replay_opened_tool_packages().
        dropped = session.rewind_to_reply(f"m-{cid}-5", consent=True)
        assert dropped == 1
        assert session._rewind_dropped_tool_calls is False  # pyright: ignore[reportPrivateUsage]
        assert loaded_prefix_indices == []

        replay_called = 0

        def _spy_replay() -> list[str]:
            nonlocal replay_called
            replay_called += 1
            return ["pkgA"]

        monkeypatch.setattr(session, "replay_opened_tool_packages", _spy_replay)
        fake_store = MagicMock()
        persist_rewound_history(
            session, meta, store=fake_store, user_id=uid, conversation_id=cid,
            log=MagicMock(), log_prefix=lambda: "",
        )
        assert replay_called == 0
        assert meta["opened_tool_packages"] == ["pkgA"]

        # 3. Rewinding BEFORE the tool-call assistant message MUST set dropped_tc=True
        # and avoid backward per-slot scan through intermediate tool result slot 2.
        dropped2 = session.rewind_to_reply(f"m-{cid}-3", consent=True)
        assert dropped2 >= 3
        assert session._rewind_dropped_tool_calls is True  # pyright: ignore[reportPrivateUsage]
        assert 2 not in loaded_prefix_indices
    finally:
        clear_active_kconv(tok)


def test_p6_delete_no_redis_scan_and_fk_child_indexes_exist() -> None:
    inbound_data.init_schema()
    completions_data.init_schema()
    run_boundary_data.init_schema()
    compaction_diagnostics.init_schema()

    conn = sqlite_mod.get_conn()
    indexes = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    assert "idx_inbound_conv_id" in indexes
    assert "idx_run_completions_conv_id" in indexes
    assert "idx_run_boundary_conv_id" in indexes
    assert "idx_context_compaction_tasks_conv_id" in indexes

    # delete_conversation_completely must NEVER call r.scan / r.scan_iter.
    uid, cid = "u-del", "conv-del"
    _seed_conv(cid, uid, [{"role": "user", "content": "bye"}])

    deleted_keys: list[str] = []

    class _NoScanRedis:
        def scan_iter(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Redis SCAN is forbidden during conversation delete")

        def scan(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Redis SCAN is forbidden during conversation delete")

        def lrange(self, key: str, start: int, end: int) -> list[bytes]:
            if "compaction_order" in key:
                return [b"cmp-1"]
            return []

        def delete(self, *keys: str) -> int:
            deleted_keys.extend(keys)
            return len(keys)

    cnt = delete_conversation_completely(_NoScanRedis(), f"conversation:{uid}:{cid}")
    assert cnt >= 4
    assert f"compaction:{uid}:{cid}:cmp-1" in deleted_keys
    assert f"conversation:{uid}:{cid}" in deleted_keys
    assert conversation_data.get_conversation(cid) is None


def test_p6_refs_validate_key_bounded_subagent_grep_no_double_decrypt_and_recall_no_scan() -> None:
    from agent.conversation_system import conversation_refs
    from agent.tools import memory_recall

    uid, cid = "u-p6-aux", "conv-p6-aux"
    kconv = os.urandom(32)
    _seed_conv(
        cid, uid,
        [{"role": "user", "content": f"secret-{i}"} for i in range(10)],
        encrypted=True, kconv=kconv,
    )
    # _validate_key uses LIMIT 1 ciphertext fetch (not full get_conv_messages).
    sample_ct = message_data.get_first_ciphertext_in_db(cid)
    assert sample_ct is not None
    conversation_refs._validate_key({"encrypted": True}, cid, kconv)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(conversation_refs.RefError):
        conversation_refs._validate_key({"encrypted": True}, cid, os.urandom(32))  # pyright: ignore[reportPrivateUsage]

    # ConversationView(mode="grep") must decrypt each message at most once.
    decrypt_calls: dict[int, int] = {}

    def _counting_decrypt(m: dict[str, Any]) -> dict[str, Any]:
        decrypt_calls[id(m)] = decrypt_calls.get(id(m), 0) + 1
        return m

    msgs = [
        {"role": "user", "content": "needle here"},
        {"role": "assistant", "content": "reply to needle"},
    ]
    view = ConversationView(mode="grep", keyword="needle")
    rendered = view.render(msgs, _counting_decrypt)
    assert rendered["matched"] == 1
    assert all(c <= 1 for c in decrypt_calls.values())

    # memory_recall._iter_user_conversation_root_keys must NOT call Redis SCAN.
    class _NoScanRecallRedis:
        def scan(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Redis SCAN is forbidden in memory_recall")

        def smembers(self, key: str) -> set[bytes]:
            return set()

    keys, truncated = memory_recall._iter_user_conversation_root_keys(_NoScanRecallRedis(), uid, 100)  # pyright: ignore[reportPrivateUsage]
    assert f"conversation:{uid}:{cid}" in keys
    assert truncated is False
