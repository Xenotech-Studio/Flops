"""Unit & integration tests for:
1. Cross-conversation AGY superseded handover notification (once, privacy-safe,
   non-completion, reliable wake, race/idempotency/restart/permission isolation).
2. `subagent_view._format_round` bounded fair allocation preserving tool names,
   explicit truncation markers, and priority final assistant reply.
3. `upsert_subagent_session` stale terminal field cleanup on new turn start +
   preserving AGY `unknown` receipt status without misclassifying as `failed`.

Uses only root `conftest.py`'s isolated temporary SQLite/Redis environment.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from redis import Redis

from agent.conversation_system import conversation_grants as grants
from agent.conversation_system import conversation_refs as refs
from agent.conversation_system import store, task_events
from agent.conversation_system.data import conversation as conv_data
from agent.conversation_system.data import message as msg_data
from agent.conversation_system.message_crypto import (
    decrypt_message_for_use,
    encrypt_message_for_storage,
)
from agent.conversation_system.subagent_view import ConversationView
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from agent.tools.direct_subagent import extract_previous_turn_direct_subagent_target
from agent.tools.subagent.api import (
    is_agy_superseded_task_finish,
    is_agy_unknown_outcome,
    is_cross_conversation_agy_supersede,
)
from infra import redis_clients


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mk_conv(r: Redis, uid: str, *, key: bytes | None = None, title: str = "测试对话") -> str:
    cid = f"test-agy-{uuid.uuid4().hex}"
    row: dict[str, Any] = {
        "id": cid,
        "user_id": uid,
        "title": "加密对话" if key is not None else title,
        "encrypted": key is not None,
        "meta": {},
    }
    if key is not None:
        row["title_ciphertext"] = grants.encrypt_value(title, key)
    conv_data.save_conversation(row)
    r.set(f"conversation:{uid}:{cid}", json.dumps(row, ensure_ascii=False))
    return cid


# ---------------------------------------------------------------------------
# 1. Cross-conversation AGY supersede handover, races, idempotency & privacy
# ---------------------------------------------------------------------------

def test_cross_conversation_agy_supersede_notifies_once_without_leaking_peer_info(monkeypatch):
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-agy-handoff-{uuid.uuid4().hex}"
        key_a = b"A" * 32
        key_b = b"B" * 32
        conv_a = _mk_conv(r, uid, key=key_a, title="原发起加密对话A")
        conv_b = _mk_conv(r, uid, key=key_b, title="接管私密对话B-绝不能泄露")
        sid = f"agy-sess-{uuid.uuid4().hex[:12]}"
        dev = "dev_test_agy_1"
        t1 = f"t1-{uuid.uuid4().hex[:10]}"
        t2 = f"t2-{uuid.uuid4().hex[:10]}"

        assoc_t1 = {
            "task_id": t1,
            "session_id": sid,
            "kind": "agy",
            "track": "notify",
            "wake_on_done": True,
            "spawner_encrypted": True,
            "spawner_conversation_id": conv_a,
            "device_id": dev,
            "agy_control": True,
            "turn_sequence": 1,
        }
        assoc_t2 = {
            "task_id": t2,
            "session_id": sid,
            "kind": "agy",
            "track": "notify",
            "wake_on_done": True,
            "spawner_encrypted": True,
            "spawner_conversation_id": conv_b,
            "device_id": dev,
            "agy_control": True,
            "turn_sequence": 2,
            "prompt_preview": "绝密提示词-不能出现在A中",
        }
        store.set_subagent_task_assoc(r, uid, t1, assoc_t1)
        store.set_subagent_task_assoc(r, uid, t2, assoc_t2)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy",
            "track": "notify",
            "spawner_conversation_id": conv_b,
            "spawner_encrypted": True,
            "device_id": dev,
            "status": "running",
            "agy_control": True,
            "turn_sequence": 2,
            "task_id": t2,
        })

        wakes: list[tuple[str, str, str]] = []

        async def fake_wake(user_id, spawner_cid, *, stash_handle, k_conv_wire=None, k_agent_wire=None):
            wakes.append((user_id, spawner_cid, stash_handle))

        monkeypatch.setattr(server, "_wake_spawner_for_subagent", fake_wake)

        data_t1 = {
            "status": "exited",
            "exit_code": 0,
            "kind": "subagent",
            "subagent_kind": "agy",
            "session_id": sid,
            "turn_sequence": 1,
            "superseded": True,
            "execution_status": "superseded",
            "superseded_by_task_id": t2,
            "superseded_by_sequence": 2,
        }

        await server._subagent_cli_task_finished_with_models(uid, t1, assoc_t1, data_t1)
        await server._subagent_cli_task_finished_with_models(uid, t1, assoc_t1, data_t1)

        assert wakes == [(uid, conv_a, t1)]
        pending_a = store.drain_pending_task_events(r, uid, conv_a, consume=False)
        assert len(pending_a) == 1
        ev = pending_a[0]
        assert ev["kind"] == "subagent_handoff"
        assert ev["status"] == "superseded"
        assert ev["execution_status"] == "superseded"
        assert ev["superseded"] is True
        assert ev["handoff_reason"] == "continued_by_other_conversation"
        nid = str(ev["notification_id"])
        assert nid.startswith("subagent-handoff:")
        assert ev.get("encrypted_content_only") is True
        assert "agent_ok" not in ev
        assert "exit_code" not in ev
        serialized_ev = json.dumps(ev, ensure_ascii=False)
        for forbidden in (conv_b, t2, "接管私密对话B", "绝密提示词"):
            assert forbidden not in serialized_ev

        sess = store.get_subagent_session(r, uid, sid)
        assert sess is not None
        assert sess["task_id"] == t2
        assert sess["spawner_conversation_id"] == conv_b
        assert sess["status"] == "running"

        tok = set_active_kconv(key_a)
        try:
            msgs: list[dict[str, Any]] = []
            meta = json.loads(r.get(f"conversation:{uid}:{conv_a}"))
            task_events.drain_task_events_at_chat_entry(
                user_id=uid,
                conversation_id=conv_a,
                messages=msgs,
                meta=meta,
                store=None,
                resume_user_interaction=False,
                background_trigger=True,
                log_prefix=lambda: "",
            )
            assert len(msgs) == 1
            assert msgs[0]["_msg_id"] == f"task-event-{nid}"
            assert "已由其他对话续接" in msgs[0]["content"]
            assert "后续结果将发往新对话" in msgs[0]["content"]
            assert "不代表任务已完成" in msgs[0]["content"]
            for forbidden in (conv_b, t2, "接管私密对话B", "绝密提示词"):
                assert forbidden not in msgs[0]["content"]
            task_events.acknowledge_persisted_task_events(r, uid, conv_a, {msgs[0]["_msg_id"]})
            assert store.drain_pending_task_events(r, uid, conv_a, consume=False) == []
        finally:
            clear_active_kconv(tok)

        stored_row = msg_data.get_message(conv_a, f"task-event-{nid}")
        assert stored_row is not None
        assert stored_row.get("content") is None
        assert stored_row.get("content_ciphertext")
        assert stored_row["task_event"]["kind"] == "subagent_handoff"
        assert stored_row["task_event"]["encrypted_content_only"] is True
        decrypted_ok = decrypt_message_for_use(stored_row, key_a)
        assert "已由其他对话续接" in decrypted_ok["content"]
        target_res = extract_previous_turn_direct_subagent_target([decrypted_ok], "agy")
        assert target_res["ok"] is False

        data_t2 = {
            "status": "exited",
            "exit_code": 0,
            "kind": "subagent",
            "subagent_kind": "agy",
            "session_id": sid,
            "turn_sequence": 2,
            "execution_status": "completed",
            "agent_ok": True,
            "result_text": "新对话回合的真实结论",
        }
        await server._subagent_cli_task_finished_with_models(uid, t2, assoc_t2, data_t2)
        assert wakes == [(uid, conv_a, t1), (uid, conv_b, t2)]
        pending_b = store.drain_pending_task_events(r, uid, conv_b, consume=False)
        assert len(pending_b) == 1
        assert pending_b[0]["kind"] == "subagent_done"
        assert pending_b[0]["task_id"] == t2
        assert store.drain_pending_task_events(r, uid, conv_a, consume=False) == []

    asyncio.run(_run())


def test_same_conv_append_stays_silent_and_shared_revocation_blocks_wake(monkeypatch):
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-agy-same-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="同对话追加")
        conv_b = _mk_conv(r, uid, title="共享撤权接管方")
        sid = f"agy-same-{uuid.uuid4().hex[:10]}"
        t1, t2, t3 = "t1-same", "t2-same", "t3-cross"

        assoc_t1 = {"task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
                    "spawner_conversation_id": conv_a, "device_id": "dev1", "turn_sequence": 1}
        assoc_t2 = {"task_id": t2, "session_id": sid, "kind": "agy", "track": "notify",
                    "spawner_conversation_id": conv_a, "device_id": "dev1", "turn_sequence": 2}
        assoc_t3 = {"task_id": t3, "session_id": sid, "kind": "agy", "track": "none",
                    "spawner_conversation_id": conv_b, "device_id": "dev1", "turn_sequence": 3}
        for tid, a in ((t1, assoc_t1), (t2, assoc_t2), (t3, assoc_t3)):
            store.set_subagent_task_assoc(r, uid, tid, a)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": "dev1", "status": "running", "agy_control": True,
            "turn_sequence": 2, "task_id": t2,
        })

        wakes: list[str] = []
        monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock(side_effect=lambda u, c, **kw: wakes.append(c)))

        await server._subagent_cli_task_finished_with_models(uid, t1, assoc_t1, {
            "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid,
            "turn_sequence": 1, "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t2, "superseded_by_sequence": 2,
        })
        assert wakes == []
        assert store.drain_pending_task_events(r, uid, conv_a, consume=False) == []

        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "none", "spawner_conversation_id": conv_b,
            "device_id": "dev1", "status": "running", "agy_control": True,
            "turn_sequence": 3, "task_id": t3,
        })
        await server._subagent_cli_task_finished_with_models(
            uid, t2, assoc_t2,
            {
                "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid,
                "turn_sequence": 2, "superseded": True, "execution_status": "superseded",
                "superseded_by_task_id": t3, "superseded_by_sequence": 3,
            },
            can_wake=lambda: False,
        )
        assert wakes == []
        pending_a = store.drain_pending_task_events(r, uid, conv_a, consume=False)
        assert len(pending_a) == 1 and pending_a[0]["kind"] == "subagent_handoff"

        await server._subagent_cli_task_finished_with_models(uid, t3, assoc_t3, {
            "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid,
            "turn_sequence": 3, "execution_status": "completed", "agent_ok": True, "result_text": "done",
        })
        assert wakes == []
        assert store.drain_pending_task_events(r, uid, conv_b, consume=False) == []

    asyncio.run(_run())


def test_races_fast_handoff_hint_and_completion_before_takeover(monkeypatch):
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-agy-races-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="Race A")
        conv_b = _mk_conv(r, uid, title="Race B")
        wakes: list[tuple[str, str]] = []
        monkeypatch.setattr(
            server, "_wake_spawner_for_subagent",
            AsyncMock(side_effect=lambda u, c, **kw: wakes.append((c, kw["stash_handle"]))),
        )

        # Race 1: task_finished(T1) arrives BEFORE dispatch(T2) updates session_rec AND without superseded_by_task_id
        sid1 = f"agy-race1-{uuid.uuid4().hex[:8]}"
        t1, t2 = "race1-t1", "race1-t2"
        assoc1 = {"task_id": t1, "session_id": sid1, "kind": "agy", "track": "notify",
                  "spawner_conversation_id": conv_a, "device_id": "dev1", "turn_sequence": 1}
        store.set_subagent_task_assoc(r, uid, t1, assoc1)
        store.upsert_subagent_session(r, uid, sid1, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": "dev1", "status": "running", "agy_control": True, "turn_sequence": 1, "task_id": t1,
        })
        r.set(server._agy_handoff_hint_key(uid, t1), json.dumps({"new_task_id": t2, "new_spawner": conv_b}), ex=600)

        await server._subagent_cli_task_finished_with_models(uid, t1, assoc1, {
            "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid1,
            "turn_sequence": 1, "superseded": True, "execution_status": "superseded",
        })
        assert (conv_a, t1) in wakes
        ev1 = store.drain_pending_task_events(r, uid, conv_a, consume=True)
        assert len(ev1) == 1 and ev1[0]["kind"] == "subagent_handoff"
        assert r.get(server._agy_handoff_hint_key(uid, t1)) is None

        # Race 2: T1 genuinely COMPLETED before T2 started, but T2 updated session_rec first!
        sid2 = f"agy-race2-{uuid.uuid4().hex[:8]}"
        t3, t4 = "race2-t3", "race2-t4"
        assoc3 = {"task_id": t3, "session_id": sid2, "kind": "agy", "track": "notify",
                  "spawner_conversation_id": conv_a, "device_id": "dev1", "turn_sequence": 1}
        store.set_subagent_task_assoc(r, uid, t3, assoc3)
        store.upsert_subagent_session(r, uid, sid2, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": "dev1", "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": t4,
        })
        await server._subagent_cli_task_finished_with_models(uid, t3, assoc3, {
            "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid2,
            "turn_sequence": 1, "execution_status": "completed", "agent_ok": True,
            "result_text": "T3 真实完成的结论",
        })
        assert (conv_a, t3) in wakes
        ev2 = store.drain_pending_task_events(r, uid, conv_a, consume=True)
        assert len(ev2) == 1 and ev2[0]["kind"] == "subagent_done" and ev2[0]["summary"] == "T3 真实完成的结论"
        sess2 = store.get_subagent_session(r, uid, sid2)
        assert sess2 is not None and sess2["task_id"] == t4 and sess2["status"] == "running" and sess2["spawner_conversation_id"] == conv_b

        # Race 3: A -> B -> A reclaim
        assert is_cross_conversation_agy_supersede(
            "t1", conv_a,
            {"task_id": "t3", "spawner_conversation_id": conv_a, "turn_sequence": 3, "status": "running"},
            {"superseded": True, "superseded_by_sequence": 2},
            superseding_assoc={"spawner_conversation_id": conv_b},
        ) is False

        # Race 4: original task had track="none" -> cross-conv supersede does NOT notify or wake
        sid4 = f"agy-race4-{uuid.uuid4().hex[:8]}"
        t5, t6 = "race4-t5", "race4-t6"
        assoc5 = {"task_id": t5, "session_id": sid4, "kind": "agy", "track": "none",
                  "spawner_conversation_id": conv_a, "device_id": "dev1", "turn_sequence": 1}
        store.set_subagent_task_assoc(r, uid, t5, assoc5)
        store.set_subagent_task_assoc(r, uid, t6, {
            "task_id": t6, "session_id": sid4, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": "dev1", "turn_sequence": 2,
        })
        wakes_before = len(wakes)
        await server._subagent_cli_task_finished_with_models(uid, t5, assoc5, {
            "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid4,
            "turn_sequence": 1, "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t6, "superseded_by_sequence": 2,
        })
        assert len(wakes) == wakes_before
        assert store.drain_pending_task_events(r, uid, conv_a, consume=False) == []

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. subagent_view._format_round budget fairness, tool name & final reply
# ---------------------------------------------------------------------------

def test_subagent_view_preserves_tool_names_and_final_reply_after_huge_tool_result():
    # Exact structural reproduction of run e3fab806fd2a4591bb3b2dd85122acf6
    big_tool_result = "AGY_STATUS_CHUNK_" + ("x" * 15954)
    second_tool_result = "SECOND_SESSION_INFO_" + ("y" * 1254)
    final_reply = "AGY 会话 16b1f014 当前仍在运行，已完成 6 轮中的前 5 轮，正在执行第 6 轮改动。"

    msgs = [
        {"_msg_id": "u1", "role": "user", "content": "查一下状态"},
        {
            "_msg_id": "a1", "role": "assistant", "run_id": "run_e3", "content": "",
            "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "subagent_get_session", "arguments": '{"agent_type":"agy","session_id":"16b1f014-e775-4b69-b815-5c80ce1b4918"}'},
            }],
        },
        {"_msg_id": "t1", "role": "tool", "run_id": "run_e3", "tool_call_id": "call_1", "content": big_tool_result},
        {
            "_msg_id": "a2", "role": "assistant", "run_id": "run_e3", "content": "",
            "tool_calls": [{
                "id": "call_2", "type": "function",
                "function": {"name": "subagent_get_session", "arguments": '{"agent_type":"agy","session_id":"58c4ecfd-bf4e-4424-b9b2-c92b8c274ade"}'},
            }],
        },
        {"_msg_id": "t2", "role": "tool", "run_id": "run_e3", "tool_call_id": "call_2", "content": second_tool_result},
        {"_msg_id": "a3", "role": "assistant", "run_id": "run_e3", "content": final_reply},
    ]

    for mode in ("range", "full"):
        view = ConversationView(mode=mode, tail=1) if mode == "range" else ConversationView(mode=mode)
        out = view.render(msgs, lambda m: m)
        assert out["truncated"] is True
        block = out["blocks"][0]
        assert block["truncated"] is True
        rendered = block["messages"]
        assert len(rendered) == 6

        # 1) Opening user message intact
        assert rendered[0]["content"] == "查一下状态"
        # 2) Oversized first tool result explicitly marked truncated
        assert rendered[2]["content_truncated"] is True
        assert rendered[2]["content_chars"] == len(big_tool_result)
        assert rendered[2]["content"].startswith("AGY_STATUS_CHUNK_")
        # 3) Subsequent tool call NEVER loses tool name or arguments!
        assert rendered[3]["tool_calls"][0]["name"] == "subagent_get_session"
        assert "58c4ecfd" in rendered[3]["tool_calls"][0]["arguments"]
        # 4) Subsequent tool result is NOT silently blanked!
        assert rendered[4]["content"].startswith("SECOND_SESSION_INFO_")
        # 5) Final assistant reply is 100% preserved intact!
        assert rendered[5]["content"] == final_reply
        assert "content_truncated" not in rendered[5]


def test_subagent_view_extreme_round_over_40_msgs_never_emits_empty_tool_name_or_drops_final_reply():
    msgs: list[dict[str, Any]] = [{"_msg_id": "u0", "role": "user", "content": "开始大任务"}]
    for i in range(1, 22):
        msgs.append({
            "_msg_id": f"a{i}", "role": "assistant", "run_id": "r_big", "content": "",
            "tool_calls": [{"id": f"c{i}", "type": "function",
                            "function": {"name": f"tool_step_{i}", "arguments": json.dumps({"step": i, "pad": "p" * 200})}}],
        })
        msgs.append({
            "_msg_id": f"t{i}", "role": "tool", "run_id": "r_big", "tool_call_id": f"c{i}",
            "content": f"RESULT_{i}_" + ("z" * 400),
        })
    final_text = "最终汇总结论：全部 21 步均已完成。"
    msgs.append({"_msg_id": "a_final", "role": "assistant", "run_id": "r_big", "content": final_text})

    out = ConversationView(mode="range", tail=1).render(msgs, lambda m: m)
    block = out["blocks"][0]
    assert block["truncated"] is True
    assert block["omitted_messages"] == len(msgs) - 40
    rendered = block["messages"]
    assert rendered[-1]["_msg_id"] == "a_final"
    assert rendered[-1]["content"] == final_text
    for item in rendered:
        for tc in item.get("tool_calls") or []:
            assert tc["name"].startswith("tool_step_")
            assert tc["arguments"] != ""
        if item["role"] == "tool":
            assert item["content"] != ""


def test_subagent_view_encrypted_ref_isolation_and_projection(monkeypatch):
    conv_data.init_schema()
    msg_data.init_schema()
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)

    uid = f"test-ref-view-{uuid.uuid4().hex}"
    other_uid = f"test-ref-other-{uuid.uuid4().hex}"
    k_cur, k_tgt = b"C" * 32, b"T" * 32
    cur_cid = _mk_conv(r, uid, key=k_cur, title="当前对话")
    tgt_cid = _mk_conv(r, uid, key=k_tgt, title="被引用加密对话")
    grants.persist_grants(r, uid, cur_cid, k_cur, {tgt_cid: k_tgt}, granularity={tgt_cid: "full"})

    rows = [
        {"_msg_id": "m0", "_msg_index": 0, "role": "user", "content": "查 AGY"},
        {"_msg_id": "m1", "_msg_index": 1, "role": "assistant", "run_id": "r1", "content": "",
         "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "subagent_get_session", "arguments": '{"session_id":"s1"}'}}]},
        {"_msg_id": "m2", "_msg_index": 2, "role": "tool", "run_id": "r1", "tool_call_id": "tc1", "content": "BIG_" + "a" * 8000},
        {"_msg_id": "m3", "_msg_index": 3, "role": "assistant", "run_id": "r1", "content": "",
         "tool_calls": [{"id": "tc2", "type": "function", "function": {"name": "subagent_get_session", "arguments": '{"session_id":"s2"}'}}]},
        {"_msg_id": "m4", "_msg_index": 4, "role": "tool", "run_id": "r1", "tool_call_id": "tc2", "content": "SMALL_OK"},
        {"_msg_id": "m5", "_msg_index": 5, "role": "assistant", "run_id": "r1", "content": "真实回复不被截空"},
    ]
    for row in rows:
        msg_data.save_message(encrypt_message_for_storage({"conversation_id": tgt_cid, "user_id": uid, **row}, k_tgt))

    # Authorized encrypted read via ConversationView
    view = ConversationView(mode="range", tail=1)
    res = refs.resolve_ref(
        r, uid, cur_cid, k_cur,
        {"kind": "conversation_full", "source": {"conversation_id": tgt_cid, "encrypted": True}},
        conversation_projection=view.render,
    )
    assert res["success"] is True
    rendered = res["blocks"][0]["messages"]
    assert rendered[3]["tool_calls"][0]["name"] == "subagent_get_session"
    assert rendered[4]["content"] == "SMALL_OK"
    assert rendered[5]["content"] == "真实回复不被截空"

    # Cross-owner isolation fails closed
    denied = refs.resolve_ref(
        r, other_uid, cur_cid, k_cur,
        {"kind": "conversation_full", "source": {"conversation_id": tgt_cid, "encrypted": True}},
        conversation_projection=view.render,
    )
    assert denied["success"] is False


# ---------------------------------------------------------------------------
# 3. Stale terminal field cleanup on new turn & unknown != failed
# ---------------------------------------------------------------------------

def test_upsert_subagent_session_clears_stale_terminal_fields_on_new_turn_and_guards_unknown():
    r = Redis(db=7, decode_responses=True)
    uid = f"test-stale-clear-{uuid.uuid4().hex}"
    sid = f"agy-stale-{uuid.uuid4().hex[:10]}"

    # Turn 1 completes with done + terminal fields
    store.upsert_subagent_session(r, uid, sid, {
        "kind": "agy",
        "track": "notify",
        "spawner_conversation_id": "conv-1",
        "device_id": "dev-1",
        "status": "done",
        "task_id": "t1",
        "turn_sequence": 1,
        "exit_code": 0,
        "execution_status": "completed",
        "result_state": "ok",
        "result_text_truncated": False,
        "result_text_total_chars": 7619,
        "result_summary": "old summary",
        "delivery": {"status": "accepted", "rpc_request_id": 5},
    })

    # Turn 2 starts running -> ALL stale terminal fields from Turn 1 MUST be cleared!
    updated = store.upsert_subagent_session(r, uid, sid, {
        "kind": "agy",
        "track": "notify",
        "spawner_conversation_id": "conv-2",
        "device_id": "dev-1",
        "status": "running",
        "task_id": "t2",
        "turn_sequence": 2,
        "execution_status": "running",
        "delivery": {"status": "accepted", "rpc_request_id": 9},
    })
    assert updated is not None
    assert updated["status"] == "running"
    assert updated["task_id"] == "t2"
    assert updated["execution_status"] == "running"
    assert updated["delivery"]["rpc_request_id"] == 9
    for cleared in ("exit_code", "result_state", "result_text_truncated", "result_text_total_chars", "result_summary"):
        assert cleared not in updated

    # Turn 2 ends with status="unknown" -> valid terminal status, NOT failed, and guarded against stale running overwrite!
    unk = store.upsert_subagent_session(r, uid, sid, {
        "status": "unknown",
        "task_id": "t2",
        "turn_sequence": 2,
        "execution_status": "unknown",
        "result_state": "receipt_unknown",
        "exit_code": 1,
    }, terminal_task_id="t2")
    assert unk is not None and unk["status"] == "unknown"
    # Strict decode accepts status="unknown"
    raw = r.get(store.subagent_session_key(uid, sid))
    decoded = store._decode_subagent_session(raw, raise_on_error=True)
    assert decoded is not None and decoded["status"] == "unknown"
    # Delayed launch reply for same task_id=t2 cannot regress status="unknown" back to "running"
    regressed = store.upsert_subagent_session(r, uid, sid, {
        "status": "running", "task_id": "t2", "turn_sequence": 2,
    })
    assert regressed is None
    assert store.get_subagent_session(r, uid, sid)["status"] == "unknown"

    # Turn 3 starts running -> clears Turn 2's unknown/receipt_unknown/exit_code!
    t3_rec = store.upsert_subagent_session(r, uid, sid, {
        "status": "running", "task_id": "t3", "turn_sequence": 3, "execution_status": "running",
    })
    assert t3_rec is not None and t3_rec["status"] == "running"
    assert "result_state" not in t3_rec and "exit_code" not in t3_rec


def test_agy_receipt_unknown_preserves_unknown_status_not_failed(monkeypatch):
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-agy-unk-{uuid.uuid4().hex}"
        conv = _mk_conv(r, uid, title="Unknown Test")
        sid = f"agy-unk-{uuid.uuid4().hex[:10]}"
        tid = f"t-unk-{uuid.uuid4().hex[:8]}"
        assoc = {
            "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv, "device_id": "dev-1", "turn_sequence": 1,
        }
        store.set_subagent_task_assoc(r, uid, tid, assoc)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv,
            "device_id": "dev-1", "status": "running", "agy_control": True,
            "turn_sequence": 1, "task_id": tid,
        })
        monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock())

        data = {
            "status": "exited",
            "exit_code": 1,
            "kind": "subagent",
            "subagent_kind": "agy",
            "session_id": sid,
            "turn_sequence": 1,
            "execution_status": "unknown",
            "result_state": "receipt_unknown",
            "agent_ok": False,
            "delivery": {"status": "unknown"},
            "terminal_error": {"code": "agy_delivery_unknown", "source": "agy_acp", "message": "unknown receipt"},
        }
        assert is_agy_unknown_outcome(data, kind="agy") is True
        assert is_agy_superseded_task_finish(tid, store.get_subagent_session(r, uid, sid), data, kind="agy") is False

        await server._subagent_cli_task_finished_with_models(uid, tid, assoc, data)

        saved_task = store.get_subagent_task_assoc(r, uid, tid)
        assert saved_task is not None
        assert saved_task["completion_status"] == "unknown"

        sess = store.get_subagent_session(r, uid, sid)
        assert sess is not None
        assert sess["status"] == "unknown"
        assert sess["execution_status"] == "unknown"
        assert sess["result_state"] == "receipt_unknown"

        events = store.drain_pending_task_events(r, uid, conv, consume=False)
        assert len(events) == 1
        ev = events[0]
        assert ev["kind"] == "subagent_done"
        assert ev["status"] == "unknown"
        assert ev["execution_status"] == "unknown"
        assert ev["result_state"] == "receipt_unknown"
        assert "agent_ok" not in ev

        msg = task_events.render_task_events_as_messages(events, arrival="trigger")[0]
        assert extract_previous_turn_direct_subagent_target([msg], "agy")["ok"] is False

    asyncio.run(_run())


def test_subagent_continue_pre_dispatch_hint_race_and_failure_cleanup(monkeypatch):
    """End-to-end `_execute_via_executor` for AGY cross-conversation `subagent_continue`:
    1) Pre-dispatch writes `subagent_handoff_hint` & `pre_dispatch` task assoc BEFORE network dispatch,
       so an ultra-fast `superseded` callback arriving *during* `dispatch` delivers `subagent_handoff`
       to Conv A immediately without leaking Conv B.
    2) If `dispatch` fails, pre-dispatch hint & temporary task assoc are cleanly rolled back.
    """
    async def _run():
        import time
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-agy-e2e-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A")
        conv_b = _mk_conv(r, uid, title="新对话B-私密标题")
        sid = f"agy-e2e-{uuid.uuid4().hex[:10]}"
        t1 = f"t1-e2e-{uuid.uuid4().hex[:8]}"
        dev = "dev_agy_e2e"

        from agent.tools.subagent.steering import AGY_CAPABILITY

        now_ts = int(time.time())
        exec_rec = {
            "device_id": dev,
            "online": True,
            "last_seen": now_ts,
            "heartbeat_at": now_ts,
            "capabilities": ["executor.agy.agent", AGY_CAPABILITY, "executor.subagent.title.v1"],
        }
        r.set(server._executor_record_key(uid, dev), json.dumps(exec_rec))
        monkeypatch.setattr(server, "_list_online_local_executors", lambda _u: [exec_rec])
        monkeypatch.setattr(server, "_executor_online_state", lambda _d: {"online": True})
        monkeypatch.setattr(server, "_resolve_executor_id", lambda _u, d: {"ok": True, "device_id": d})

        assoc_t1 = {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "agy_control": True, "turn_sequence": 1,
        }
        store.set_subagent_task_assoc(r, uid, t1, assoc_t1)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True,
            "turn_sequence": 1, "task_id": t1, "cwd": "/tmp/ws",
        })

        wakes: list[tuple[str, str]] = []
        monkeypatch.setattr(
            server, "_wake_spawner_for_subagent",
            AsyncMock(side_effect=lambda u, c, **kw: wakes.append((c, kw["stash_handle"]))),
        )

        seen_hints: list[str | None] = []
        seen_tids: list[str] = []
        dispatch_mode = {"fail": True}

        async def fake_send_run_tool(*, user_id, device_id, task_id, tool_name, arguments, **_kw):
            seen_tids.append(task_id)
            seen_hints.append(r.get(server._agy_handoff_hint_key(uid, t1)))
            if dispatch_mode["fail"]:
                return {"ok": False, "success": False, "error": "temporary executor error"}
            # Simulate executor firing superseded task_finished for T1 BEFORE dispatch RPC returns!
            await server._subagent_cli_task_finished_with_models(uid, t1, assoc_t1, {
                "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid,
                "turn_sequence": 1, "superseded": True, "execution_status": "superseded",
                "superseded_by_task_id": task_id, "superseded_by_sequence": 2,
            })
            return {
                "ok": True, "success": True, "background": True, "session_id": sid,
                "task_id": task_id, "agy_control": True, "turn_sequence": 2,
                "execution_status": "running", "delivery": {"status": "accepted"},
            }

        monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_send_run_tool)

        # 1) Failed dispatch cleans up hint and pre_dispatch task assoc
        res_fail = await server._execute_via_executor(
            None, function_name="subagent_continue",
            arguments={"agent_type": "agy", "session_id": sid, "prompt": "接管失败测试", "track": "notify", "device_id": dev},
            tool_domains=["/tools/subagent"], user_id=uid, conversation_id=conv_b, stream_sink=None, ctx=None,
        )
        assert res_fail.get("ok") is False
        assert seen_hints[0] is not None
        assert r.get(server._agy_handoff_hint_key(uid, t1)) is None
        assert store.get_subagent_task_assoc(r, uid, seen_tids[0]) is None
        assert wakes == []

        # 2) Successful dispatch where superseded callback fires BEFORE dispatch returns
        dispatch_mode["fail"] = False
        res_ok = await server._execute_via_executor(
            None, function_name="subagent_continue",
            arguments={"agent_type": "agy", "session_id": sid, "prompt": "接管成功测试", "track": "notify", "device_id": dev},
            tool_domains=["/tools/subagent"], user_id=uid, conversation_id=conv_b, stream_sink=None, ctx=None,
        )
        assert res_ok.get("ok") is True
        assert wakes == [(conv_a, t1)]
        pending_a = store.drain_pending_task_events(r, uid, conv_a, consume=False)
        assert len(pending_a) == 1 and pending_a[0]["kind"] == "subagent_handoff"
        assert conv_b not in json.dumps(pending_a[0], ensure_ascii=False)
        sess = store.get_subagent_session(r, uid, sid)
        assert sess is not None and sess["spawner_conversation_id"] == conv_b and sess["status"] == "running"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Adversarial regressions (P0 #1/#2, P1 #3/#4/#5, P2 #7/#8) & formal chains
# ---------------------------------------------------------------------------

def test_codex_and_claude_force_busy_gates_preserved(monkeypatch):
    """P0 #1 regression: force=True MUST NOT bypass Codex old-executor busy refusal or
    Claude legacy-busy flagging."""
    async def _run():
        import time
        import server
        from agent.tools.subagent.steering import CLAUDE_CAPABILITY

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-p0-force-{uuid.uuid4().hex}"
        conv = _mk_conv(r, uid, title="Force Gate Conv")
        dev = "dev_force_gate"
        now_ts = int(time.time())

        # Case A: Old executor (no codex_control cap) + busy Codex + force=True -> MUST refuse
        exec_old = {
            "device_id": dev, "online": True, "last_seen": now_ts, "heartbeat_at": now_ts,
            "capabilities": ["executor.codex.agent"],
        }
        r.set(server._executor_record_key(uid, dev), json.dumps(exec_old))
        monkeypatch.setattr(server, "_list_online_local_executors", lambda _u: [exec_old])
        monkeypatch.setattr(server, "_executor_online_state", lambda _d: {"online": True})
        monkeypatch.setattr(server, "_resolve_executor_id", lambda _u, d: {"ok": True, "device_id": d})

        codex_sid = f"codex-busy-{uuid.uuid4().hex[:8]}"
        codex_tid = "codex-live-t1"
        store.upsert_subagent_session(r, uid, codex_sid, {
            "kind": "codex", "track": "notify", "spawner_conversation_id": conv,
            "device_id": dev, "status": "running", "task_id": codex_tid,
        })
        store.add_running_bg_task(r, uid, conv, codex_tid)

        dispatched: list[dict[str, Any]] = []

        async def fake_send(*, tool_name, arguments, **_kw):
            dispatched.append({"tool": tool_name, "args": dict(arguments)})
            return {"ok": True, "success": True, "background": True, "session_id": arguments.get("session_id")}

        monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_send)

        res_codex = await server._execute_via_executor(
            None, function_name="subagent_continue",
            arguments={"agent_type": "codex", "session_id": codex_sid, "prompt": "hi", "track": "notify", "force": True, "device_id": dev},
            tool_domains=["/tools/subagent"], user_id=uid, conversation_id=conv, stream_sink=None, ctx=None,
        )
        assert dispatched == []
        assert res_codex.get("ok") is False
        assert res_codex.get("error_code") == "executor_upgrade_required"

        # Case B: New executor (has CLAUDE_CAPABILITY) + legacy busy Claude (claude_control=False) + force=True
        # -> MUST set _legacy_exec_busy=True!
        exec_new = {
            "device_id": dev, "online": True, "last_seen": now_ts, "heartbeat_at": now_ts,
            "capabilities": ["executor.claude.agent", CLAUDE_CAPABILITY],
        }
        r.set(server._executor_record_key(uid, dev), json.dumps(exec_new))
        monkeypatch.setattr(server, "_list_online_local_executors", lambda _u: [exec_new])

        claude_sid = f"claude-busy-{uuid.uuid4().hex[:8]}"
        claude_tid = "claude-live-t1"
        store.upsert_subagent_session(r, uid, claude_sid, {
            "kind": "claude", "track": "notify", "spawner_conversation_id": conv,
            "device_id": dev, "status": "running", "task_id": claude_tid, "claude_control": False,
        })
        store.add_running_bg_task(r, uid, conv, claude_tid)

        await server._execute_via_executor(
            None, function_name="subagent_continue",
            arguments={"agent_type": "claude", "session_id": claude_sid, "prompt": "hi", "track": "notify", "force": True, "device_id": dev},
            tool_domains=["/tools/subagent"], user_id=uid, conversation_id=conv, stream_sink=None, ctx=None,
        )
        assert len(dispatched) == 1
        assert dispatched[0]["args"].get("_legacy_exec_busy") is True

    asyncio.run(_run())


def test_agy_subagent_start_fast_finish_preserves_session_id(monkeypatch):
    """P0 #2 regression: AGY subagent_start fast-finish arriving via `_receive_agy_task_finished`
    BEFORE `dispatch` returns MUST preserve non-empty `session_id` in event, session, and task assoc."""
    async def _run():
        import time
        import server
        from agent.tools.subagent.steering import AGY_CAPABILITY

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-p0-start-{uuid.uuid4().hex}"
        conv = _mk_conv(r, uid, title="Fast Start Conv")
        dev = "dev_agy_fast_start"
        sid = f"agy-new-{uuid.uuid4().hex[:10]}"
        now_ts = int(time.time())
        exec_rec = {
            "device_id": dev, "online": True, "last_seen": now_ts, "heartbeat_at": now_ts,
            "capabilities": ["executor.agy.agent", AGY_CAPABILITY, "executor.subagent.title.v1"],
        }
        r.set(server._executor_record_key(uid, dev), json.dumps(exec_rec))
        monkeypatch.setattr(server, "_list_online_local_executors", lambda _u: [exec_rec])
        monkeypatch.setattr(server, "_executor_online_state", lambda _d: {"online": True})
        monkeypatch.setattr(server, "_resolve_executor_id", lambda _u, d: {"ok": True, "device_id": d})
        monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())

        acks: list[dict[str, Any]] = []

        class FakeWS:
            async def send_json(self, payload: dict[str, Any]) -> None:
                acks.append(payload)

        dispatched_tid: list[str] = []

        async def fake_send(*, user_id, device_id, task_id, tool_name, arguments, **_kw):
            dispatched_tid.append(task_id)
            # Fast-finish arrives BEFORE dispatch RPC returns!
            await server._receive_agy_task_finished(FakeWS(), uid, dev, {
                "type": "task_finished",
                "task_id": task_id,
                "conversation_id": conv,
                "kind": "subagent",
                "subagent_kind": "agy",
                "subagent_track": "notify",
                "session_id": sid,
                "turn_sequence": 1,
                "status": "exited",
                "exit_code": 0,
                "execution_status": "completed",
                "agent_ok": True,
                "result_text": "快速完成结论",
            })
            return {
                "ok": True, "success": True, "background": True, "session_id": sid,
                "task_id": task_id, "agy_control": True, "turn_sequence": 1,
                "execution_status": "running", "delivery": {"status": "accepted"},
            }

        monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_send)

        res = await server._execute_via_executor(
            None, function_name="subagent_start",
            arguments={"agent_type": "agy", "title": "快完任务", "prompt": "马上做完", "track": "notify", "device_id": dev},
            tool_domains=["/tools/subagent"], user_id=uid, conversation_id=conv, stream_sink=None, ctx=None,
        )
        assert res.get("ok") is True
        events = store.drain_pending_task_events(r, uid, conv, consume=False)
        assert len(events) == 1
        assert events[0]["kind"] == "subagent_done"
        assert events[0]["session_id"] == sid
        sess = store.get_subagent_session(r, uid, sid)
        assert sess is not None and sess["status"] == "done" and sess["session_id"] == sid
        assoc = store.get_subagent_task_assoc(r, uid, dispatched_tid[0])
        assert assoc is not None and assoc["session_id"] == sid and assoc["completed"] is True
        assert acks == [{"type": "task_event_ack", "task_id": dispatched_tid[0], "event": "finished"}]

    asyncio.run(_run())


def test_multi_round_same_conv_then_cross_conv_handoff_dedups_to_one_and_allows_next_takeover(monkeypatch):
    """P1 #3 regression: A:T1 -> A:T2 -> B:T3 MUST deliver exactly 1 subagent_handoff & 1 wake to A
    (even when both T1 & T2 settle with superseded_by_task_id=T3), while a later A:T4 -> C:T5
    takeover delivers 1 fresh handoff notice."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-p1-multi-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A")
        conv_b = _mk_conv(r, uid, title="接管B-私密")
        conv_c = _mk_conv(r, uid, title="接管C-私密")
        sid = f"agy-multi-{uuid.uuid4().hex[:10]}"

        t1, t2, t3, t4, t5 = "m-t1", "m-t2", "m-t3", "m-t4", "m-t5"
        for tid, spawner, seq in ((t1, conv_a, 1), (t2, conv_a, 2), (t3, conv_b, 3), (t4, conv_a, 4), (t5, conv_c, 5)):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
                "spawner_conversation_id": spawner, "device_id": "dev1", "turn_sequence": seq,
            })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": "dev1", "status": "running", "agy_control": True,
            "turn_sequence": 3, "task_id": t3,
        })

        wakes: list[str] = []
        monkeypatch.setattr(
            server, "_wake_spawner_for_subagent",
            AsyncMock(side_effect=lambda u, c, **kw: wakes.append(c)),
        )

        # Both T1 and T2 settle with superseded_by_task_id=T3, superseded_by_sequence=3
        for tid, seq in ((t1, 1), (t2, 2)):
            await server._subagent_cli_task_finished_with_models(
                uid, tid, store.get_subagent_task_assoc(r, uid, tid) or {},
                {
                    "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid,
                    "turn_sequence": seq, "superseded": True, "execution_status": "superseded",
                    "superseded_by_task_id": t3, "superseded_by_sequence": 3,
                },
            )
        pending_a = store.drain_pending_task_events(r, uid, conv_a, consume=False)
        assert len(pending_a) == 1
        assert pending_a[0]["kind"] == "subagent_handoff"
        assert wakes == [conv_a]
        raw_ev = json.dumps(pending_a[0], ensure_ascii=False)
        assert conv_b not in raw_ev and t3 not in raw_ev

        # Later A reclaims T4, then C takes over T5 -> A MUST get 1 new handoff notice!
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_c,
            "device_id": "dev1", "status": "running", "agy_control": True,
            "turn_sequence": 5, "task_id": t5,
        })
        await server._subagent_cli_task_finished_with_models(
            uid, t4, store.get_subagent_task_assoc(r, uid, t4) or {},
            {
                "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid,
                "turn_sequence": 4, "superseded": True, "execution_status": "superseded",
                "superseded_by_task_id": t5, "superseded_by_sequence": 5,
            },
        )
        pending_a_after = store.drain_pending_task_events(r, uid, conv_a, consume=False)
        assert len(pending_a_after) == 2
        assert pending_a_after[0]["notification_id"] != pending_a_after[1]["notification_id"]
        assert wakes == [conv_a, conv_a]
        assert conv_c not in json.dumps(pending_a_after[1], ensure_ascii=False)

    asyncio.run(_run())


