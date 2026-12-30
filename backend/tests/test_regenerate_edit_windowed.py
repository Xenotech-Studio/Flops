"""Real-chain isolated regression tests for editing old messages and regenerating
on windowed (v3 compacted) encrypted/plaintext sessions over FastAPI chat_v2.

Covers:
1. Non-latest edited regenerate on a windowed encrypted session returns HTTP 409
   (non_latest_regenerate_requires_confirm) instead of HTTP 500 event-loop crash,
   and keeps decrypt count bounded O(W) for ordinary text edits.
2. Confirmed edit of an old user message before the active summary tail_start
   (both verified-checkpoint fallback and rebase-to-0) succeeds end-to-end through
   FlopsRunner.project_messages() on the asyncio event loop without sync-miss
   RuntimeError, delivers the edited text to the LLM, and persists rewound history.
3. Subsequent edit referencing the superseded (reissued) _msg_id resolves via
   current_successor off-loop without crossing window_start on the event loop.
4. Editing an old message into plain-text direct subagent auto-resume (/codex ...)
   resolves strictly the immediately preceding turn off-loop with bounded reads.
"""
from __future__ import annotations

import asyncio
import base64
import json
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest
import redis

import server
from agent.conversation_system import (
    flops_runner,
    message_crypto,
)
from agent.conversation_system.data import (
    context_policy as cp_data,
    hybrid_store,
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
from agent.llm_system import user_provider_keys as upk
from agent.tools import chat_dispatch
from flops_agent.crypto.aes import aes_gcm_decrypt
from flops_agent.crypto.transport import encrypt_with_transport_pub
from flops_agent.engine import compaction, stable_compaction as stable
from flops_agent.engine.runtime import Runtime
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk
from flops_agent.seams.compaction_store import CompactionRecord
from infra import redis_clients


class _CapturingLLM:
    def __init__(self, reply_text: str = "regenerated-reply-ok") -> None:
        self.reply_text = reply_text
        self.requests: List[Dict[str, Any]] = []

    async def acompletion(self, **kwargs: Any) -> Any:
        self.requests.append(dict(kwargs))

        async def _gen():
            yield TextStreamChunk(text=self.reply_text)
            yield FinishStreamChunk(
                reason="stop",
                usage={"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            )

        return _gen()


def _wrap_kconv(kconv: bytes) -> str:
    return base64.b64encode(encrypt_with_transport_pub(server.TRANSPORT_KEY, kconv)).decode("ascii")


def _parse_sse_events(body_text: str, kconv: Optional[bytes]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for raw_line in body_text.splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        obj = json.loads(payload)
        if (
            kconv is not None
            and isinstance(obj, dict)
            and obj.get("type") == "encrypted_chunk"
            and isinstance(obj.get("ciphertext"), str)
        ):
            inner = aes_gcm_decrypt(base64.b64decode(obj["ciphertext"]), kconv).decode("utf-8")
            for sub in inner.splitlines():
                sub = sub.strip()
                if sub.startswith("data:"):
                    sub = sub[5:].strip()
                if sub:
                    events.append(json.loads(sub))
        else:
            events.append(obj)
    return events


async def _post_chat_v2(
    client: httpx.AsyncClient,
    cid: str,
    body: Dict[str, Any],
    kconv: Optional[bytes] = None,
) -> Tuple[int, Any, List[Dict[str, Any]]]:
    async with client.stream("POST", f"/api/conversations/{cid}/chat_v2", json=body) as resp:
        raw_bytes = await resp.aread()
        text = raw_bytes.decode("utf-8", errors="replace")
        if resp.status_code != 200:
            try:
                return resp.status_code, json.loads(text), []
            except Exception:
                return resp.status_code, text, []
        return resp.status_code, text, _parse_sse_events(text, kconv)


def _seed_windowed_conv(
    r: redis.Redis,
    *,
    uid: str,
    encrypted: bool = True,
    n_turns: int = 40,
    tail_turns: int = 4,
    with_two_checkpoints: bool = True,
    codex_turn: Optional[int] = None,
    codex_device_id: str = "dev-win-1",
    codex_session_id: str = "codex-sess-win-25",
) -> Dict[str, Any]:
    cid = f"c_regen_win_{uuid.uuid4().hex[:10]}"
    conv_key = conversation_meta_key(uid, cid)
    kconv = (b"R" * 32) if encrypted else None

    history: List[Dict[str, Any]] = []
    for t in range(n_turns):
        history.append({"role": "user", "content": f"user turn {t}", "arrival": "trigger"})
        if codex_turn is not None and t == codex_turn:
            tc_id = f"tc-codex-{t}"
            history.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": tc_id,
                    "type": "function",
                    "function": {
                        "name": "subagent_start",
                        "arguments": json.dumps({
                            "agent_type": "codex",
                            "device_id": codex_device_id,
                            "prompt": "prior codex work",
                        }),
                    },
                }],
            })
            history.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": json.dumps({
                    "ok": True,
                    "agent_type": "codex",
                    "device_id": codex_device_id,
                    "session_id": codex_session_id,
                    "cwd": "/tmp/ws",
                    "delivery": {"status": "accepted"},
                }),
            })
            history.append({"role": "assistant", "content": f"codex answer {t}"})
        else:
            tc_id = f"tc-{t}"
            history.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": tc_id,
                    "type": "function",
                    "function": {
                        "name": "read_doc",
                        "arguments": json.dumps({"idx": t}),
                    },
                }],
            })
            history.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": f"tool output {t} " + ("payload " * 20),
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
                "title": "windowed-regen-edit-test",
                "encrypted": encrypted,
                "messages": history,
                "context_summaries": [],
            },
        )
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
                summary_text="Verified checkpoint 1 summary covering turns 0..19.",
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
            supersedes: Optional[str] = rec1.id
        else:
            prev_state = init_state
            prev_proj_id = None
            supersedes = None

        rec_final = CompactionRecord(
            id="cs-final",
            covers_exclusive_end=cp2_end,
            summary_text="Final summary covering older turns up to tail_start.",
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
        "cid": cid,
        "conv_key": conv_key,
        "kconv": kconv,
        "cp1_end": cp1_end,
        "cp2_end": cp2_end,
        "total": 4 * n_turns,
        "msgs": msgs,
    }


