"""Comprehensive tests for windowed Session reads, bounded projection, hot-path收口,
legacy/branch/encryption semantics, event-loop sync-miss guard, and write-side integration."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import redis

from flops_agent.engine import compaction, stable_compaction as stable
from flops_agent.engine.runtime import Runtime
from flops_agent.seams.compaction_store import CompactionRecord

from agent.conversation_system import context_policy, message_crypto, session_ops, store
from agent.conversation_system.data import (
    context_policy as cp_data,
    hybrid_store,
    message as message_data,
)
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.message_list import MessageList
from agent.conversation_system.message_metadata import format_message_metadata
from agent.conversation_system.store import (
    conversation_meta_key,
    save_merged_conversation,
)
from agent.crypto_system import crypto_context
from infra import redis_clients, sqlite as sqlite_mod


def _seed_summarized_conv(
    r: redis.Redis,
    *,
    encrypted: bool = True,
    n_turns: int = 80,
    tail_turns: int = 5,
    with_two_checkpoints: bool = False,
) -> Dict[str, Any]:
    """Create a conversation with ``4 * n_turns`` messages (user / assistant+tool_call /
    tool / assistant) and a committed v3 context projection covering everything before
    the last ``tail_turns`` turns (so ``reinject_indices`` are populated too)."""
    uid = f"u_win_{uuid.uuid4().hex[:8]}"
    cid = f"c_win_{uuid.uuid4().hex[:8]}"
    conv_key = conversation_meta_key(uid, cid)
    kconv = (b"W" * 32) if encrypted else None
    keys = {"k_conv": kconv} if kconv else None

    history: List[Dict[str, Any]] = []
    for t in range(n_turns):
        history.append({"role": "user", "content": f"user turn {t}", "arrival": "trigger"})
        tc_list: List[Dict[str, Any]] = [{
            "id": f"tc-{t}",
            "type": "function",
            "function": {"name": "read_doc", "arguments": json.dumps({"idx": t})},
        }]
        if t == 2:
            tc_list.append({
                "id": f"tc-pkg-{t}",
                "type": "function",
                "function": {
                    "name": "open_tool_packages",
                    "arguments": json.dumps({"package_paths": ["/tools/demo"]}),
                },
            })
        history.append({"role": "assistant", "content": "", "tool_calls": tc_list})
        history.append({
            "role": "tool",
            "tool_call_id": f"tc-{t}",
            "content": f"tool output {t} " + ("payload " * 40),
        })
        history.append({"role": "assistant", "content": f"answer {t}"})

    token = crypto_context.set_active_kconv(kconv) if kconv else None
    try:
        save_merged_conversation(
            r,
            conv_key,
            {
                "id": cid,
                "user_id": uid,
                "title": "windowed-test",
                "encrypted": encrypted,
                "messages": history,
                "context_summaries": [],
            },
        )
        # Reload persisted messages with assigned _msg_id values.
        full = hybrid_store.load_merged_conversation(r, uid, cid)
        assert full is not None
        msgs = full["messages"]
        assert len(msgs) == 4 * n_turns

        cfg = compaction.ProjectionConfig()
        policy = compaction.CompactionPolicy(enabled=True, reserved_tail_messages=8)

        cp1_end = 4 * (n_turns // 2)
        cp2_end = 4 * (n_turns - tail_turns)

        init_state = stable.initial_state(
            cfg,
            policy,
            msgs[:cp1_end] if with_two_checkpoints else msgs[:cp2_end],
            None,
            format_metadata=format_message_metadata,
            identity_field="_msg_id",
        )

        if with_two_checkpoints:
            rec1 = CompactionRecord(
                id="cs-cp1",
                covers_exclusive_end=cp1_end,
                summary_text="Checkpoint 1 summary covering first half " + ("details " * 30),
                created_at=1.0,
            )
            st1 = stable.next_generation(
                cfg,
                policy,
                msgs[:cp2_end],
                init_state,
                rec1,
                format_metadata=format_message_metadata,
                target_tokens=80_000,
                fixed_overhead_tokens=100,
            )
            assert cp_data.compare_and_swap(uid, cid, None, st1, rec1)
            prev_state = st1
            prev_proj_id = st1["projection_id"]
            supersedes = rec1.id
        else:
            prev_state = init_state
            prev_proj_id = None
            supersedes = None

        rec_final = CompactionRecord(
            id="cs-final",
            covers_exclusive_end=cp2_end,
            summary_text="Final summary covering older turns " + ("context " * 30),
            supersedes=supersedes,
            created_at=2.0,
        )
        final_state = stable.next_generation(
            cfg,
            policy,
            msgs,
            prev_state,
            rec_final,
            format_metadata=format_message_metadata,
            target_tokens=80_000,
            fixed_overhead_tokens=100,
        )
        assert cp_data.compare_and_swap(uid, cid, prev_proj_id, final_state, rec_final)
    finally:
        if token is not None:
            crypto_context.clear_active_kconv(token)

    return {
        "r": r,
        "uid": uid,
        "cid": cid,
        "conv_key": conv_key,
        "kconv": kconv,
        "keys": keys,
        "tail_start": cp2_end,
        "cp1_end": cp1_end,
        "total": 4 * n_turns,
        "state": final_state,
        "record": rec_final,
    }


@pytest.fixture
def isolated_redis(request, monkeypatch):
    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    return r


def test_windowed_open_encrypted_event_loop_guard_and_wire_equivalence(isolated_redis, monkeypatch):
    env = _seed_summarized_conv(isolated_redis, encrypted=True, n_turns=80, tail_turns=5)
    uid, cid, keys, kconv = env["uid"], env["cid"], env["keys"], env["kconv"]
    tail_start, total = env["tail_start"], env["total"]

    db = FlopsDatabase(isolated_redis)
    rt = Runtime(database=db, session_class=FlopsSession)

    # Count decryptions during lightweight session open.
    decrypt_calls: List[str] = []
    real_decrypt = message_crypto.decrypt_message_for_use

    def _spy_decrypt(msg: Dict[str, Any], key: bytes) -> Dict[str, Any]:
        decrypt_calls.append(str(msg.get("_msg_id") or ""))
        return real_decrypt(msg, key)

    monkeypatch.setattr(message_crypto, "decrypt_message_for_use", _spy_decrypt)

    async def _run_in_loop() -> None:
        session = await rt.load_session(cid, owner_id=uid, keys=keys)
        assert isinstance(session, FlopsSession)
        ml = session.messages
        assert isinstance(ml, MessageList)
        assert ml.is_windowed is True
        assert len(ml) == total
        assert ml.window_start == tail_start
        assert ml.loaded_window_len == total - tail_start
        assert (tail_start - 1) in ml.point_cache_indices
        # Must decrypt ONLY active tail + boundary predecessor + reinject items/parents (never all 320!).
        assert len(decrypt_calls) <= (total - tail_start) + 16
        assert len(decrypt_calls) < total // 4

        # Standard Python sequence semantics: `in` must NOT treat str as _msg_id!
        tail_id = str(ml[-1]["_msg_id"])
        assert session.contains_message(tail_id) is True
        # Off-loop check: `in` compares full message dicts, never hijacked for _msg_id strings.
        assert (await asyncio.to_thread(lambda: tail_id in ml)) is False

        # Event-loop sync cache-miss guard: unloaded prefix slot MUST raise RuntimeError!
        assert not ml.is_loaded(0)
        with pytest.raises(RuntimeError, match="asyncio event loop"):
            _ = ml[0]

        # Loaded active tail and pre-fetched point cache work on the event loop with zero I/O!
        assert ml[-1]["role"] == "assistant"
        assert ml[tail_start - 1]["_msg_id"] is not None

        # Wire equivalence: context_policy.ensure + project on windowed MessageList == full list!
        token = crypto_context.set_active_kconv(kconv)
        try:
            decrypt_calls.clear()
            win_conv = {**session.meta, "messages": ml}
            await asyncio.to_thread(context_policy.ensure, uid, cid, win_conv, None, 100)
            win_proj = await asyncio.to_thread(
                context_policy.project,
                win_conv,
                fixed_overhead_tokens=100,
                format_metadata=format_message_metadata,
            )
            # Ensure + project on windowed session must NEVER decrypt the summarized prefix!
            assert len(decrypt_calls) <= (total - tail_start) + 16

            # Compare against fully materialized baseline list.
            full_conv = hybrid_store.load_merged_conversation(isolated_redis, uid, cid)
            assert full_conv is not None
            context_policy.ensure(uid, cid, full_conv, None, 100)
            full_proj = context_policy.project(
                full_conv,
                fixed_overhead_tokens=100,
                format_metadata=format_message_metadata,
            )
            assert win_proj.messages == full_proj.messages
            assert win_proj.tail_start == full_proj.tail_start
            assert win_proj.total_tokens == full_proj.total_tokens
            assert win_proj.reinject_tokens == full_proj.reinject_tokens
        finally:
            crypto_context.clear_active_kconv(token)

    asyncio.run(_run_in_loop())


def test_unstamped_v3_prefix_verifies_batched_zero_body_decrypt_then_o1(isolated_redis, monkeypatch):
    env = _seed_summarized_conv(isolated_redis, encrypted=True, n_turns=60, tail_turns=4)
    uid, cid, keys, kconv = env["uid"], env["cid"], env["keys"], env["kconv"]

    # Simulate a pre-upgrade v3 state by removing the sibling prefix proof key.
    conn = sqlite_mod.get_conn()
    row = conn.execute("SELECT meta_json FROM conversations WHERE id=?", (cid,)).fetchone()
    meta = json.loads(row["meta_json"])
    meta.pop(cp_data.PREFIX_PROOF_KEY, None)
    conn.execute("UPDATE conversations SET meta_json=? WHERE id=?", (json.dumps(meta), cid))
    conn.commit()
    assert cp_data.load_prefix_proof(uid, cid) is None

    db = FlopsDatabase(isolated_redis)
    rt = Runtime(database=db, session_class=FlopsSession)

    decrypt_calls: List[str] = []
    real_decrypt = message_crypto.decrypt_message_for_use
    monkeypatch.setattr(
        message_crypto,
        "decrypt_message_for_use",
        lambda msg, key: (decrypt_calls.append(str(msg.get("_msg_id") or "")), real_decrypt(msg, key))[1],
    )

    token = crypto_context.set_active_kconv(kconv)
    try:
        sess = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        assert isinstance(sess, FlopsSession)
        assert isinstance(sess.messages, MessageList)
        assert sess.messages.is_windowed is True
        decrypt_calls.clear()

        conv = {**sess.meta, "messages": sess.messages}
        context_policy.ensure(uid, cid, conv, None, 100)
        # Batched ID-only verification reads zero bodies and performs zero decryptions!
        assert len(decrypt_calls) == 0
        # Sibling proof is now stamped for subsequent O(1) runs!
        proof = cp_data.load_prefix_proof(uid, cid)
        assert proof is not None
        assert proof["tail_start"] == env["tail_start"]
        assert sess.messages.has_verified_prefix(env["tail_start"]) is True
    finally:
        crypto_context.clear_active_kconv(token)


def test_regenerate_before_summary_boundary_falls_back_to_verified_checkpoint(isolated_redis):
    env = _seed_summarized_conv(
        isolated_redis, encrypted=True, n_turns=60, tail_turns=4, with_two_checkpoints=True,
    )
    uid, cid, keys, kconv = env["uid"], env["cid"], env["keys"], env["kconv"]
    cp1_end = env["cp1_end"]
    db = FlopsDatabase(isolated_redis)
    rt = Runtime(database=db, session_class=FlopsSession)

    token = crypto_context.set_active_kconv(kconv)
    try:
        # Target an assistant reply strictly between cp1_end and cp2_end (inside final summary,
        # after cp1_end -> cp1 should survive as exact verified fallback checkpoint!).
        target_logical = cp1_end + 3  # answer of turn cp1_end//4
        target_row = db.load_messages(cid, owner_id=uid, keys=keys, start=target_logical, limit=1)[0]
        target_id = str(target_row["_msg_id"])

        sess = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        assert isinstance(sess, FlopsSession)
        assert isinstance(sess.messages, MessageList)
        assert sess.messages.is_windowed is True

        # Rewind before the final summary boundary (needs consent because user turns are dropped).
        dropped = sess.rewind_to_reply(target_id, consent=True)
        assert dropped > 0
        assert len(sess.messages) == cp1_end + 1  # user turn retained

        # Replay opened tool packages (opened at turn 2 < cp1_end -> must still be ["/tools/demo"]).
        assert sess.replay_opened_tool_packages() == ["/tools/demo"]

        # Persist rewound history via session_ops -> FlopsDatabase O(k) path (not full save!).
        sess.meta["messages"] = sess.messages
        session_ops.persist_rewound_history(
            sess,
            sess.meta,
            store=SimpleNamespace(save=lambda *a, **k: pytest.fail("store.save must not be called for bound session")),
            user_id=uid,
            conversation_id=cid,
            log=SimpleNamespace(info=lambda *a, **k: None),
            log_prefix=lambda: "",
            redis_client=isolated_redis,
        )

        # Ensure context_policy detects prefix_changed and falls back EXACTLY to cs-cp1!
        reloaded = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        assert isinstance(reloaded, FlopsSession)
        conv = {**reloaded.meta, "messages": reloaded.messages}
        context_policy.ensure(uid, cid, conv, None, 100)
        new_state = conv[stable.STATE_KEY]
        assert new_state["active_summary_id"] == "cs-cp1"
        assert new_state["tail_start"] == cp1_end
    finally:
        crypto_context.clear_active_kconv(token)


def test_session_ops_append_and_continue_strip_use_incremental_path(isolated_redis):
    env = _seed_summarized_conv(isolated_redis, encrypted=True, n_turns=30, tail_turns=4)
    uid, cid, keys, kconv = env["uid"], env["cid"], env["keys"], env["kconv"]
    db = FlopsDatabase(isolated_redis)
    rt = Runtime(database=db, session_class=FlopsSession)

    token = crypto_context.set_active_kconv(kconv)
    try:
        sess = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        assert isinstance(sess, FlopsSession)
        assert isinstance(sess.messages, MessageList)
        assert sess.messages.is_windowed is True
        sess.meta["messages"] = sess.messages

        req = SimpleNamespace(
            message="new follow-up question",
            attachments=[],
            refs=[],
            active_device_id="dev-1",
            origin_device_id="dev-1",
            continue_agent=False,
            regenerate=False,
            body={},
        )
        fail_store = SimpleNamespace(
            save=lambda *a, **k: pytest.fail("bound append_user_message must not call store.save")
        )
        q = session_ops.append_user_message(
            req,
            session=sess,
            meta=sess.meta,
            store=fail_store,
            redis_client=isolated_redis,
            conv_key=env["conv_key"],
            user_id=uid,
            conversation_id=cid,
            log=SimpleNamespace(info=lambda *a, **k: None),
            log_prefix=lambda: "",
        )
        assert q.content == "new follow-up question"
        assert len(sess.messages) == env["total"] + 1
        assert db.count_messages(cid, owner_id=uid) == env["total"] + 1
        assert sess.messages.has_pending_changes is False

        # Append an interrupted assistant stub and verify maybe_convert_continue_to_regenerate
        # strips only the tail without copying 100% history or calling store.save.
        sess.append({"role": "assistant", "content": "partial...\n\n[用户手动打断回复]"})
        db.synchronize_session(sess)
        cont_req = SimpleNamespace(continue_agent=True, regenerate=False, body={})
        session_ops.maybe_convert_continue_to_regenerate(
            cont_req,
            session=sess,
            meta=sess.meta,
            store=fail_store,
            redis_client=isolated_redis,
            conv_key=env["conv_key"],
            user_id=uid,
            conversation_id=cid,
            log=SimpleNamespace(info=lambda *a, **k: None),
            log_prefix=lambda: "",
        )
        assert cont_req.regenerate is False
        assert sess.messages[-1]["content"] == "partial..."
        assert db.load_tail(cid, 1, owner_id=uid, keys=keys)[0]["content"] == "partial..."
    finally:
        crypto_context.clear_active_kconv(token)


def test_windowed_write_concurrency_nested_mutation_and_bounded_db_apis(isolated_redis):
    env = _seed_summarized_conv(isolated_redis, encrypted=True, n_turns=30, tail_turns=4)
    uid, cid, keys, kconv = env["uid"], env["cid"], env["keys"], env["kconv"]
    db = FlopsDatabase(isolated_redis)
    rt = Runtime(database=db, session_class=FlopsSession)

    token = crypto_context.set_active_kconv(kconv)
    try:
        # 1. Bounded DB read APIs
        sliced = db.load_messages(cid, owner_id=uid, keys=keys, start=100, limit=5)
        assert len(sliced) == 5
        assert sliced[0]["content"] == "user turn 25"
        tail3 = db.load_tail(cid, 3, owner_id=uid, keys=keys)
        assert len(tail3) == 3
        assert tail3[-1]["content"] == "answer 29"
        one = db.load_message(cid, str(sliced[0]["_msg_id"]), owner_id=uid, keys=keys)
        assert one is not None and one["content"] == "user turn 25"
        batched = [m for b in db.iter_messages(cid, owner_id=uid, keys=keys, start=20, end=35, batch_size=6) for m in b]
        assert len(batched) == 15

        # 2. Nested in-place mutation + concurrent task_event merge on windowed MessageList
        sess_a = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        sess_b = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        assert isinstance(sess_a, FlopsSession) and isinstance(sess_b, FlopsSession)
        assert isinstance(sess_a.messages, MessageList) and sess_a.messages.is_windowed

        # Concurrent writer B appends a task_event.
        te_msg = {
            "_msg_id": "task-event-win-1",
            "role": "user",
            "content": "bg done",
            "isMeta": True,
            "kind": "task_event",
            "task_event": {"task_id": "t-win-1", "status": "completed"},
        }
        sess_b.append(te_msg)
        db.synchronize_session(sess_b)

        # Writer A mutates nested metadata on the last message AND appends a new assistant turn.
        sess_a.messages[-1]["metadata"]["nested_flag"] = "kept"
        sess_a.append({"role": "user", "content": "after bg", "arrival": "trigger"})
        db.synchronize_session(sess_a)

        # Both the unseen task_event, the nested mutation, and the new turn must persist cleanly!
        tail_after = db.load_tail(cid, 3, owner_id=uid, keys=keys)
        assert tail_after[0]["metadata"]["nested_flag"] == "kept"
        assert tail_after[1]["_msg_id"] == "task-event-win-1"
        assert tail_after[2]["content"] == "after bg"

        # 3. Session intent queries on windowed session
        reopened = rt.load_session_sync(cid, owner_id=uid, keys=keys)
        assert isinstance(reopened, FlopsSession)
        assert reopened.has_any_tool_activity() is True
        assert reopened.has_tool_call("tc-0") is True
        assert reopened.has_tool_result("tc-0") is True
        assert reopened.has_protected_history() is False
        assert reopened.locate_task_event("t-win-1") == "task-event-win-1"
        assert reopened.get_message(str(sliced[0]["_msg_id"]))["content"] == "user turn 25"
    finally:
        crypto_context.clear_active_kconv(token)