def test_agy_fast_unknown_not_corrupted_by_launch_reply_running(monkeypatch):
    """P1 #4 regression: async AGY fast-finish with status=unknown / execution_status=unknown
    MUST NOT have execution_status overwritten back to 'running' by the subsequent launch reply."""
    async def _run():
        import time
        import server
        from agent.tools.subagent.steering import AGY_CAPABILITY

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-p1-unk-{uuid.uuid4().hex}"
        conv = _mk_conv(r, uid, title="Fast Unknown Conv")
        dev = "dev_agy_fast_unk"
        sid = f"agy-fast-unk-{uuid.uuid4().hex[:10]}"
        now_ts = int(time.time())
        exec_rec = {
            "device_id": dev, "online": True, "last_seen": now_ts, "heartbeat_at": now_ts,
            "capabilities": ["executor.agy.agent", AGY_CAPABILITY, "executor.subagent.title.v1"],
        }
        r.set(server._executor_record_key(uid, dev), json.dumps(exec_rec))
        monkeypatch.setattr(server, "_list_online_local_executors", lambda _u: [exec_rec])
        monkeypatch.setattr(server, "_executor_online_state", lambda _d: {"online": True})
        monkeypatch.setattr(server, "_resolve_executor_id", lambda _u, d: {"ok": True, "device_id": d})
        monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())

        class FakeWS:
            async def send_json(self, _payload: dict[str, Any]) -> None:
                pass

        async def fake_send(*, user_id, device_id, task_id, tool_name, arguments, **_kw):
            await server._receive_agy_task_finished(FakeWS(), uid, dev, {
                "type": "task_finished",
                "task_id": task_id,
                "conversation_id": conv,
                "kind": "subagent",
                "subagent_kind": "agy",
                "subagent_track": "notify",
                "session_id": sid,
                "turn_sequence": 1,
                "status": "exited",
                "exit_code": 1,
                "execution_status": "unknown",
                "result_state": "receipt_unknown",
                "agent_ok": False,
                "delivery": {"status": "unknown"},
                "terminal_error": {"code": "agy_delivery_unknown", "message": "unknown"},
            })
            return {
                "ok": True, "success": True, "background": True, "session_id": sid,
                "task_id": task_id, "agy_control": True, "turn_sequence": 1,
                "execution_status": "running", "delivery": {"status": "accepted"},
            }

        monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_send)

        res = await server._execute_via_executor(
            None, function_name="subagent_start",
            arguments={"agent_type": "agy", "title": "快未知", "prompt": "测试", "track": "notify", "device_id": dev},
            tool_domains=["/tools/subagent"], user_id=uid, conversation_id=conv, stream_sink=None, ctx=None,
        )
        assert res.get("ok") is True
        sess = store.get_subagent_session(r, uid, sid)
        assert sess is not None
        assert sess["status"] == "unknown"
        assert sess["execution_status"] == "unknown"
        assert sess["result_state"] == "receipt_unknown"
        assert sess.get("terminal_error", {}).get("code") == "agy_delivery_unknown"

    asyncio.run(_run())