@pytest.fixture()
def regen_e2e(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    sock = request.config._flops_test_redis_socket  # type: ignore[attr-defined]
    r_bytes = redis.Redis(unix_socket_path=sock, decode_responses=False)
    r_str = redis.Redis(unix_socket_path=sock, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r_bytes)
    monkeypatch.setattr(server, "redis_client_user", r_bytes)
    server.app.state.redis_user = r_bytes

    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _r: None)
    server.startup_event()

    uid = f"u_regen_win_{uuid.uuid4().hex[:8]}"
    upk.set_user_provider_key(uid, "deepseek", f"sk-test-fake-{uid}")

    async def _override_user() -> str:
        return uid

    server.app.dependency_overrides[server.get_current_user_id] = _override_user

    fake_llm = _CapturingLLM()
    prev_client = chat_dispatch._llm_stream_client  # type: ignore[attr-defined]
    chat_dispatch.set_llm_stream_client(fake_llm)

    # Suppress unrelated background aux LLM side-effects so tests stay fast and deterministic.
    monkeypatch.setattr(flops_runner, "_suggest_conversation_title_sync", lambda *a, **k: None)

    async def _noop_async(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(flops_runner, "refresh_conversation_summary_after_turn", _noop_async)
    monkeypatch.setattr("agent.conversation_system.reply_recommendations.schedule", lambda *a, **k: None)
    monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: False)

    dispatched: List[Dict[str, Any]] = []

    async def _fake_send_run_tool(
        user_id: str,
        device_id: str,
        task_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        stream_sink: Any,
        timeout_seconds: float,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        dispatched.append({
            "user_id": user_id,
            "device_id": device_id,
            "task_id": task_id,
            "tool_name": tool_name,
            "arguments": dict(arguments),
        })
        return {
            "ok": True,
            "device_id": device_id,
            "session_id": str(arguments.get("resume_session_id") or arguments.get("session_id") or "codex-sess-new"),
            "delivery": {"status": "accepted"},
            "result_text": "codex continued ok",
        }

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", _fake_send_run_tool)

    yield {
        "uid": uid,
        "r": r_bytes,
        "r_str": r_str,
        "llm": fake_llm,
        "dispatched": dispatched,
    }

    chat_dispatch.set_llm_stream_client(prev_client)
    server.app.dependency_overrides.pop(server.get_current_user_id, None)


def test_chat_v2_edit_old_message_windowed_encrypted_409_confirm_and_full_reply(
    regen_e2e: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = regen_e2e["uid"]
    r = regen_e2e["r"]
    llm = regen_e2e["llm"]
    env = _seed_windowed_conv(r, uid=uid, encrypted=True, n_turns=40, tail_turns=4, with_two_checkpoints=True)
    cid = env["cid"]
    kconv: bytes = env["kconv"]
    kconv_wire = _wrap_kconv(kconv)
    # Turn 26 sits at logical index 104: strictly between cp1_end=80 and cp2_end=144,
    # and >16 past cp1_end so _truncate leaves window_start=89 > cp1_end=80!
    old_turn = 26
    old_logical_idx = 4 * old_turn
    old_msg_id = str(env["msgs"][old_logical_idx]["_msg_id"])

    # Verify session really opens windowed with window_start == cp2_end (144).
    db = FlopsDatabase(r)
    rt = Runtime(database=db, session_class=FlopsSession)
    opened = rt.load_session_sync(cid, owner_id=uid, keys={"k_conv": kconv})
    assert isinstance(opened, FlopsSession)
    assert isinstance(opened.messages, MessageList)
    assert opened.messages.is_windowed is True
    assert opened.messages.window_start == env["cp2_end"]

    decrypt_ids: List[str] = []
    real_decrypt = message_crypto.decrypt_message_for_use

    def _spy_decrypt(msg: Dict[str, Any], key: bytes) -> Dict[str, Any]:
        decrypt_ids.append(str(msg.get("_msg_id") or ""))
        return real_decrypt(msg, key)

    monkeypatch.setattr(message_crypto, "decrypt_message_for_use", _spy_decrypt)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) Unconfirmed edit of old message MUST return 409 confirm detail (never 500!),
            #    and must NOT scan/decrypt the entire 160-message history.
            decrypt_ids.clear()
            s409, d409, _ = await _post_chat_v2(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": old_msg_id,
                    "message": "edited old prompt v1",
                    "k_conv_wire": kconv_wire,
                },
                kconv,
            )
            assert s409 == 409, d409
            detail = d409["detail"]
            assert detail["error"] == "non_latest_regenerate_requires_confirm"
            assert detail["regenerate_user_message_id"] == old_msg_id
            assert detail["user_messages_to_drop"] == (40 - 1 - old_turn)
            assert len(decrypt_ids) < env["total"] // 2
            assert db.count_messages(cid, owner_id=uid) == env["total"]

            # 2) Confirmed edit of old message MUST succeed (HTTP 200) end-to-end through
            #    rewind + edit + persist + FlopsRunner.project_messages() on the event loop!
            llm.requests.clear()
            s200, raw_body, events = await _post_chat_v2(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": old_msg_id,
                    "confirm_non_latest_regenerate": True,
                    "message": "edited old prompt v1",
                    "k_conv_wire": kconv_wire,
                },
                kconv,
            )
            assert s200 == 200, raw_body
            assert any(ev.get("done") is True for ev in events), events
            assert not any(ev.get("error") for ev in events), events
            assert len(llm.requests) == 1

            wire_msgs = llm.requests[0]["messages"]
            user_contents = [m.get("content") for m in wire_msgs if m.get("role") == "user"]
            assert user_contents[-1] == "edited old prompt v1"
            # Verified checkpoint 1 summary must survive as fallback context!
            assert any(
                "Verified checkpoint 1 summary" in str(m.get("content") or "")
                for m in wire_msgs
            )

            # Verify persisted history: old_logical_idx + 1 user + 1 new assistant = 106.
            token = crypto_context.set_active_kconv(kconv)
            try:
                reloaded = hybrid_store.load_merged_conversation(r, uid, cid)
            finally:
                crypto_context.clear_active_kconv(token)
            assert reloaded is not None
            persisted = reloaded["messages"]
            assert len(persisted) == old_logical_idx + 2
            assert persisted[old_logical_idx]["content"] == "edited old prompt v1"
            new_msg_id = str(persisted[old_logical_idx]["_msg_id"])
            assert new_msg_id != old_msg_id
            assert persisted[-1]["role"] == "assistant"
            assert persisted[-1]["content"] == "regenerated-reply-ok"

            # 3) Editing again using the superseded old_msg_id (resolved via current_successor)
            #    on a windowed session must also succeed off-loop without scanning past window_start.
            llm.requests.clear()
            s_stale, raw_stale, events_stale = await _post_chat_v2(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": old_msg_id,
                    "message": "edited old prompt v2 via stale id",
                    "k_conv_wire": kconv_wire,
                },
                kconv,
            )
            assert s_stale == 200, raw_stale
            assert any(ev.get("done") is True for ev in events_stale), events_stale
            assert len(llm.requests) == 1
            wire_msgs2 = llm.requests[0]["messages"]
            user_contents2 = [m.get("content") for m in wire_msgs2 if m.get("role") == "user"]
            assert user_contents2[-1] == "edited old prompt v2 via stale id"

    asyncio.run(_run())