def test_late_real_failure_not_misclassified_as_superseded(monkeypatch):
    """P1 #5 regression: a late genuine failure (model_not_found / user_interrupted) for T1
    arriving after B:T2 is running MUST deliver real subagent_done failure to A, NOT false
    subagent_handoff, and MUST NOT clobber B's running session."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-p1-latefail-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A")
        conv_b = _mk_conv(r, uid, title="新对话B")
        sid = f"agy-lf-{uuid.uuid4().hex[:10]}"
        t1, t2 = "lf-t1", "lf-t2"

        assoc_t1 = {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": "dev1", "turn_sequence": 1,
        }
        store.set_subagent_task_assoc(r, uid, t1, assoc_t1)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": "dev1", "status": "running", "agy_control": True,
            "turn_sequence": 2, "task_id": t2,
        })
        monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock())

        data_fail = {
            "status": "exited", "exit_code": 1, "subagent_kind": "agy", "session_id": sid,
            "turn_sequence": 1, "execution_status": "failed", "agent_ok": False,
            "terminal_error": {"code": "model_not_found", "message": "model xyz not available"},
        }
        await server._subagent_cli_task_finished_with_models(uid, t1, assoc_t1, data_fail)

        saved_t1 = store.get_subagent_task_assoc(r, uid, t1)
        assert saved_t1 is not None and saved_t1["completion_status"] == "failed"
        ev_a = store.drain_pending_task_events(r, uid, conv_a, consume=False)
        assert len(ev_a) == 1
        assert ev_a[0]["kind"] == "subagent_done"
        assert ev_a[0]["status"] == "failed"
        assert ev_a[0]["agent_ok"] is False
        # B's newer running session is completely untouched
        sess = store.get_subagent_session(r, uid, sid)
        assert sess is not None and sess["task_id"] == t2 and sess["status"] == "running" and sess["spawner_conversation_id"] == conv_b

    asyncio.run(_run())


def test_ws_executor_agy_durable_ack_enqueue_rollback_and_real_wake_chain(monkeypatch):
    """P2 #7/#8 + formal ws_executor -> _wake_spawner_for_subagent -> _maybe_spawn_background_run_for_task
    integration test (NO mocking of _subagent_cli_task_finished_with_models or _wake_spawner_for_subagent):
    1) Transient enqueue error rolls back notified key, withholds task_finished_dedup & ACK.
    2) Outbox replay commits once, emits inbox SSE (status='superseded', exit_code=None),
       runs real _wake_spawner_for_subagent (with real encrypted keystash) -> persists encrypted
       handoff card into SQLite AND triggers chat_stream with background_trigger=True + ambient K_conv,
       then sets task_finished_dedup & sends ACK.
    3) Duplicate replay after ACK sends ACK immediately with zero duplicate cards or wakes.
    4) Quiet mode (wake_on_done=False) persists handoff card to SQLite WITHOUT spawning chat_stream."""
    async def _run():
        import server
        from agent.crypto_system.crypto_context import get_active_kconv

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-ws-real-{uuid.uuid4().hex}"
        key_a = b"K" * 32
        conv_a = _mk_conv(r, uid, key=key_a, title="真实唤醒加密A")
        conv_b = _mk_conv(r, uid, title="接管对话B-隐私")
        conv_q = _mk_conv(r, uid, title="静默原对话Q")
        dev = "dev_ws_real"
        sid = f"agy-ws-{uuid.uuid4().hex[:10]}"
        t1, t2 = f"ws-t1-{uuid.uuid4().hex[:8]}", f"ws-t2-{uuid.uuid4().hex[:8]}"

        store.set_subagent_task_assoc(r, uid, t1, {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "wake_on_done": True, "spawner_encrypted": True,
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        store.set_subagent_task_assoc(r, uid, t2, {
            "task_id": t2, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 2,
        })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True,
            "turn_sequence": 2, "task_id": t2,
        })
        store.add_running_bg_task(r, uid, conv_a, t1)

        # Stash real K_conv via keystash for encrypted spawner Conv A
        tok = set_active_kconv(key_a)
        try:
            server._stash_spawner_keys_for_subagent(t1, spawner_conversation_id=conv_a)
        finally:
            clear_active_kconv(tok)

        inbox_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            server, "_inbox_sse_notify_executor_task",
            AsyncMock(side_effect=lambda *a, **kw: inbox_calls.append(dict(kw))),
        )
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())

        chat_spawns: list[dict[str, Any]] = []

        async def spy_chat_stream(*, conversation_id, request, user_id, **_kw):
            chat_spawns.append({
                "cid": conversation_id,
                "request": dict(request),
                "ambient_kconv_matches": get_active_kconv() == key_a,
            })

        monkeypatch.setattr(server, "chat_stream", spy_chat_stream)

        acks: list[dict[str, Any]] = []

        class FakeWS:
            async def send_json(self, payload: dict[str, Any]) -> None:
                acks.append(payload)

        ws = FakeWS()
        event_data = {
            "type": "task_finished",
            "task_id": t1,
            "conversation_id": conv_a,
            "kind": "subagent",
            "subagent_kind": "agy",
            "subagent_track": "notify",
            "session_id": sid,
            "turn_sequence": 1,
            "status": "exited",
            "exit_code": 0,
            "superseded": True,
            "execution_status": "superseded",
            "superseded_by_task_id": t2,
            "superseded_by_sequence": 2,
        }

        # 1) Transient enqueue failure -> rollback notified key, NO dedup, NO ACK
        real_push_once = server.push_pending_task_event_once
        fail_once = {"flag": True}

        def flaky_push_once(rc, u, c, payload):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("transient redis write failure")
            return real_push_once(rc, u, c, payload)

        monkeypatch.setattr(server, "push_pending_task_event_once", flaky_push_once)

        await server._receive_agy_task_finished(ws, uid, dev, dict(event_data))
        assert acks == []
        assert not r.exists(f"task_finished_dedup:{t1}")
        assert r.get(server._agy_handoff_state_key(uid, sid, conv_a)) is None
        assert chat_spawns == []

        # 2) Replay succeeds -> real wake + encrypted card persisted to SQLite + inbox SSE + dedup + ACK
        await server._receive_agy_task_finished(ws, uid, dev, dict(event_data))
        assert acks == [{"type": "task_event_ack", "task_id": t1, "event": "finished"}]
        assert r.exists(f"task_finished_dedup:{t1}")
        assert store.running_bg_task_ids_by_conversation(r, uid, [conv_a], logical=False).get(conv_a, []) == []
        assert any(c.get("status") == "superseded" and c.get("exit_code") is None for c in inbox_calls)
        assert len(chat_spawns) == 1
        assert chat_spawns[0]["cid"] == conv_a
        assert chat_spawns[0]["request"].get("background_trigger") is True
        assert chat_spawns[0]["request"].get("internal_key_reuse") is True
        assert chat_spawns[0]["ambient_kconv_matches"] is True

        # Verify encrypted handoff card was immediately persisted into SQLite by Path A
        persisted_msgs = msg_data.list_conv_messages(conv_a)
        assert len(persisted_msgs) == 1
        assert persisted_msgs[0].get("content") is None
        assert persisted_msgs[0].get("content_ciphertext")
        assert persisted_msgs[0]["task_event"]["kind"] == "subagent_handoff"
        dec = decrypt_message_for_use(persisted_msgs[0], key_a)
        assert "已由其他对话续接" in dec["content"]
        assert conv_b not in dec["content"] and t2 not in dec["content"]

        # 3) Duplicate replay after ACK -> sends ACK immediately, zero duplicate spawns/cards
        await server._receive_agy_task_finished(ws, uid, dev, dict(event_data))
        assert len(acks) == 2
        assert len(chat_spawns) == 1
        assert len(msg_data.list_conv_messages(conv_a)) == 1

        # 4) Quiet wake_on_done=False -> card persisted to SQLite, queue acked, NO chat_stream spawn!
        sid_q = f"agy-q-{uuid.uuid4().hex[:8]}"
        tq1, tq2 = f"q-t1-{uuid.uuid4().hex[:6]}", f"q-t2-{uuid.uuid4().hex[:6]}"
        store.set_subagent_task_assoc(r, uid, tq1, {
            "task_id": tq1, "session_id": sid_q, "kind": "agy", "track": "notify",
            "wake_on_done": False, "spawner_conversation_id": conv_q, "device_id": dev, "turn_sequence": 1,
        })
        store.set_subagent_task_assoc(r, uid, tq2, {
            "task_id": tq2, "session_id": sid_q, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 2,
        })
        store.upsert_subagent_session(r, uid, sid_q, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": tq2,
        })
        spawns_before_q = len(chat_spawns)
        await server._receive_agy_task_finished(ws, uid, dev, {
            "type": "task_finished", "task_id": tq1, "conversation_id": conv_q,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid_q, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": tq2, "superseded_by_sequence": 2,
            "subagent_wake_on_done": False,
        })
        assert len(chat_spawns) == spawns_before_q
        q_msgs = msg_data.list_conv_messages(conv_q)
        assert len(q_msgs) == 1
        assert q_msgs[0]["task_event"]["kind"] == "subagent_handoff"
        assert store.drain_pending_task_events(r, uid, conv_q, consume=False) == []

    asyncio.run(_run())


def test_subagent_get_session_flops_formal_entry_preserves_tool_names_and_final_reply(monkeypatch):
    """Formal tool entry point test: `_execute_flops_subagent(function_name='subagent_get_session')`
    must preserve tool names, explicit truncation markers, and full final assistant reply."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-flops-view-{uuid.uuid4().hex}"
        parent_cid = _mk_conv(r, uid, title="父对话")
        child_cid = _mk_conv(r, uid, title="子对话")
        final_reply = "正式入口验证：AGY 会话状态汇总完整保留。"

        rows = [
            {"_msg_id": "fm0", "_msg_index": 0, "role": "user", "content": "查状态"},
            {"_msg_id": "fm1", "_msg_index": 1, "role": "assistant", "run_id": "fr1", "content": "",
             "tool_calls": [{"id": "fc1", "type": "function",
                             "function": {"name": "subagent_get_session", "arguments": '{"session_id":"16b1f014"}'}}]},
            {"_msg_id": "fm2", "_msg_index": 2, "role": "tool", "run_id": "fr1", "tool_call_id": "fc1",
             "content": "HUGE_PAYLOAD_" + ("x" * 16000)},
            {"_msg_id": "fm3", "_msg_index": 3, "role": "assistant", "run_id": "fr1", "content": "",
             "tool_calls": [{"id": "fc2", "type": "function",
                             "function": {"name": "subagent_get_session", "arguments": '{"session_id":"58c4ecfd"}'}}]},
            {"_msg_id": "fm4", "_msg_index": 4, "role": "tool", "run_id": "fr1", "tool_call_id": "fc2",
             "content": "SECOND_RESULT_OK"},
            {"_msg_id": "fm5", "_msg_index": 5, "role": "assistant", "run_id": "fr1", "content": final_reply},
        ]
        for row in rows:
            msg_data.save_message({"conversation_id": child_cid, "user_id": uid, **row})

        res = await server._execute_flops_subagent(
            function_name="subagent_get_session",
            arguments={"agent_type": "flops", "session_id": child_cid, "mode": "range", "tail": 1},
            user_id=uid,
            conversation_id=parent_cid,
        )
        assert res.get("success") is True
        msgs = res["blocks"][0]["messages"]
        assert msgs[2]["content_truncated"] is True
        assert msgs[3]["tool_calls"][0]["name"] == "subagent_get_session"
        assert msgs[4]["content"] == "SECOND_RESULT_OK"
        assert msgs[5]["content"] == final_reply

    asyncio.run(_run())


def test_real_ws_executor_endpoint_agy_handoff_ack_and_wake(monkeypatch):
    """True end-to-end `/api/ws/executor` WebSocket route test:
    auth -> AGY `task_finished` (superseded cross-conv) -> `_receive_agy_task_finished` ->
    real `_wake_spawner_for_subagent` -> SQLite `subagent_handoff` card persistence +
    `chat_stream` wake -> `task_event_ack` returned over the live WebSocket."""
    from fastapi.testclient import TestClient
    import server

    conv_data.init_schema()
    msg_data.init_schema()
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server, "redis_client_user", r)
    server.app.state.redis_user = r

    uid = f"test-realws-{uuid.uuid4().hex}"
    dev = f"dev-realws-{uuid.uuid4().hex[:8]}"
    tok_str = f"tok-{uuid.uuid4().hex}"
    conv_a = _mk_conv(r, uid, title="WS原对话A")
    conv_b = _mk_conv(r, uid, title="WS接管对话B-机密")
    sid = f"agy-realws-{uuid.uuid4().hex[:8]}"
    t1, t2 = f"rws-t1-{uuid.uuid4().hex[:8]}", f"rws-t2-{uuid.uuid4().hex[:8]}"

    store.set_subagent_task_assoc(r, uid, t1, {
        "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
        "wake_on_done": True, "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
    })
    store.set_subagent_task_assoc(r, uid, t2, {
        "task_id": t2, "session_id": sid, "kind": "agy", "track": "notify",
        "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 2,
    })
    store.upsert_subagent_session(r, uid, sid, {
        "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
        "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": t2,
    })
    store.add_running_bg_task(r, uid, conv_a, t1)

    monkeypatch.setattr(server, "get_user_id_from_token", lambda t, _r: uid if t == tok_str else None)
    monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
    monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())

    chat_spawns: list[tuple[str, dict[str, Any]]] = []

    async def spy_chat_stream(*, conversation_id, request, user_id, **_kw):
        chat_spawns.append((conversation_id, dict(request)))

    monkeypatch.setattr(server, "chat_stream", spy_chat_stream)

    async def _asgi_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await server.app(scope, receive, send)

    with TestClient(_asgi_app) as client, client.websocket_connect("/api/ws/executor") as ws:
        ws.send_json({
            "type": "auth",
            "access_token": tok_str,
            "device_id": dev,
            "device_name": "RealWSTest",
            "core_version": "0.1.78",
            "capabilities": ["executor.agy.agent", "executor.agy.steer_at_safe_boundary.v1"],
        })
        auth_reply = ws.receive_json()
        assert auth_reply["type"] == "auth_ok"

        ws.send_json({
            "type": "task_finished",
            "task_id": t1,
            "conversation_id": conv_a,
            "kind": "subagent",
            "subagent_kind": "agy",
            "subagent_track": "notify",
            "session_id": sid,
            "turn_sequence": 1,
            "status": "exited",
            "exit_code": 0,
            "superseded": True,
            "execution_status": "superseded",
            "superseded_by_task_id": t2,
            "superseded_by_sequence": 2,
        })
        ack = ws.receive_json()
        assert ack == {"type": "task_event_ack", "task_id": t1, "event": "finished"}

    assert r.exists(f"task_finished_dedup:{t1}")
    assert store.running_bg_task_ids_by_conversation(r, uid, [conv_a], logical=False).get(conv_a, []) == []
    assert len(chat_spawns) == 1
    assert chat_spawns[0][0] == conv_a and chat_spawns[0][1].get("background_trigger") is True
    persisted = msg_data.list_conv_messages(conv_a)
    assert len(persisted) == 1
    assert persisted[0]["task_event"]["kind"] == "subagent_handoff"
    assert "已由其他对话续接" in str(persisted[0].get("content") or "")
    assert conv_b not in str(persisted[0].get("content") or "") and t2 not in str(persisted[0].get("content") or "")