def test_chat_v2_edit_old_message_before_all_checkpoints_rebases_to_zero_on_event_loop(
    regen_e2e: Dict[str, Any],
) -> None:
    uid = regen_e2e["uid"]
    r = regen_e2e["r"]
    llm = regen_e2e["llm"]
    env = _seed_windowed_conv(r, uid=uid, encrypted=False, n_turns=40, tail_turns=4, with_two_checkpoints=True)
    cid = env["cid"]
    # Turn 6 sits at logical index 24: strictly before cp1_end=80 AND >16 so _truncate leaves
    # window_start=9 > 0 while context_policy.ensure rebases tail_start all the way to 0!
    old_turn = 6
    old_logical_idx = 4 * old_turn
    old_msg_id = str(env["msgs"][old_logical_idx]["_msg_id"])

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            s200, raw_body, events = await _post_chat_v2(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": old_msg_id,
                    "confirm_non_latest_regenerate": True,
                    "message": "edited early turn 6",
                },
            )
            assert s200 == 200, raw_body
            assert any(ev.get("done") is True for ev in events), events
            assert not any(ev.get("error") for ev in events), events
            assert len(llm.requests) == 1
            wire_msgs = llm.requests[0]["messages"]
            user_contents = [m.get("content") for m in wire_msgs if m.get("role") == "user"]
            assert user_contents[0] == "user turn 0"
            assert user_contents[-1] == "edited early turn 6"

    asyncio.run(_run())