# ---------------------------------------------------------------------------
# 5. Round-2 adversarial regressions (New Bugs #1-#5)
# ---------------------------------------------------------------------------

def test_round2_bug1_crash_after_claim_before_push_recovers_on_replay(monkeypatch):
    """New Bug #1 regression: if process crashes after claiming handoff_state (notified=False)
    and before push_pending_task_event_once commits, replay MUST still enqueue, persist, wake,
    and ACK (never skip push and silently ACK an empty queue)."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-r2-b1-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A")
        conv_b = _mk_conv(r, uid, title="接管B")
        sid = f"agy-r2b1-{uuid.uuid4().hex[:8]}"
        t1, t2 = "r2b1-t1", "r2b1-t2"
        dev = "dev_r2b1"

        store.set_subagent_task_assoc(r, uid, t1, {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        store.set_subagent_task_assoc(r, uid, t2, {
            "task_id": t2, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 2,
        })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": t2,
        })

        # Simulate crash right after claiming handoff_state (notified=False) before push_once ran!
        state_key = server._agy_handoff_state_key(uid, sid, conv_a)
        nid = server._agy_handoff_notification_id(sid, conv_a, t1)
        r.set(state_key, json.dumps({
            "owner_task_id": t1, "handoff_seq": 2, "notification_id": nid,
            "notified": False, "woken": False,
        }), ex=604800)

        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())
        spawns: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns.append(kw["conversation_id"])))

        acks: list[dict[str, Any]] = []

        class FakeWS:
            async def send_json(self, p: dict[str, Any]) -> None:
                acks.append(p)

        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t2, "superseded_by_sequence": 2,
        })
        assert acks == [{"type": "task_event_ack", "task_id": t1, "event": "finished"}]
        assert r.exists(f"task_finished_dedup:{t1}")
        assert spawns == [conv_a]
        msgs = msg_data.list_conv_messages(conv_a)
        assert len(msgs) == 1 and msgs[0]["task_event"]["kind"] == "subagent_handoff"

    asyncio.run(_run())


def test_round2_bug2_multi_b_append_or_c_takeover_notifies_a_strictly_once(monkeypatch):
    """New Bug #2 regression: A:T1 -> A:T2 -> B:T3 -> B:T4 (or C:T4) MUST emit strictly 1
    subagent_handoff card & 1 wake for A, while later A:T5 -> D:T6 emits 1 new card & wake."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-r2-b2-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A")
        conv_b = _mk_conv(r, uid, title="接管B")
        conv_c = _mk_conv(r, uid, title="接管C")
        sid = f"agy-r2b2-{uuid.uuid4().hex[:8]}"
        dev = "dev_r2b2"

        t1, t2, t3, t4, t5, t6 = "b2-t1", "b2-t2", "b2-t3", "b2-t4", "b2-t5", "b2-t6"
        for tid, spawner, seq in (
            (t1, conv_a, 1), (t2, conv_a, 2),
            (t3, conv_b, 3), (t4, conv_c, 4),
            (t5, conv_a, 5), (t6, conv_c, 6),
        ):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
                "spawner_conversation_id": spawner, "device_id": dev, "turn_sequence": seq,
            })

        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())
        spawns: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns.append(kw["conversation_id"])))

        class FakeWS:
            async def send_json(self, _p: dict[str, Any]) -> None:
                pass

        # T1 settles with superseded_by_task_id=T3 (seq 3)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 3, "task_id": t3,
        })
        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t3, "superseded_by_sequence": 3,
        })

        # Before T2 settles, C takes over T4 (seq 4), so T2 settles with superseded_by_task_id=T4 (seq 4)!
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_c,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 4, "task_id": t4,
        })
        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": t2, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 2, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t4, "superseded_by_sequence": 4,
        })
        assert len(msg_data.list_conv_messages(conv_a)) == 1
        assert spawns == [conv_a]

        # Later A genuinely reclaims at T5 (seq 5), then C takes over at T6 (seq 6) -> 1 new card & wake!
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_c,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 6, "task_id": t6,
        })
        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": t5, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 5, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t6, "superseded_by_sequence": 6,
        })
        assert len(msg_data.list_conv_messages(conv_a)) == 2
        assert spawns == [conv_a, conv_a]

    asyncio.run(_run())


def test_round2_bug3_hint_kept_until_wake_and_replay_keeps_stable_nid(monkeypatch):
    """New Bug #3 regression: if crash occurs after push_once and before wake/ACK while
    session_rec advances from T2 to T3 (and without superseded_by_task_id), hint_key is NOT
    prematurely deleted and replay keeps the exact same notification_id with zero duplicate cards."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-r2-b3-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A")
        conv_b = _mk_conv(r, uid, title="接管B")
        sid = f"agy-r2b3-{uuid.uuid4().hex[:8]}"
        t1, t2, t3 = "b3-t1", "b3-t2", "b3-t3"
        dev = "dev_r2b3"

        store.set_subagent_task_assoc(r, uid, t1, {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 1, "task_id": t1,
        })
        hint_key = server._agy_handoff_hint_key(uid, t1)
        r.set(hint_key, json.dumps({"new_task_id": t2, "new_spawner": conv_b}), ex=600)

        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())

        real_wake = server._wake_spawner_for_subagent
        crash_wake = {"once": True}
        spawns: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns.append(kw["conversation_id"])))

        async def flaky_wake(*a, **kw):
            if crash_wake["once"]:
                crash_wake["once"] = False
                raise RuntimeError("simulated crash before wake/ACK")
            return await real_wake(*a, **kw)

        monkeypatch.setattr(server, "_wake_spawner_for_subagent", flaky_wake)

        acks: list[dict[str, Any]] = []

        class FakeWS:
            async def send_json(self, p: dict[str, Any]) -> None:
                acks.append(p)

        evt = {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
        }
        await server._receive_agy_task_finished(FakeWS(), uid, dev, dict(evt))
        # Crashed before wake/ACK -> hint_key MUST still exist, NO dedup, NO ACK!
        assert r.get(hint_key) is not None
        assert acks == []
        assert not r.exists(f"task_finished_dedup:{t1}")

        # Now session_rec advances to T3 AND hint expires before replay!
        r.delete(hint_key)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 3, "task_id": t3,
        })

        # Replay completes wake with exact same notification_id -> 1 card, 1 spawn, ACKed!
        await server._receive_agy_task_finished(FakeWS(), uid, dev, dict(evt))
        assert acks == [{"type": "task_event_ack", "task_id": t1, "event": "finished"}]
        assert r.exists(f"task_finished_dedup:{t1}")
        assert len(msg_data.list_conv_messages(conv_a)) == 1
        assert len(store.drain_pending_task_events(r, uid, conv_a, consume=False)) == 1
        assert spawns == [conv_a]

    asyncio.run(_run())


def test_round2_bug4_real_ws_interleaved_task_started_leaves_zero_zombie(monkeypatch):
    """New Bug #4 regression on REAL `/api/ws/executor`: an interleaved/replayed `task_started`
    arriving while `_receive_agy_task_finished` is awaiting wake MUST NOT leave `running_bg_tasks`
    or device index zombies."""
    from fastapi.testclient import TestClient
    import server

    conv_data.init_schema()
    msg_data.init_schema()
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server, "redis_client_user", r)
    server.app.state.redis_user = r

    uid = f"test-r2-b4-{uuid.uuid4().hex}"
    dev = f"dev-r2b4-{uuid.uuid4().hex[:8]}"
    tok_str = f"tok-{uuid.uuid4().hex}"
    conv_a = _mk_conv(r, uid, title="WS僵尸防线A")
    sid = f"agy-r2b4-{uuid.uuid4().hex[:8]}"
    t1 = f"ws4-t1-{uuid.uuid4().hex[:6]}"

    store.set_subagent_task_assoc(r, uid, t1, {
        "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
        "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
    })
    store.add_running_bg_task(r, uid, conv_a, t1)
    store.add_running_bg_task_device_index(r, uid, dev, conv_a, t1)

    monkeypatch.setattr(server, "get_user_id_from_token", lambda t, _r: uid if t == tok_str else None)
    monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
    monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())
    monkeypatch.setattr(server, "chat_stream", AsyncMock())

    # Add a deliberate delay inside _wake_spawner_for_subagent so task_started arrives mid-finish!
    real_wake = server._wake_spawner_for_subagent

    async def slow_wake(*a, **kw):
        await asyncio.sleep(0.15)
        return await real_wake(*a, **kw)

    monkeypatch.setattr(server, "_wake_spawner_for_subagent", slow_wake)

    async def _asgi_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await server.app(scope, receive, send)

    acks: list[dict[str, Any]] = []
    with TestClient(_asgi_app) as client, client.websocket_connect("/api/ws/executor") as ws:
        ws.send_json({
            "type": "auth", "access_token": tok_str, "device_id": dev,
            "device_name": "ZombieGuardTest", "core_version": "0.1.78",
            "capabilities": ["executor.agy.agent", "executor.agy.steer_at_safe_boundary.v1"],
        })
        assert ws.receive_json()["type"] == "auth_ok"

        ws.send_json({
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "execution_status": "completed", "agent_ok": True, "result_text": "完成",
        })
        # Immediately interleave a replayed task_started while task_finished is awaiting slow_wake!
        ws.send_json({
            "type": "task_started", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "session_id": sid,
        })
        acks.append(ws.receive_json())
        acks.append(ws.receive_json())

    assert {a["event"] for a in acks} == {"started", "finished"}
    assert r.exists(f"task_finished_dedup:{t1}")
    assert store.running_bg_task_ids_by_conversation(r, uid, [conv_a], logical=False).get(conv_a, []) == []
    assert store.get_running_bg_tasks_for_device(r, uid, dev) == []


def test_round2_bug5_ordinary_agy_done_crash_replay_no_duplicate_wake(monkeypatch):
    """New Bug #5 regression: ordinary AGY subagent_done consumed into SQLite before process
    crashes prior to dedup/ACK MUST NOT re-enqueue or spawn a second chat_stream on replay."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-r2-b5-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="普通完成重放防双唤醒")
        sid = f"agy-r2b5-{uuid.uuid4().hex[:8]}"
        t1 = f"b5-t1-{uuid.uuid4().hex[:6]}"
        dev = "dev_r2b5"

        store.set_subagent_task_assoc(r, uid, t1, {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())

        spawns: list[str] = []

        async def spy_chat_stream(*, conversation_id, request, user_id, **_kw):
            spawns.append(conversation_id)
            # Simulate the real chat run consuming/acking the pending queue!
            store.drain_pending_task_events(r, uid, conversation_id, consume=True)

        monkeypatch.setattr(server, "chat_stream", spy_chat_stream)

        acks: list[dict[str, Any]] = []

        class CrashBeforeAckWS:
            def __init__(self) -> None:
                self.fail_once = True

            async def send_json(self, p: dict[str, Any]) -> None:
                if self.fail_once:
                    self.fail_once = False
                    raise RuntimeError("simulated crash before ACK")
                acks.append(p)

        ws = CrashBeforeAckWS()
        evt = {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "execution_status": "completed", "agent_ok": True, "result_text": "普通完成结论",
        }
        # Attempt 1: enqueues, persists SQLite card, spawns chat_stream (drains queue), crashes before dedup/ACK!
        await server._receive_agy_task_finished(ws, uid, dev, dict(evt))
        # Simulate crash having happened BEFORE dedup_key was written too
        r.delete(f"task_finished_dedup:{t1}")
        assert spawns == [conv_a]
        assert len(msg_data.list_conv_messages(conv_a)) == 1
        assert store.drain_pending_task_events(r, uid, conv_a, consume=False) == []

        # Attempt 2 (outbox replay): MUST NOT re-push to pending queue or spawn a 2nd chat_stream!
        await server._receive_agy_task_finished(ws, uid, dev, dict(evt))
        assert acks == [{"type": "task_event_ack", "task_id": t1, "event": "finished"}]
        assert spawns == [conv_a]
        assert len(msg_data.list_conv_messages(conv_a)) == 1
        assert store.drain_pending_task_events(r, uid, conv_a, consume=False) == []

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. Round-3 adversarial regressions (None seq A->B->A->B, true multiprocess,
#    fenced rollback, lease expiry recovery & slow-worker fencing/ACK)
# ---------------------------------------------------------------------------

def test_round3_bug1_none_handoff_seq_and_missing_turn_seq_abab_never_locks_out(monkeypatch):
    """R3-P1-1 regression:
    A) Cycle 1 settles via hint_key with handoff_seq=None -> A reclaims T3 -> B takes over T4 ->
       A MUST receive a 2nd handoff card & wake (not locked out for 7 days).
    B) Cycle 2 has turn_sequence=None -> A reclaims T5 (no turn_sequence) & appends brother T5b ->
       B takes over T6 -> A receives strictly 1 new handoff card & wake (brother T5b suppressed)."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-r3-b1-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="ABAB-A")
        conv_b = _mk_conv(r, uid, title="ABAB-B")
        sid = f"agy-r3b1-{uuid.uuid4().hex[:8]}"
        dev = "dev_r3b1"

        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())
        spawns: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns.append(kw["conversation_id"])))

        class FakeWS:
            async def send_json(self, _p: dict[str, Any]) -> None:
                pass

        # --- Subcase A: Cycle 1 settles via hint_key BEFORE T2 updates session_rec (handoff_seq=None) ---
        t1, t2, t3, t4 = "ab-t1", "ab-t2", "ab-t3", "ab-t4"
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 1, "task_id": t1,
        })
        store.set_subagent_task_assoc(r, uid, t1, {
            "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        r.set(server._agy_handoff_hint_key(uid, t1), json.dumps({"new_task_id": t2, "new_spawner": conv_b}), ex=600)

        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
        })
        assert len(msg_data.list_conv_messages(conv_a)) == 1
        assert spawns == [conv_a]

        # Now A reclaims T3 (even if B:T2 never updated session_rec OR updated it first!) -> B takes over T4
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 3, "task_id": t3,
        })
        store.set_subagent_task_assoc(r, uid, t3, {
            "task_id": t3, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 3,
        })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 4, "task_id": t4,
        })
        store.set_subagent_task_assoc(r, uid, t4, {
            "task_id": t4, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 4,
        })
        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": t3, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 3, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t4, "superseded_by_sequence": 4,
        })
        assert len(msg_data.list_conv_messages(conv_a)) == 2
        assert spawns == [conv_a, conv_a]

        # --- Subcase B: Cycle 3 has NO turn_sequence at all (None), plus same-cycle brother T5b ---
        t5, t5b, t6 = "ab-t5", "ab-t5b", "ab-t6"
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "task_id": t5,
        })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "task_id": t5b,
        })
        for tid in (t5, t5b):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
                "spawner_conversation_id": conv_a, "device_id": dev,
            })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "task_id": t6,
        })
        store.set_subagent_task_assoc(r, uid, t6, {
            "task_id": t6, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev,
        })
        for tid in (t5, t5b):
            await server._receive_agy_task_finished(FakeWS(), uid, dev, {
                "type": "task_finished", "task_id": tid, "conversation_id": conv_a,
                "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
                "session_id": sid, "status": "exited", "exit_code": 0,
                "superseded": True, "execution_status": "superseded",
                "superseded_by_task_id": t6,
            })
        assert len(msg_data.list_conv_messages(conv_a)) == 3
        assert spawns == [conv_a, conv_a, conv_a]

    asyncio.run(_run())


def test_round3_bug2a_true_multiprocess_concurrent_replay_single_wake_and_card():
    """R3-P1-2A TRUE MULTIPROCESS regression: two independent OS Python processes racing on the
    exact same AGY task_finished against the real shared Redis + SQLite MUST produce strictly
    1 SQLite card, 1 chat_stream wake, and 1 ACK (second process sees in_flight and defers)."""
    import os
    import subprocess
    import sys

    conv_data.init_schema()
    msg_data.init_schema()
    r = Redis(db=7, decode_responses=True)

    uid = f"test-r3-mp-{uuid.uuid4().hex}"
    conv_a = _mk_conv(r, uid, title="MP原对话A")
    conv_b = _mk_conv(r, uid, title="MP接管对话B")
    sid = f"agy-mp-{uuid.uuid4().hex[:8]}"
    t1, t2 = f"mp-t1-{uuid.uuid4().hex[:6]}", f"mp-t2-{uuid.uuid4().hex[:6]}"
    dev = "dev_mp"
    barrier_key = f"test_mp_barrier:{uuid.uuid4().hex}"
    spawn_counter_key = f"test_mp_spawns:{uuid.uuid4().hex}"
    ack_counter_key = f"test_mp_acks:{uuid.uuid4().hex}"

    store.set_subagent_task_assoc(r, uid, t1, {
        "task_id": t1, "session_id": sid, "kind": "agy", "track": "notify",
        "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
    })
    store.set_subagent_task_assoc(r, uid, t2, {
        "task_id": t2, "session_id": sid, "kind": "agy", "track": "notify",
        "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 2,
    })
    store.upsert_subagent_session(r, uid, sid, {
        "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
        "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": t2,
    })

    worker_code = """
import asyncio, json, os, sys, time
from pathlib import Path
from unittest.mock import AsyncMock

root = Path(os.environ["MP_TEST_ROOT"])
sys.path[:0] = [str(root), str(root / "backend")]

from redis import Redis
from infra import redis_clients
import server

async def main():
    cfg = json.loads(os.environ["MP_TEST_CFG"])
    r = Redis(db=7, decode_responses=True)
    redis_clients.redis_client_user = r
    server.redis_client_user = r
    server._inbox_sse_notify_executor_task = AsyncMock()
    server._inbox_sse_notify_conversation_history_changed = AsyncMock()

    async def spy_chat_stream(*, conversation_id, request, user_id, **_kw):
        r.incr(cfg["spawn_key"])
        # Hold the winning worker inside wake until the second OS process finishes its
        # concurrent attempt (or 2s fallback), deterministically exercising the live-lease window.
        r.set(cfg["winner_in_wake_key"], "1", ex=30)
        wait_end = time.time() + 2.0
        while not r.get(cfg["loser_done_key"]) and time.time() < wait_end:
            await asyncio.sleep(0.01)

    server.chat_stream = spy_chat_stream

    class FakeWS:
        async def send_json(self, payload):
            if payload.get("type") == "task_event_ack":
                r.incr(cfg["ack_key"])

    # Synchronize both OS processes to enter _receive_agy_task_finished simultaneously
    r.incr(cfg["barrier_key"])
    deadline = time.time() + 10.0
    while int(r.get(cfg["barrier_key"]) or 0) < 2 and time.time() < deadline:
        await asyncio.sleep(0.005)

    await server._receive_agy_task_finished(FakeWS(), cfg["uid"], cfg["dev"], cfg["evt"])
    if not r.get(cfg["winner_in_wake_key"]) or int(r.get(cfg["ack_key"]) or 0) == 0:
        r.set(cfg["loser_done_key"], "1", ex=30)

asyncio.run(main())
"""
    cfg = {
        "uid": uid, "dev": dev,
        "barrier_key": barrier_key,
        "spawn_key": spawn_counter_key,
        "ack_key": ack_counter_key,
        "winner_in_wake_key": f"test_mp_in_wake:{uuid.uuid4().hex}",
        "loser_done_key": f"test_mp_loser_done:{uuid.uuid4().hex}",
        "evt": {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t2, "superseded_by_sequence": 2,
        },
    }
    from pathlib import Path
    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "MP_TEST_CFG": json.dumps(cfg), "MP_TEST_ROOT": repo_root}
    p1 = subprocess.Popen([sys.executable, "-c", worker_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen([sys.executable, "-c", worker_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0, f"p1 failed: {out1}\n{err1}"
    assert p2.returncode == 0, f"p2 failed: {out2}\n{err2}"

    assert int(r.get(spawn_counter_key) or 0) == 1
    assert int(r.get(ack_counter_key) or 0) == 1
    assert len(msg_data.list_conv_messages(conv_a)) == 1
    assert r.exists(f"task_finished_dedup:{t1}")


def test_round3_bug2b_fenced_rollback_never_deletes_other_claim_and_blocks_brother_dup(monkeypatch):
    """R3-P1-2B regression: Worker 1's rollback (`delete_if_unnotified=True`) MUST be fenced by
    `claim_id` so it cannot delete Worker 2's active claim, preventing brother task `x2` from
    emitting a second subagent_handoff card."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)

        uid = f"test-r3-b2b-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="原对话A2B")
        conv_b = _mk_conv(r, uid, title="接管B2B")
        sid = f"agy-r3b2b-{uuid.uuid4().hex[:8]}"
        x1, x2, b1 = "r3-x1", "r3-x2", "r3-b1"
        dev = "dev_r3b2b"

        for tid, spawner, seq in ((x1, conv_a, 1), (x2, conv_a, 2), (b1, conv_b, 3)):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
                "spawner_conversation_id": spawner, "device_id": dev, "turn_sequence": seq,
            })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 3, "task_id": b1,
        })

        state_key = server._agy_handoff_state_key(uid, sid, conv_a)
        nid = server._agy_handoff_notification_id(sid, conv_a, x1)

        # Worker 1 claims with short lease 0.05s, stalls past lease expiry
        st1, _ = server._claim_agy_handoff_state(
            r, state_key, task_id=x1, task_seq=1, task_epoch=0, handoff_seq=3,
            handoff_by_task_id=b1, notification_id=nid, claim_id="claim-w1", lease_seconds=0.05,
        )
        assert st1 == "claimed"
        await asyncio.sleep(0.08)

        # Worker 2 atomically takes over with claim-w2 after lease expiry
        st2, _ = server._claim_agy_handoff_state(
            r, state_key, task_id=x1, task_seq=1, task_epoch=0, handoff_seq=3,
            handoff_by_task_id=b1, notification_id=nid, claim_id="claim-w2", lease_seconds=30.0,
        )
        assert st2 == "claimed"

        # Worker 1 fails and tries rollback -> MUST return False and NOT delete Worker 2's state!
        deleted = server._update_agy_handoff_state(
            r, state_key, x1, claim_id="claim-w1", delete_if_unnotified=True,
        )
        assert deleted is False
        assert r.get(state_key) is not None

        # Worker 2 commits notified=True & woken=True cleanly
        assert server._update_agy_handoff_state(r, state_key, x1, claim_id="claim-w2", notified=True, woken=True) is True

        # Now brother task x2 (same cycle) arrives -> MUST be suppressed!
        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())
        spawns: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns.append(kw["conversation_id"])))

        class FakeWS:
            async def send_json(self, _p: dict[str, Any]) -> None:
                pass

        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": x2, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 2, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": b1, "superseded_by_sequence": 3,
        })
        assert spawns == []
        assert msg_data.list_conv_messages(conv_a) == []

    asyncio.run(_run())