def test_chat_v2_edit_old_message_into_direct_subagent_auto_resume_windowed(
    regen_e2e: Dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = regen_e2e["uid"]
    r = regen_e2e["r"]
    llm = regen_e2e["llm"]
    dispatched = regen_e2e["dispatched"]
    dev_id = "dev-win-codex-1"
    sess_id = "codex-sess-turn-25"

    # Register online device supporting codex agent.
    dev_rec = {
        "user_id": uid,
        "device_id": dev_id,
        "device_name": "WinMac",
        "workspace_root": "/tmp/ws",
        "capabilities": ["executor.codex.agent", "executor.subagent.title.v1"],
        "status": "online",
        "ws_connected": True,
        "online": True,
    }
    r.sadd(f"local_executors:{uid}", dev_id)
    r.set(f"local_executor:{uid}:{dev_id}", json.dumps(dev_rec))

    env = _seed_windowed_conv(
        r,
        uid=uid,
        encrypted=True,
        n_turns=40,
        tail_turns=4,
        with_two_checkpoints=True,
        codex_turn=25,
        codex_device_id=dev_id,
        codex_session_id=sess_id,
    )
    cid = env["cid"]
    kconv: bytes = env["kconv"]
    kconv_wire = _wrap_kconv(kconv)
    old_msg_id = str(env["msgs"][4 * 26]["_msg_id"])

    decrypt_ids: List[str] = []
    real_decrypt = message_crypto.decrypt_message_for_use

    def _spy_decrypt(msg: Dict[str, Any], key: bytes) -> Dict[str, Any]:
        decrypt_ids.append(str(msg.get("_msg_id") or ""))
        return real_decrypt(msg, key)

    monkeypatch.setattr(message_crypto, "decrypt_message_for_use", _spy_decrypt)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) Unconfirmed `/codex ...` edit of old message runs auto-resume admission BEFORE 409;
            #    verify admission itself uses bounded backward reads (no full-history decrypt!).
            decrypt_ids.clear()
            s409, d409, _ = await _post_chat_v2(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": old_msg_id,
                    "message": "/codex continue from turn 25",
                    "k_conv_wire": kconv_wire,
                },
                kconv,
            )
            assert s409 == 409, d409
            assert d409["detail"]["error"] == "non_latest_regenerate_requires_confirm"
            assert len(decrypt_ids) < env["total"] // 2

            # 2) Confirmed `/codex ...` edit dispatches local_codex_agent resuming turn 25's session.
            s200, raw_body, events = await _post_chat_v2(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": old_msg_id,
                    "confirm_non_latest_regenerate": True,
                    "message": "/codex continue from turn 25",
                    "k_conv_wire": kconv_wire,
                },
                kconv,
            )
            assert s200 == 200, raw_body
            assert any(ev.get("done") is True for ev in events), events
            assert not any(ev.get("error") for ev in events), events
            assert len(llm.requests) == 0
            assert len(dispatched) == 1
            assert dispatched[0]["tool_name"] == "local_codex_agent"
            assert dispatched[0]["device_id"] == dev_id
            assert dispatched[0]["arguments"].get("resume_session_id") == sess_id
            assert dispatched[0]["arguments"].get("prompt") == "continue from turn 25"

    asyncio.run(_run())