def test_round3_lease_expiry_recovery_and_slow_worker_fencing_blocks_push_wake_and_ack(monkeypatch):
    """Lease-expiry crash recovery + slow-worker fencing & ACK verification:
    1) Worker 1 claims & dies before push -> immediate replay defers (no ACK), post-lease replay
       takes over and delivers 1 card + 1 wake + 1 ACK.
    2) Slow Worker 1 stalls inside wake past lease expiry; Worker 2 takes over with a fresh claim_id;
       when Slow Worker 1 finishes wake, its fenced commit fails -> Slow Worker 1 withholds dedup &
       ACK (and does NOT delete hint_key), while Worker 2 completes & ACKs cleanly.
    3) Ordinary AGY subagent_done concurrent replay also respects per-task lease fencing."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)
        monkeypatch.setattr(server, "AGY_HANDOFF_LEASE_SECONDS", 0.12)
        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())

        uid = f"test-r3-fence-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="FenceA")
        conv_b = _mk_conv(r, uid, title="FenceB")
        dev = "dev_r3_fence"

        # --- Part 1: Crash after claim -> in_flight defer -> post-lease takeover ---
        sid1 = f"agy-f1-{uuid.uuid4().hex[:8]}"
        t1, t2 = "f1-t1", "f1-t2"
        store.set_subagent_task_assoc(r, uid, t1, {
            "task_id": t1, "session_id": sid1, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        store.upsert_subagent_session(r, uid, sid1, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": t2,
        })
        sk1 = server._agy_handoff_state_key(uid, sid1, conv_a)
        server._claim_agy_handoff_state(
            r, sk1, task_id=t1, task_seq=1, task_epoch=0, handoff_seq=2, handoff_by_task_id=t2,
            notification_id=server._agy_handoff_notification_id(sid1, conv_a, t1),
            claim_id="dead-w1", lease_seconds=0.12,
        )
        spawns1: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns1.append(kw["conversation_id"])))
        acks1: list[dict[str, Any]] = []

        class WS1:
            async def send_json(self, p: dict[str, Any]) -> None:
                acks1.append(p)

        evt1 = {
            "type": "task_finished", "task_id": t1, "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid1, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t2, "superseded_by_sequence": 2,
        }
        # Before lease expires: MUST defer without pushing, waking, or ACKing
        await server._receive_agy_task_finished(WS1(), uid, dev, dict(evt1))
        assert acks1 == [] and spawns1 == [] and not r.exists(f"task_finished_dedup:{t1}")

        # After lease expires: takes over cleanly -> 1 card, 1 wake, 1 ACK
        await asyncio.sleep(0.15)
        await server._receive_agy_task_finished(WS1(), uid, dev, dict(evt1))
        assert acks1 == [{"type": "task_event_ack", "task_id": t1, "event": "finished"}]
        assert spawns1 == [conv_a] and len(msg_data.list_conv_messages(conv_a)) == 1

        # --- Part 2: Slow Worker 1 stalls inside wake past lease expiry; Worker 2 steals lease;
        #             Slow Worker 1 MUST NOT set dedup_key, delete hint_key, or send ACK! ---
        conv_a2 = _mk_conv(r, uid, title="FenceSlowA")
        sid2 = f"agy-f2-{uuid.uuid4().hex[:8]}"
        t3, t4 = "f2-t3", "f2-t4"
        store.set_subagent_task_assoc(r, uid, t3, {
            "task_id": t3, "session_id": sid2, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a2, "device_id": dev, "turn_sequence": 1,
        })
        store.upsert_subagent_session(r, uid, sid2, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": t4,
        })
        hint2 = server._agy_handoff_hint_key(uid, t3)
        r.set(hint2, json.dumps({"new_task_id": t4, "new_spawner": conv_b}), ex=600)

        w1_in_wake = asyncio.Event()
        w1_release = asyncio.Event()
        wake_calls: list[str] = []

        async def controlled_wake(u, cid, **kw):
            wake_calls.append(cid)
            if len(wake_calls) == 1:
                w1_in_wake.set()
                await w1_release.wait()

        monkeypatch.setattr(server, "_wake_spawner_for_subagent", controlled_wake)
        w1_acks: list[dict[str, Any]] = []
        w2_acks: list[dict[str, Any]] = []

        class SlowWS:
            async def send_json(self, p: dict[str, Any]) -> None:
                w1_acks.append(p)

        class FastWS:
            async def send_json(self, p: dict[str, Any]) -> None:
                w2_acks.append(p)

        evt2 = {
            "type": "task_finished", "task_id": t3, "conversation_id": conv_a2,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid2, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": t4, "superseded_by_sequence": 2,
        }
        # Start Slow Worker 1 directly via _receive_agy_task_finished (simulating Worker 1 process)
        # Clear in-process lock map between W1 and W2 to simulate two separate worker processes!
        task_w1 = asyncio.create_task(server._receive_agy_task_finished(SlowWS(), uid, dev, dict(evt2)))
        await w1_in_wake.wait()
        await asyncio.sleep(0.16)  # Let W1's 0.12s lease expire while stalled inside wake!

        # Simulate Worker 2 process stealing the expired lease BEFORE releasing W1
        sk2 = server._agy_handoff_state_key(uid, sid2, conv_a2)
        st_steal, _ = server._claim_agy_handoff_state(
            r, sk2, task_id=t3, task_seq=1, task_epoch=0, handoff_seq=2, handoff_by_task_id=t4,
            notification_id=server._agy_handoff_notification_id(sid2, conv_a2, t3),
            claim_id="worker2-live-claim", lease_seconds=30.0,
        )
        assert st_steal == "claimed"

        # Now release Slow Worker 1 -> MUST be fenced out (no ACK, no dedup, hint_key preserved!)
        w1_release.set()
        await task_w1
        assert w1_acks == []
        assert not r.exists(f"task_finished_dedup:{t3}")
        assert r.get(hint2) is not None

        # Now let Worker 2 finish after its lease expires / via replay -> commits & ACKs!
        r.set(sk2, json.dumps({**json.loads(r.get(sk2)), "lease_until": 0.0}), ex=604800)
        await server._receive_agy_task_finished(FastWS(), uid, dev, dict(evt2))
        assert w2_acks == [{"type": "task_event_ack", "task_id": t3, "event": "finished"}]
        assert r.exists(f"task_finished_dedup:{t3}")
        assert r.get(hint2) is None

        # --- Part 3: Ordinary AGY subagent_done live-lease defer + post-expiry recovery ---
        conv_d = _mk_conv(r, uid, title="FenceDone")
        sid3 = f"agy-f3-{uuid.uuid4().hex[:8]}"
        td1 = "f3-td1"
        store.set_subagent_task_assoc(r, uid, td1, {
            "task_id": td1, "session_id": sid3, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_d, "device_id": dev, "turn_sequence": 1,
        })
        dk = server._agy_done_state_key(uid, td1)
        server._claim_agy_done_state(r, dk, task_id=td1, claim_id="live-other", lease_seconds=0.12)
        d_acks: list[dict[str, Any]] = []

        class DoneWS:
            async def send_json(self, p: dict[str, Any]) -> None:
                d_acks.append(p)

        evt_d = {
            "type": "task_finished", "task_id": td1, "conversation_id": conv_d,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid3, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "execution_status": "completed", "agent_ok": True, "result_text": "done",
        }
        await server._receive_agy_task_finished(DoneWS(), uid, dev, dict(evt_d))
        assert d_acks == [] and not r.exists(f"task_finished_dedup:{td1}")
        await asyncio.sleep(0.15)
        await server._receive_agy_task_finished(DoneWS(), uid, dev, dict(evt_d))
        assert d_acks == [{"type": "task_event_ack", "task_id": td1, "event": "finished"}]
        assert r.exists(f"task_finished_dedup:{td1}")

    asyncio.run(_run())


def test_round4_abab_reclaim_with_same_conv_append_preserves_epoch_and_notifies_once(monkeypatch):
    """R4-P1 regression + defensive fencing checks:
    1) A:t1(seq=1) -> B:t2(seq=2) -> A:t3(seq=3) -> A:t3b(seq=4) -> B:t4(seq=5):
       Same-conv append t3b MUST NOT misread Cycle 1's finished handoff_state as belonging
       to Cycle 2; owner_epoch MUST stay equal across t3 & t3b with task_ids=['t3', 't3b'],
       and Cycle 2 MUST emit strictly 1 handoff card & 1 wake for A (total 2 across Cycles 1+2).
    2) Monotonic owner_epoch floor: claiming a new cycle via task_seq > prev_seq when task_epoch=None
       MUST NOT regress owner_epoch below prev_epoch.
    3) Ordinary subagent_done non-wake branch (can_wake=False / track='none') MUST fence woken=True
       by claim_id and raise _AgyTaskDeferredError if lease was stolen."""
    async def _run():
        import server

        conv_data.init_schema()
        msg_data.init_schema()
        r = Redis(db=7, decode_responses=True)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "redis_client_user", r)
        monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
        monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())

        uid = f"test-r4-epoch-{uuid.uuid4().hex}"
        conv_a = _mk_conv(r, uid, title="R4-Conv-A")
        conv_b = _mk_conv(r, uid, title="R4-Conv-B")
        sid = f"agy-r4-{uuid.uuid4().hex[:8]}"
        dev = "dev_r4"

        spawns: list[str] = []
        monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: spawns.append(kw["conversation_id"])))

        class FakeWS:
            async def send_json(self, _p: dict[str, Any]) -> None:
                pass

        # Cycle 1: A:t1 (seq=1) -> B:t2 (seq=2)
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 1, "task_id": "t1",
        })
        store.set_subagent_task_assoc(r, uid, "t1", {
            "task_id": "t1", "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        })
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 2, "task_id": "t2",
        })
        store.set_subagent_task_assoc(r, uid, "t2", {
            "task_id": "t2", "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 2,
        })
        await server._receive_agy_task_finished(FakeWS(), uid, dev, {
            "type": "task_finished", "task_id": "t1", "conversation_id": conv_a,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": 1, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": "t2", "superseded_by_sequence": 2,
        })
        assert len(msg_data.list_conv_messages(conv_a)) == 1
        assert spawns == [conv_a]

        # Cycle 2: A reclaims t3 (seq=3), then same-conv appends t3b (seq=4)!
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 3, "task_id": "t3",
        })
        ep_after_t3 = store.get_subagent_owner_epoch(r, uid, sid, conv_a)
        assert ep_after_t3 is not None and ep_after_t3["epoch"] == 3 and ep_after_t3["task_ids"] == ["t3"]

        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 4, "task_id": "t3b",
        })
        ep_after_t3b = store.get_subagent_owner_epoch(r, uid, sid, conv_a)
        assert ep_after_t3b is not None
        assert ep_after_t3b["epoch"] == ep_after_t3["epoch"] == 3
        assert ep_after_t3b["task_ids"] == ["t3", "t3b"]

        for tid, seq in (("t3", 3), ("t3b", 4)):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
                "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": seq,
            })

        # B takes over t4 (seq=5); both t3 and t3b settle -> Cycle 2 emits strictly 1 card & 1 wake!
        store.upsert_subagent_session(r, uid, sid, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 5, "task_id": "t4",
        })
        store.set_subagent_task_assoc(r, uid, "t4", {
            "task_id": "t4", "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_b, "device_id": dev, "turn_sequence": 5,
        })
        for tid, seq in (("t3", 3), ("t3b", 4)):
            await server._receive_agy_task_finished(FakeWS(), uid, dev, {
                "type": "task_finished", "task_id": tid, "conversation_id": conv_a,
                "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
                "session_id": sid, "turn_sequence": seq, "status": "exited", "exit_code": 0,
                "superseded": True, "execution_status": "superseded",
                "superseded_by_task_id": "t4", "superseded_by_sequence": 5,
            })
        assert len(msg_data.list_conv_messages(conv_a)) == 2
        assert spawns == [conv_a, conv_a]

        # Defensive check 1: monotonic owner_epoch floor when claiming via task_seq > prev_seq & task_epoch=None
        sk_mono = server._agy_handoff_state_key(uid, f"mono-{uuid.uuid4().hex[:6]}", conv_a)
        server._claim_agy_handoff_state(
            r, sk_mono, task_id="m1", task_seq=1, task_epoch=5, handoff_seq=2, handoff_by_task_id="m2",
            notification_id="subagent-handoff:m1", claim_id="cm1", lease_seconds=30.0,
        )
        st_m, rec_m = server._claim_agy_handoff_state(
            r, sk_mono, task_id="m3", task_seq=3, task_epoch=None, handoff_seq=4, handoff_by_task_id="m4",
            notification_id="subagent-handoff:m3", claim_id="cm3", lease_seconds=30.0,
        )
        assert st_m == "claimed" and rec_m["owner_epoch"] == 5

        # Defensive check 2: ordinary subagent_done non-wake branch (can_wake=False) fences woken=True!
        sid_nw = f"agy-nw-{uuid.uuid4().hex[:8]}"
        tnw = "nw-t1"
        assoc_nw = {
            "task_id": tnw, "session_id": sid_nw, "kind": "agy", "track": "notify",
            "spawner_conversation_id": conv_a, "device_id": dev, "turn_sequence": 1,
        }
        store.set_subagent_task_assoc(r, uid, tnw, assoc_nw)
        dk_nw = server._agy_done_state_key(uid, tnw)
        real_push_fn = server._subagent_cli_task_finished_push

        def steal_during_can_wake() -> bool:
            raw_d = json.loads(r.get(dk_nw))
            raw_d["claim_id"] = "stolen-by-w2"
            r.set(dk_nw, json.dumps(raw_d), ex=604800)
            return False

        monkeypatch.setattr(server, "_subagent_cli_task_finished_push", real_push_fn)
        with pytest.raises(server._AgyTaskDeferredError):
            await server._subagent_cli_task_finished_with_models(
                uid, tnw, assoc_nw,
                {
                    "status": "exited", "exit_code": 0, "subagent_kind": "agy", "session_id": sid_nw,
                    "turn_sequence": 1, "execution_status": "completed", "agent_ok": True, "result_text": "ok",
                },
                can_wake=steal_during_can_wake,
                raise_on_enqueue_error=True,
            )

    asyncio.run(_run())


def test_round5_real_ws_out_of_order_and_mixed_worker_single_handoff(monkeypatch):
    """R5-1 real `/api/ws/executor` regression:
    (A) Out-of-order Cycle-2 upsert: t3b(seq=4) upserts before t3(seq=3), plus ultra-late t1(seq=1)
        must NOT pollute Cycle 2's owner_epoch; B:t4(seq=5) supersedes both -> strictly 1 Cycle-2 card & wake.
    (B) Rolling-upgrade mixed old/new worker: m3(seq=3) on old worker (no owner_epoch), m3b(seq=4) on new
        worker (owner_epoch=2), B:m4(seq=5) supersedes both -> task_seq <= prev_seq authoritative,
        strictly 1 Cycle-2 card & wake.
    (C) Mixed old/new worker with B:m4(turn_sequence=None): same_superseder ('m4' == 'm4') suppresses m3b."""
    import time
    from fastapi.testclient import TestClient
    import server

    conv_data.init_schema()
    msg_data.init_schema()
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server, "redis_client_user", r)
    server.app.state.redis_user = r

    pfx = uuid.uuid4().hex[:6]
    uid = f"test-r5-ws-{uuid.uuid4().hex}"
    dev = f"dev-r5-{pfx}"
    tok_str = f"tok-r5-{uuid.uuid4().hex}"
    conv_a = _mk_conv(r, uid, title="R5-WS-ConvA")
    conv_b = _mk_conv(r, uid, title="R5-WS-ConvB")

    monkeypatch.setattr(server, "get_user_id_from_token", lambda t, _r: uid if t == tok_str else None)
    monkeypatch.setattr(server, "_inbox_sse_notify_executor_task", AsyncMock())
    monkeypatch.setattr(server, "_inbox_sse_notify_conversation_history_changed", AsyncMock())
    wakes: list[str] = []
    monkeypatch.setattr(server, "chat_stream", AsyncMock(side_effect=lambda **kw: wakes.append(kw["conversation_id"])))

    async def _asgi_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await server.app(scope, receive, send)

    def _send_finish(ws: Any, conv_id: str, tid: str, sid: str, seq: int, sup_by: str, sup_seq: int) -> None:
        ws.send_json({
            "type": "task_finished", "task_id": tid, "conversation_id": conv_id,
            "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
            "session_id": sid, "turn_sequence": seq, "status": "exited", "exit_code": 0,
            "superseded": True, "execution_status": "superseded",
            "superseded_by_task_id": sup_by, "superseded_by_sequence": sup_seq,
        })
        deadline = time.time() + 5.0
        while time.time() < deadline:
            msg = ws.receive_json()
            if msg.get("type") == "task_event_ack" and msg.get("task_id") == tid:
                return
        raise AssertionError(f"missing ack for {tid}")

    with TestClient(_asgi_app) as client, client.websocket_connect("/api/ws/executor") as ws:
        ws.send_json({
            "type": "auth", "access_token": tok_str, "device_id": dev,
            "device_name": "R5WS", "core_version": "0.1.78",
            "capabilities": ["executor.agy.agent", "executor.agy.steer_at_safe_boundary.v1"],
        })
        assert ws.receive_json()["type"] == "auth_ok"

        # (A) Out-of-order Cycle-2 upsert + ultra-late Cycle-1 t1 rejection
        sid_a = f"agy-r5a-{pfx}"
        t1, t2, t3, t3b, t4 = f"{pfx}-t1", f"{pfx}-t2", f"{pfx}-t3", f"{pfx}-t3b", f"{pfx}-t4"
        for tid, spw, seq in ((t1, conv_a, 1), (t2, conv_b, 2)):
            store.upsert_subagent_session(r, uid, sid_a, {
                "kind": "agy", "track": "notify", "spawner_conversation_id": spw,
                "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": seq, "task_id": tid,
            })
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid_a, "kind": "agy", "track": "notify",
                "spawner_conversation_id": spw, "device_id": dev, "turn_sequence": seq,
            })
        _send_finish(ws, conv_a, t1, sid_a, 1, t2, 2)
        assert len(msg_data.list_conv_messages(conv_a)) == 1 and len(wakes) == 1

        # Cycle 2 out-of-order: t3b(seq=4) upserts first, then t3(seq=3), then ultra-late t1(seq=1)
        for tid, seq in ((t3b, 4), (t3, 3), (t1, 1)):
            store.upsert_subagent_session(r, uid, sid_a, {
                "kind": "agy", "track": "notify", "spawner_conversation_id": conv_a,
                "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": seq, "task_id": tid,
            })
        ep_a = store.get_subagent_owner_epoch(r, uid, sid_a, conv_a)
        assert ep_a is not None and ep_a["epoch"] == 3 and ep_a["start_seq"] == 3
        assert t3 in ep_a["task_ids"] and t3b in ep_a["task_ids"] and t1 not in ep_a["task_ids"]

        for tid, spw, seq in ((t3, conv_a, 3), (t3b, conv_a, 4), (t4, conv_b, 5)):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid_a, "kind": "agy", "track": "notify",
                "spawner_conversation_id": spw, "device_id": dev, "turn_sequence": seq,
            })
        store.upsert_subagent_session(r, uid, sid_a, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 5, "task_id": t4,
        })
        _send_finish(ws, conv_a, t3, sid_a, 3, t4, 5)
        _send_finish(ws, conv_a, t3b, sid_a, 4, t4, 5)
        assert len(msg_data.list_conv_messages(conv_a)) == 2
        assert len(wakes) == 2

        # (B) Rolling-upgrade mixed old/new worker (m3 has NO owner_epoch, m3b has owner_epoch=2)
        conv_a2 = _mk_conv(r, uid, title="R5-WS-ConvA2")
        sid_b = f"agy-r5b-{pfx}"
        m1, m2, m3, m3b, m4 = f"{pfx}-m1", f"{pfx}-m2", f"{pfx}-m3", f"{pfx}-m3b", f"{pfx}-m4"
        sk_b = server._agy_handoff_state_key(uid, sid_b, conv_a2)
        r.set(sk_b, json.dumps({
            "owner_task_id": m1, "owner_task_seq": 1, "owner_epoch": 1,
            "handoff_seq": 2, "handoff_by_task_id": m2, "notification_id": f"n-{m1}",
            "claim_id": f"c-{m1}", "lease_until": 0.0, "notified": True, "woken": True,
        }), ex=604800)
        # m3 ran on OLD worker (no owner_epoch_A entry), m3b ran on NEW worker (epoch=2, start_seq=4)
        r.set(store.subagent_owner_epoch_key(uid, sid_b, conv_a2), json.dumps({
            "epoch": 2, "start_task_id": m3b, "task_ids": [m3b], "start_seq": 4,
        }), ex=604800)
        for tid, spw, seq in ((m3, conv_a2, 3), (m3b, conv_a2, 4), (m4, conv_b, 5)):
            store.set_subagent_task_assoc(r, uid, tid, {
                "task_id": tid, "session_id": sid_b, "kind": "agy", "track": "notify",
                "spawner_conversation_id": spw, "device_id": dev, "turn_sequence": seq,
            })
        store.upsert_subagent_session(r, uid, sid_b, {
            "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
            "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 5, "task_id": m4,
        })
        wakes_before_b = len(wakes)
        _send_finish(ws, conv_a2, m3, sid_b, 3, m4, 5)
        _send_finish(ws, conv_a2, m3b, sid_b, 4, m4, 5)
        assert len(msg_data.list_conv_messages(conv_a2)) == 1
        assert len(wakes) == wakes_before_b + 1

    # (C) Mixed old/new worker with B:x4 lacking turn_sequence (same_superseder guard)
    sk_c = server._agy_handoff_state_key(uid, f"agy-r5c-{pfx}", conv_a)
    c1, _ = server._claim_agy_handoff_state(
        r, sk_c, task_id=f"{pfx}-x3", task_seq=3, task_epoch=None, handoff_seq=None,
        handoff_by_task_id=f"{pfx}-x4", notification_id=f"n-{pfx}-x3", claim_id=f"c-{pfx}-x3", lease_seconds=30.0,
    )
    server._update_agy_handoff_state(r, sk_c, f"{pfx}-x3", claim_id=f"c-{pfx}-x3", notified=True, woken=True)
    c2, _ = server._claim_agy_handoff_state(
        r, sk_c, task_id=f"{pfx}-x3b", task_seq=4, task_epoch=2, handoff_seq=None,
        handoff_by_task_id=f"{pfx}-x4", notification_id=f"n-{pfx}-x3b", claim_id=f"c-{pfx}-x3b", lease_seconds=30.0,
    )
    assert c1 == "claimed" and c2 == "suppressed"


def test_round5_true_multiprocess_mixed_worker_concurrent_t3_t3b_single_handoff():
    """R5-1 TRUE MULTIPROCESS regression: two independent OS processes concurrently handling
    t3 (old-worker missing owner_epoch) and t3b (new-worker owner_epoch=2) superseded by B:t4(seq=5)
    over real shared Redis + SQLite MUST emit strictly 1 Cycle-2 card and 1 Cycle-2 wake."""
    import os
    import subprocess
    import sys
    import time

    conv_data.init_schema()
    msg_data.init_schema()
    r = Redis(db=7, decode_responses=True)

    pfx = uuid.uuid4().hex[:6]
    uid = f"test-r5-mp-{uuid.uuid4().hex}"
    conv_a = _mk_conv(r, uid, title="R5-MP-ConvA")
    conv_b = _mk_conv(r, uid, title="R5-MP-ConvB")
    sid = f"agy-r5mp-{pfx}"
    dev = "dev_r5_mp"
    t1, t2, t3, t3b, t4 = f"{pfx}-t1", f"{pfx}-t2", f"{pfx}-t3", f"{pfx}-t3b", f"{pfx}-t4"

    # Seed Cycle 1 completed handoff + mixed-worker Cycle 2 (t3 missing epoch, t3b epoch=2)
    r.set(f"subagent_handoff_state:{uid}:{sid}:{conv_a}", json.dumps({
        "owner_task_id": t1, "owner_task_seq": 1, "owner_epoch": 1,
        "handoff_seq": 2, "handoff_by_task_id": t2, "notification_id": f"n-{t1}",
        "claim_id": f"c-{t1}", "lease_until": 0.0, "notified": True, "woken": True,
    }), ex=604800)
    r.set(store.subagent_owner_epoch_key(uid, sid, conv_a), json.dumps({
        "epoch": 2, "start_task_id": t3b, "task_ids": [t3b], "start_seq": 4,
    }), ex=604800)
    for tid, spw, seq in ((t3, conv_a, 3), (t3b, conv_a, 4), (t4, conv_b, 5)):
        store.set_subagent_task_assoc(r, uid, tid, {
            "task_id": tid, "session_id": sid, "kind": "agy", "track": "notify",
            "spawner_conversation_id": spw, "device_id": dev, "turn_sequence": seq,
        })
    store.upsert_subagent_session(r, uid, sid, {
        "kind": "agy", "track": "notify", "spawner_conversation_id": conv_b,
        "device_id": dev, "status": "running", "agy_control": True, "turn_sequence": 5, "task_id": t4,
    })

    ready_key = f"test_r5_mp_ready:{uuid.uuid4().hex}"
    go_key = f"test_r5_mp_go:{uuid.uuid4().hex}"
    wake_key = f"test_r5_mp_wakes:{uuid.uuid4().hex}"

    worker_code = r'''
import asyncio, json, os, sys, time
from unittest.mock import AsyncMock
from redis import Redis
import server
from infra import redis_clients

cfg = json.loads(os.environ["R5_MP_CFG"])
r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r
server._inbox_sse_notify_executor_task = AsyncMock()
server._inbox_sse_notify_conversation_history_changed = AsyncMock()

async def spy_chat_stream(**_kw):
    r.incr(cfg["wake_key"])
    await asyncio.sleep(0.05)

server.chat_stream = spy_chat_stream

class FakeWS:
    async def send_json(self, _p):
        pass

async def main():
    r.incr(cfg["ready_key"])
    deadline = time.time() + 10.0
    while not r.get(cfg["go_key"]) and time.time() < deadline:
        await asyncio.sleep(0.005)
    await server._receive_agy_task_finished(FakeWS(), cfg["uid"], cfg["dev"], {
        "type": "task_finished", "task_id": cfg["tid"], "conversation_id": cfg["conv_a"],
        "kind": "subagent", "subagent_kind": "agy", "subagent_track": "notify",
        "session_id": cfg["sid"], "turn_sequence": cfg["seq"], "status": "exited", "exit_code": 0,
        "superseded": True, "execution_status": "superseded",
        "superseded_by_task_id": cfg["sup_by"], "superseded_by_sequence": 5,
    })

asyncio.run(main())
'''
    procs: list[subprocess.Popen[str]] = []
    for tid, seq in ((t3, 3), (t3b, 4)):
        env = dict(os.environ)
        env["R5_MP_CFG"] = json.dumps({
            "uid": uid, "dev": dev, "conv_a": conv_a, "sid": sid, "sup_by": t4,
            "tid": tid, "seq": seq, "ready_key": ready_key, "go_key": go_key, "wake_key": wake_key,
        })
        procs.append(subprocess.Popen(
            [sys.executable, "-c", worker_code],
            env=env, cwd=os.getcwd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
    deadline = time.time() + 15.0
    while int(r.get(ready_key) or 0) < 2 and time.time() < deadline:
        time.sleep(0.02)
    r.set(go_key, "1", ex=30)
    for p in procs:
        out, err = p.communicate(timeout=20)
        assert p.returncode == 0, f"worker failed rc={p.returncode}\nout={out}\nerr={err}"

    assert int(r.get(wake_key) or 0) == 1
    assert len(msg_data.list_conv_messages(conv_a)) == 1
