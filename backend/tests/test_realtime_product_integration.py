"""End-to-end product-layer integration tests for ``backend/agent/realtime_system``.

Uses REAL Flops components inside the isolated test sandbox (``conftest.py``):
- REAL ``server.app`` FastAPI HTTP + WebSocket routes
- REAL ``FlopsDatabase`` + SQLite canonical storage + Unix-socket Redis cache
- REAL SQLite ``compactions`` summary records
- REAL ``TransportKey`` RSA-OAEP + ``K_conv`` AES-256-GCM field & event encryption
- REAL ``user_provider_keys`` encrypted AES-GCM BYOK credential slots
- REAL ``AdmissionGate`` + ``Runtime.runs`` mutual exclusion

TEST CLASSIFICATION:
- Product storage, auth, crypto, BYOK, tool security, mutual exclusion, and FastAPI
  HTTP/WS relay are REAL.
- Upstream provider WebSockets (OpenAI Realtime / DashScope Qwen-Omni) are OFFLINE
  scripted fakes injected via ``RealtimeTransportFactory`` (NO live network calls,
  NO real user credentials or paid provider experiments).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, Deque, Dict, List, Optional

import pytest
import redis
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from flops_agent.crypto.transport import encrypt_with_transport_pub

from agent.conversation_system.data import compaction as compaction_data
from agent.conversation_system.data import message as message_data
from agent.conversation_system.store import (
    append_conversation_messages,
    save_merged_conversation,
)
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from agent.llm_system import user_provider_keys
from agent.realtime_system import realtime_call_manager
from agent.realtime_system.protocol import MAX_AUDIO_CHUNK_BYTES, MAX_CONTROL_FRAME_BYTES
from infra import redis_clients
from subsystems.auth_system import current_user as auth_current_user


# ── Offline scripted upstream provider WebSocket ─────────────────────────────


class _OfflineProviderWS:
    """In-memory fake upstream realtime provider WebSocket for offline tests."""

    def __init__(
        self,
        initial_frames: Sequence[Dict[str, Any]] = (),
        *,
        on_send: Optional[Callable[[Dict[str, Any], "_OfflineProviderWS"], None]] = None,
        fail_recv_exc: Optional[BaseException] = None,
    ) -> None:
        self._q: asyncio.Queue[Optional[object]] = asyncio.Queue()
        for f in initial_frames:
            self._q.put_nowait(f)
        if fail_recv_exc is not None:
            self._q.put_nowait(fail_recv_exc)
        self.sent: List[Dict[str, Any]] = []
        self._on_send = on_send
        self._close_code: Optional[int] = 1000
        self._close_reason: str = ""
        self.close_calls = 0

    def push(self, frame: Optional[Dict[str, Any]]) -> None:
        self._q.put_nowait(frame)

    def push_exc(self, exc: BaseException) -> None:
        self._q.put_nowait(exc)

    async def send_text(self, data: str) -> None:
        obj: Dict[str, Any] = json.loads(data)
        self.sent.append(obj)
        if self._on_send is not None:
            self._on_send(obj, self)

    async def recv_text(self) -> Optional[str]:
        item = await self._q.get()
        if item is None:
            return None
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls += 1
        self._close_code = code
        self._close_reason = reason
        self._q.put_nowait(None)

    @property
    def close_code(self) -> Optional[int]:
        return self._close_code

    @property
    def close_reason(self) -> str:
        return self._close_reason


class _QueuedProviderTransport:
    """Offline ``RealtimeTransportFactory`` serving a sequence of scripted fake WSes."""

    def __init__(self, sockets: Sequence[_OfflineProviderWS]) -> None:
        self._sockets: Deque[_OfflineProviderWS] = deque(sockets)
        self.connect_calls: List[Dict[str, Any]] = []

    async def connect(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        subprotocols: Sequence[str] = (),
        timeout: float = 30.0,
    ) -> _OfflineProviderWS:
        self.connect_calls.append({"url": url, "headers": dict(headers)})
        if not self._sockets:
            raise RuntimeError("No scripted provider WS remaining")
        return self._sockets.popleft()


# ── Shared real-server sandbox fixture ───────────────────────────────────────


@pytest.fixture()
def rt_env(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    """Boot real ``server.app`` backed by the isolated SQLite + Unix-socket Redis sandbox."""
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    import server

    backing = redis.Redis(
        unix_socket_path=pytestconfig._flops_test_redis_socket,  # type: ignore[attr-defined]
        db=7,
        decode_responses=True,
    )
    server.app.state.redis_user = backing
    server.redis_client_user = backing
    redis_clients.redis_client_user = backing

    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _r: None)
    monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    server.startup_event()

    def seed_token(user_id: str, token: str) -> None:
        backing.setex(f"access_token_lookup:{token}", 3600, user_id)
        backing.setex(f"access_token:{user_id}:{token}", 3600, "synthetic-rt-test")

    def create_conv(
        user_id: str,
        conv_id: str,
        *,
        messages: Sequence[Dict[str, Any]] = (),
        encrypted: bool = False,
        k_conv: Optional[bytes] = None,
        title: str = "Realtime Test Conv",
    ) -> str:
        conv_key = f"conversation:{user_id}:{conv_id}"
        conv_doc: Dict[str, Any] = {
            "id": conv_id,
            "user_id": user_id,
            "title": "[encrypted title]" if encrypted else title,
            "encrypted": encrypted,
            "messages": [],
            "opened_tool_packages": [],
        }
        if encrypted:
            assert k_conv is not None and len(k_conv) == 32
            conv_doc["title_ciphertext"] = base64.b64encode(
                aes_gcm_encrypt(title.encode("utf-8"), k_conv)
            ).decode("ascii")
        tok = set_active_kconv(k_conv) if (encrypted and k_conv is not None) else None
        try:
            save_merged_conversation(backing, conv_key, conv_doc)
            if messages:
                append_conversation_messages(backing, conv_key, [dict(m) for m in messages])
        finally:
            if tok is not None:
                clear_active_kconv(tok)
        return conv_key

    # Snapshot manager state and restore after test
    orig_transport = realtime_call_manager._transport_factory  # pyright: ignore[reportPrivateUsage]
    orig_executor = realtime_call_manager._tool_executor  # pyright: ignore[reportPrivateUsage]
    orig_client_factory = realtime_call_manager._client_factory  # pyright: ignore[reportPrivateUsage]

    yield SimpleNamespace(
        server=server,
        redis=backing,
        seed_token=seed_token,
        create_conv=create_conv,
        transport_key=server.TRANSPORT_KEY,
        database=server._kernel_database,  # pyright: ignore[reportPrivateUsage]
    )

    asyncio.run(realtime_call_manager.shutdown_all())
    realtime_call_manager._transport_factory = orig_transport  # pyright: ignore[reportPrivateUsage]
    realtime_call_manager._tool_executor = orig_executor  # pyright: ignore[reportPrivateUsage]
    realtime_call_manager._client_factory = orig_client_factory  # pyright: ignore[reportPrivateUsage]
    server.app.dependency_overrides.clear()


def _wrap_kconv(transport_key: Any, k_conv: bytes) -> str:
    return base64.b64encode(encrypt_with_transport_pub(transport_key, k_conv)).decode("ascii")


def _recv_until(ws: Any, target_type: str, *, limit: int = 40) -> Tuple_List_Dict:
    received: List[Dict[str, Any]] = []
    for _ in range(limit):
        ev = ws.receive_json()
        received.append(ev)
        if ev.get("type") == target_type:
            return received, ev
    raise AssertionError(f"Did not receive event type={target_type!r}; got {[e.get('type') for e in received]}")


Tuple_List_Dict = tuple[List[Dict[str, Any]], Dict[str, Any]]


# ── 1. Two calls + normal text recovery + compaction summary + paired tools ──


def test_e2e_two_calls_resume_normal_text_compaction_and_paired_tools(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full lifecycle on ONE real Flops conversation:
    Compaction summary + initial history -> Call 1 (binary PCM relay, placeholder->ASR
    replace, live tool execution + paired write-back, idempotency, hangup) ->
    normal text turn resumed -> Call 2 (receives summary + Call 1 transcripts + paired
    tools without re-executing old tool + intermediate normal text + audio_lossless=False)."""
    uid = f"u_rt_e2e_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_rt_e2e_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-test-byok-dummy-1234")

    rt_env.create_conv(
        uid,
        cid,
        messages=[
            {"role": "user", "content": "Old message 0", "_msg_id": "m0"},
            {"role": "assistant", "content": "Old reply 1", "_msg_id": "m1"},
            {"role": "user", "content": "Recent text question", "_msg_id": "m2"},
            {"role": "assistant", "content": "Recent text answer", "_msg_id": "m3"},
        ],
    )
    compaction_data.save_compaction({
        "id": "cs-rt-1",
        "conversation_id": cid,
        "summary_text": "User prefers espresso and order budget under 100.",
        "covers_exclusive_end": 2,
    })
    from agent.conversation_system.store import patch_conversation_root_meta
    patch_conversation_root_meta(
        rt_env.redis,
        f"conversation:{uid}:{cid}",
        {"active_context_summary_id": "cs-rt-1"},
    )

    # Register a clean fake visible tool + real-signature executor
    tool_calls_executed: List[Dict[str, Any]] = []

    class _RecordingExecutor:
        async def execute(self, call: Any, ctx: Any) -> Dict[str, Any]:
            args = json.loads(call.function.arguments)
            tool_calls_executed.append({"name": call.function.name, "args": args, "user_id": ctx.user_id})
            return {"order_id": args.get("order_id"), "status": "shipped"}

    monkeypatch.setattr(
        "agent.realtime_system.tool_bridge.build_available_tools_for_chat",
        lambda *a, **kw: [
            {
                "type": "function",
                "function": {
                    "name": "lookup_order",
                    "description": "Look up an order status",
                    "parameters": {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}},
                        "required": ["order_id"],
                    },
                },
            }
        ],
    )

    def _call1_on_send(frame: Dict[str, Any], ws: _OfflineProviderWS) -> None:
        ftype = frame.get("type")
        if ftype == "input_audio_buffer.commit":
            ws.push({"type": "input_audio_buffer.committed", "item_id": "u_audio_1"})
            ws.push({
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "u_audio_1",
                "transcript": "Check order 42 please",
            })
            ws.push({"type": "response.created", "response": {"id": "resp_1"}})
            ws.push({
                "type": "response.function_call_arguments.done",
                "response_id": "resp_1",
                "call_id": "fc_order_42",
                "name": "lookup_order",
                "arguments": '{"order_id": "42"}',
            })
            ws.push({"type": "response.done", "response": {"id": "resp_1", "status": "completed"}})
        elif ftype == "response.create":
            ws.push({"type": "response.created", "response": {"id": "resp_2"}})
            ws.push({
                "type": "response.output_audio.delta",
                "response_id": "resp_2",
                "item_id": "a_reply_1",
                "delta": base64.b64encode(b"\x01\x02\x03\x04").decode("ascii"),
            })
            ws.push({
                "type": "response.output_audio_transcript.done",
                "response_id": "resp_2",
                "item_id": "a_reply_1",
                "transcript": "Order 42 has been shipped.",
            })
            ws.push({"type": "response.done", "response": {"id": "resp_2", "status": "completed"}})

    ws1 = _OfflineProviderWS(on_send=_call1_on_send)
    ws2 = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws1, ws2])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport, tool_executor=_RecordingExecutor())
        # ── CALL 1 ──
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "voice": "alloy"})
            ready = ws.receive_json()
            assert ready["type"] == "call.ready"
            assert ready["stores_raw_audio"] is False
            assert ready["history_report"]["summary_injected"] is True
            assert ready["tools"] == ["lookup_order"]
            call1_id = ready["call_id"]

            # Verify compaction summary was injected into OpenAI session.update instructions!
            sess_updates = [f for f in ws1.sent if f.get("type") == "session.update"]
            assert any("espresso" in str(u) for u in sess_updates)

            # Send binary PCM chunk + commit (raw PCM must be relayed, NEVER saved in DB)
            ws.send_bytes(b"\x10\x20\x30\x40")
            ws.send_json({"type": "audio.commit"})

            events1, _ = _recv_until(ws, "response.done")
            # Wait for second response.done (after tool result triggers response.create)
            events1_more, _ = _recv_until(ws, "response.done")
            all_ev1 = events1 + events1_more
            assert any(e.get("type") == "audio.delta" for e in all_ev1)
            assert any(
                e.get("type") == "session.write_back" and e.get("record_kind") == "tool_exchange"
                for e in all_ev1
            )

            ws.send_json({"type": "call.end"})
            _, ended1 = _recv_until(ws, "call.ended")
            assert ended1["call_id"] == call1_id
            assert ended1["tool_calls_completed"] == 1
            assert ended1["tool_calls_aborted"] == 0

        # Verify tool executed ONCE with real user_id
        assert len(tool_calls_executed) == 1
        assert tool_calls_executed[0] == {"name": "lookup_order", "args": {"order_id": "42"}, "user_id": uid}

        # Verify persisted canonical history in REAL FlopsDatabase
        stored_after_c1 = rt_env.database.load_messages(cid, owner_id=uid)
        roles_c1 = [m["role"] for m in stored_after_c1]
        assert roles_c1 == ["user", "assistant", "user", "assistant", "user", "assistant", "tool", "assistant"]
        # Placeholder was cleanly replaced by completed ASR transcript!
        assert stored_after_c1[4]["content"] == "Check order 42 please"
        assert stored_after_c1[4]["metadata"]["realtime"]["call_id"] == call1_id
        # Paired tool call + tool result are strictly adjacent and carry rtcall run_id
        assert stored_after_c1[5]["tool_calls"][0]["id"] == "fc_order_42"
        assert stored_after_c1[5]["run_id"] == f"rtcall:{call1_id}"
        assert stored_after_c1[6]["tool_call_id"] == "fc_order_42"
        assert stored_after_c1[6]["run_id"] == f"rtcall:{call1_id}"
        assert "shipped" in stored_after_c1[6]["content"]
        assert stored_after_c1[7]["content"] == "Order 42 has been shipped."
        # Verify NO raw PCM audio bytes were stored in DB!
        serialized_all = json.dumps(stored_after_c1, ensure_ascii=False)
        assert base64.b64encode(b"\x10\x20\x30\x40").decode("ascii") not in serialized_all

        # ── RESUME NORMAL TEXT CONVERSATION BETWEEN CALLS ──
        assert realtime_call_manager.has_active_call(uid, cid) is False
        rt_env.database.append_messages(
            cid,
            [
                {"role": "user", "content": "Thanks! Can you also note my address?", "_msg_id": "m_norm_u"},
                {"role": "assistant", "content": "Noted in normal text mode.", "_msg_id": "m_norm_a"},
            ],
            owner_id=uid,
        )

        # ── CALL 2: re-enters with summary + Call 1 transcripts + paired tools + normal text ──
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai"})
            ready2 = ws.receive_json()
            assert ready2["type"] == "call.ready"
            rep2 = ready2["history_report"]
            assert rep2["summary_injected"] is True
            assert "fc_order_42" in rep2["seeded_call_ids"]
            # Fidelity preserved across SQLite round-trip: Call 1 had audio turns -> audio_lossless=False
            assert rep2["audio_lossless"] is False

            # Check Call 2 injected historical items in order (including paired tool + normal text)
            created_items = [
                f["item"] for f in ws2.sent if f.get("type") == "conversation.item.create"
            ]
            item_types = [it.get("type") for it in created_items]
            assert "function_call" in item_types and "function_call_output" in item_types
            fc_idx = item_types.index("function_call")
            assert item_types[fc_idx + 1] == "function_call_output"
            assert created_items[fc_idx]["call_id"] == "fc_order_42"
            assert created_items[fc_idx + 1]["call_id"] == "fc_order_42"
            assert any("Noted in normal text mode." in json.dumps(it) for it in created_items)

            # Historical tool from Call 1 was NEVER re-executed!
            assert len(tool_calls_executed) == 1

            ws.send_json({"type": "call.end"})
            _, ended2 = _recv_until(ws, "call.ended")
            assert ended2["tool_calls_completed"] == 0


# ── 2. Mutual exclusion (normal chat <-> realtime call, double call, REST end & cancel) ──


def test_e2e_mutual_exclusion_between_text_runs_and_realtime_calls(rt_env: Any) -> None:
    """Verify two-way mutual exclusion between normal chat_v2 and realtime calls,
    safe BYOK status hint (no raw key leak), REST call end, active text run blocking
    call start, and /cancel ending an active call."""
    uid = f"u_rt_mutex_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_rt_mutex_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-secret-never-leak-9876")
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "Hello", "_msg_id": "m0"}])

    ws1 = _OfflineProviderWS()
    ws2 = _OfflineProviderWS()
    ws3 = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws1, ws2, ws3])
    realtime_call_manager.configure(transport_factory=transport)
    headers = {"Authorization": f"Bearer {tok}"}

    with TestClient(rt_env.server.app) as client:
        # 1. Start Call 1
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            ready = ws.receive_json()
            assert ready["type"] == "call.ready"
            call1_id = ready["call_id"]

            # 2. GET /realtime/status shows active call + masked BYOK hint (NEVER raw key!)
            st = client.get(f"/api/conversations/{cid}/realtime/status", headers=headers)
            assert st.status_code == 200
            st_body = st.json()
            assert st_body["active_call"]["call_id"] == call1_id
            assert st_body["providers"]["openai"]["configured"] is True
            assert st_body["providers"]["openai"]["hint"] == "••••9876"
            assert "sk-secret-never-leak-9876" not in st.text

            # 3. Normal chat_v2 MUST be refused with HTTP 409 while call is active!
            chat_resp = client.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "Normal text during call"},
                headers=headers,
            )
            assert chat_resp.status_code == 409
            assert chat_resp.json()["detail"]["code"] == "realtime_call_active"

            # 4. Second concurrent realtime call on same conversation MUST be refused (4409)!
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws_dup:
                ws_dup.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                err = ws_dup.receive_json()
                assert err["type"] == "error"
                assert err["code"] == "realtime_call_already_active"
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws_dup.receive_json()
                assert exc_info.value.code == 4409

            # 5. End Call 1 externally via REST endpoint!
            end_resp = client.post(
                f"/api/conversations/{cid}/realtime/calls/{call1_id}/end",
                headers=headers,
            )
            assert end_resp.status_code == 200
            assert end_resp.json()["ok"] is True
            assert end_resp.json()["call_id"] == call1_id
            _, ended_ev = _recv_until(ws, "call.ended")
            assert ended_ev["call_id"] == call1_id

        # 6. REAL KernelChatV2Run (async def is_active!) in runtime.runs -> MUST block realtime call!
        from agent.conversation_system.kernel_chatv2 import KernelChatV2Run

        real_run = KernelChatV2Run(
            f"run_rt_mutex_{uuid.uuid4().hex[:8]}",
            session_id=cid,
            owner_id=uid,
        )
        real_run.user_id = uid
        real_run.conversation_id = cid

        orig_find = rt_env.server.runtime.runs.find
        rt_env.server.runtime.runs.find = lambda sid: real_run if sid == cid else orig_find(sid)  # type: ignore[method-assign]
        try:
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws_blocked:
                ws_blocked.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                err = ws_blocked.receive_json()
                assert err["type"] == "error"
                assert err["code"] == "conversation_run_active"
                with pytest.raises(WebSocketDisconnect) as exc_info:
                    ws_blocked.receive_json()
                assert exc_info.value.code == 4409
            # Once the REAL KernelChatV2Run finishes (done=True), async is_active() == False ->
            # realtime call MUST immediately succeed even while real_run is still returned by runs.find!
            assert client.portal is not None
            client.portal.call(real_run.finish)
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws_c2:
                ws_c2.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                ready2 = ws_c2.receive_json()
                assert ready2["type"] == "call.ready"

                cancel_resp = client.post(
                    f"/api/conversations/{cid}/cancel",
                    json={},
                    headers=headers,
                )
                assert cancel_resp.status_code == 200
                assert cancel_resp.json()["realtime_call_stopped"] is True
                _, ended2 = _recv_until(ws_c2, "call.ended")
                assert ended2["close_reason"] == "cancelled"
        finally:
            rt_env.server.runtime.runs.find = orig_find  # type: ignore[method-assign]

        assert realtime_call_manager.has_active_call(uid, cid) is False


# ── 3. Encryption (K_conv), cross-owner isolation, fail-closed crypto & BYOK ─


def test_e2e_encryption_ownership_kconv_proof_and_byok_isolation(rt_env: Any) -> None:
    """Verify zero-knowledge K_conv encryption, cross-owner 404/4404, missing/wrong key
    rejection, fail-closed corrupt meta, strict BYOK isolation, and ciphertext-only SQLite."""
    user_a = f"u_rt_enc_a_{uuid.uuid4().hex[:8]}"
    user_b = f"u_rt_enc_b_{uuid.uuid4().hex[:8]}"
    tok_a = f"tok_a_{uuid.uuid4().hex[:12]}"
    tok_b = f"tok_b_{uuid.uuid4().hex[:12]}"
    cid = f"conv_rt_enc_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(user_a, tok_a)
    rt_env.seed_token(user_b, tok_b)

    k_conv = os.urandom(32)
    wrong_k_conv = os.urandom(32)
    rt_env.create_conv(
        user_a,
        cid,
        encrypted=True,
        k_conv=k_conv,
        title="Secret Voice Project",
        messages=[
            {"role": "user", "content": "Classified prior context", "_msg_id": "m_enc_0"},
        ],
    )

    def _on_send(frame: Dict[str, Any], ws: _OfflineProviderWS) -> None:
        if frame.get("type") == "input_audio_buffer.commit":
            ws.push({"type": "input_audio_buffer.committed", "item_id": "u_enc_asr"})
            ws.push({
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "u_enc_asr",
                "transcript": "Top secret voice message",
            })
            ws.push({"type": "response.created", "response": {"id": "r_enc"}})
            ws.push({
                "type": "response.output_audio_transcript.done",
                "response_id": "r_enc",
                "item_id": "a_enc_1",
                "transcript": "Acknowledged secret reply",
            })
            ws.push({"type": "response.done", "response": {"id": "r_enc", "status": "completed"}})

    ws_up = _OfflineProviderWS(on_send=_on_send)
    transport = _QueuedProviderTransport([ws_up])
    realtime_call_manager.configure(transport_factory=transport)

    with TestClient(rt_env.server.app) as client:
        # 1. Cross-owner access (user_b) -> 404 on REST & 4404 on WS
        st_b = client.get(
            f"/api/conversations/{cid}/realtime/status",
            headers={"Authorization": f"Bearer {tok_b}"},
        )
        assert st_b.status_code == 404
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok_b}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            err = ws.receive_json()
            assert err["code"] == "conversation_not_found"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4404

        # 2. Encrypted conversation WITHOUT k_conv_wire -> 4400
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok_a}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            err = ws.receive_json()
            assert err["code"] == "k_conv_required_or_invalid"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4400

        # 3. Encrypted conversation WITH WRONG K_conv -> 4403 k_conv_mismatch
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok_a}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "k_conv_wire": _wrap_kconv(rt_env.transport_key, wrong_k_conv),
            })
            err = ws.receive_json()
            assert err["code"] == "k_conv_mismatch"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4403

        # 4. Valid K_conv but NO user BYOK OpenAI key -> 4403 byok_key_required (no fallback!)
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok_a}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "k_conv_wire": _wrap_kconv(rt_env.transport_key, k_conv),
            })
            err = ws.receive_json()
            assert err["code"] == "byok_key_required"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 4403
        assert len(transport.connect_calls) == 0

        # 5. Valid K_conv + user BYOK key + encrypt_events=True -> full encrypted call!
        user_provider_keys.set_user_provider_key(user_a, "openai", "sk-user-a-byok-only")
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok_a}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "encrypt_events": True,
                "k_conv_wire": _wrap_kconv(rt_env.transport_key, k_conv),
            })
            raw_ready = ws.receive_json()
            assert raw_ready["type"] == "encrypted_event"
            ready = json.loads(aes_gcm_decrypt(base64.b64decode(raw_ready["ciphertext"]), k_conv))
            assert ready["type"] == "call.ready"
            assert ready["encrypted"] is True

            # Verify decrypted prior context was seeded to upstream!
            assert any(
                "Classified prior context" in json.dumps(f)
                for f in ws_up.sent
                if f.get("type") == "conversation.item.create"
            )

            ws.send_json({"type": "audio.commit"})
            decrypted_events: List[Dict[str, Any]] = []
            for _ in range(30):
                env = ws.receive_json()
                assert env["type"] == "encrypted_event"
                inner = json.loads(aes_gcm_decrypt(base64.b64decode(env["ciphertext"]), k_conv))
                decrypted_events.append(inner)
                if inner.get("type") == "response.done":
                    break
            assert any(e.get("type") == "transcript.user.done" for e in decrypted_events)

            ws.send_json({"type": "call.end"})
            for _ in range(20):
                env = ws.receive_json()
                if env["type"] == "encrypted_event":
                    inner = json.loads(aes_gcm_decrypt(base64.b64decode(env["ciphertext"]), k_conv))
                    if inner.get("type") == "call.ended":
                        break

        # 6. Verify RAW SQLite rows contain ZERO plaintext (only ciphertext)!
        from infra.sqlite import get_conn
        raw_rows = [
            dict(r)
            for r in get_conn().execute(
                "SELECT msg_id, role, content, content_ciphertext FROM messages "
                "WHERE conversation_id = ? AND is_canonical = 1 ORDER BY msg_index ASC",
                (cid,),
            ).fetchall()
        ]
        raw_dump = json.dumps(raw_rows, ensure_ascii=False)
        assert "Top secret voice message" not in raw_dump
        assert "Acknowledged secret reply" not in raw_dump
        assert len(raw_rows) == 3
        assert all(row.get("content_ciphertext") for row in raw_rows)

        # Decrypting with K_conv via FlopsDatabase recovers exact replaced ASR + assistant reply!
        decrypted_msgs = rt_env.database.load_messages(cid, owner_id=user_a, keys={"k_conv": k_conv})
        assert [m["content"] for m in decrypted_msgs] == [
            "Classified prior context",
            "Top secret voice message",
            "Acknowledged secret reply",
        ]

        # 7. Fail-closed on corrupt metadata JSON in Redis -> 1011 crypto_state_unknown
        rt_env.redis.set(f"conversation:{user_a}:{cid}", "{corrupt-not-json")
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok_a}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            err = ws.receive_json()
            assert err["code"] == "crypto_state_unknown"
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 1011


# ── 4. Tool security, barge-in preserves background tasks, unknown status & uncertain delivery ──


def test_e2e_tools_security_barge_in_background_survival_unknown_and_delivery_uncertain(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    - '__'-prefixed internal args stripped before executor runs
    - requires_double_check NEVER auto-approved
    - Disallowed/reserved tools rejected without invoking executor
    - Speech barge-in (response.interrupt) NEVER cancels running background tool
    - Hangup with in-flight background tool does NOT force-cancel it and persists
      honest status='unknown', ok=None, cancelled=False, retry_safe=False
    - Wire send failure on function_call_output emits tool.delivery_uncertain
      without blind retry."""
    uid = f"u_rt_tool_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_rt_tool_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-test-tool-byok")
    rt_env.create_conv(uid, cid)

    monkeypatch.setattr(
        "agent.realtime_system.tool_bridge.build_available_tools_for_chat",
        lambda *a, **kw: [
            {
                "type": "function",
                "function": {
                    "name": "safe_tool",
                    "description": "Safe tool",
                    "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "sensitive_tool",
                    "description": "Sensitive tool requiring confirmation",
                    "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "slow_bg_tool",
                    "description": "Slow background tool",
                    "parameters": {"type": "object", "properties": {"tag": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "reply_recommendations",
                    "description": "Reserved tool must be filtered out",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ],
    )

    seen_exec_calls: List[Dict[str, Any]] = []
    bg_state = {"barge_in_cancelled": False, "hangup_cancelled": False, "barge_in_done": False}
    release_barge_bg = asyncio.Event()
    release_hangup_bg = asyncio.Event()
    barge_bg_started = asyncio.Event()
    hangup_bg_started = asyncio.Event()

    class _SecurityAndBgExecutor:
        async def execute(self, call: Any, ctx: Any) -> Dict[str, Any]:
            args = json.loads(call.function.arguments)
            seen_exec_calls.append({"name": call.function.name, "args": args})
            if call.function.name == "safe_tool":
                return {"echo": args.get("x")}
            if call.function.name == "sensitive_tool":
                return {"requires_double_check": True, "warning": "would delete prod files"}
            if call.function.name == "slow_bg_tool":
                tag = args.get("tag")
                if tag == "barge":
                    barge_bg_started.set()
                    try:
                        await release_barge_bg.wait()
                    except asyncio.CancelledError:
                        bg_state["barge_in_cancelled"] = True
                        raise
                    bg_state["barge_in_done"] = True
                    return {"tag": "barge", "finished": True}
                if tag == "hangup":
                    hangup_bg_started.set()
                    try:
                        await release_hangup_bg.wait()
                    except asyncio.CancelledError:
                        bg_state["hangup_cancelled"] = True
                        raise
                    return {"tag": "hangup", "finished": True}
            return {"ok": True}

    # Call A: security checks + barge-in preserves bg tool + hangup preserves unknown bg tool
    ws_a = _OfflineProviderWS([
        {"type": "response.created", "response": {"id": "r_sec"}},
        # 1. Model attempts to smuggle __double_check_approved=True into sensitive_tool
        {
            "type": "response.function_call_arguments.done",
            "response_id": "r_sec",
            "call_id": "c_sens",
            "name": "sensitive_tool",
            "arguments": '{"cmd": "rm -rf /tmp/x", "__double_check_approved": true, "__resume_no_new_request": true}',
        },
        # 2. Model attempts to call reserved/unallowed tool
        {
            "type": "response.function_call_arguments.done",
            "response_id": "r_sec",
            "call_id": "c_denied",
            "name": "reply_recommendations",
            "arguments": "{}",
        },
        {"type": "response.done", "response": {"id": "r_sec", "status": "completed"}},
    ])

    # Call B: wire failure on function_call_output -> delivery_uncertain, NO blind retry
    fail_once = {"flag": True}

    def _on_send_b(frame: Dict[str, Any], ws: _OfflineProviderWS) -> None:
        if (
            frame.get("type") == "conversation.item.create"
            and frame.get("item", {}).get("type") == "function_call_output"
            and frame.get("item", {}).get("call_id") == "c_unc"
        ):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise ConnectionResetError("upstream socket dropped mid-send")

    ws_b = _OfflineProviderWS(
        [
            {"type": "response.created", "response": {"id": "r_unc"}},
            {
                "type": "response.function_call_arguments.done",
                "response_id": "r_unc",
                "call_id": "c_unc",
                "name": "safe_tool",
                "arguments": '{"x": "once"}',
            },
            {"type": "response.done", "response": {"id": "r_unc", "status": "completed"}},
        ],
        on_send=_on_send_b,
    )

    transport = _QueuedProviderTransport([ws_a, ws_b])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport, tool_executor=_SecurityAndBgExecutor())
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai"})
            ready = ws.receive_json()
            assert ready["type"] == "call.ready"
            assert "reply_recommendations" not in ready["tools"]

            # Wait for sensitive + denied tool exchange write-back
            _, wb_sec = _recv_until(ws, "session.write_back")
            assert wb_sec["record_kind"] == "tool_exchange"

            # Verify '__' internal args were STRIPPED and reply_recommendations was NEVER executed!
            assert len(seen_exec_calls) == 1
            assert seen_exec_calls[0]["name"] == "sensitive_tool"
            assert "__double_check_approved" not in seen_exec_calls[0]["args"]
            assert "__resume_no_new_request" not in seen_exec_calls[0]["args"]

            # Now start a response with audio + slow background tool, then BARGE IN!
            ws_a.push({"type": "response.created", "response": {"id": "r_barge"}})
            ws_a.push({
                "type": "response.output_audio_transcript.delta",
                "response_id": "r_barge",
                "item_id": "a_barge",
                "delta": "Working on your request now...",
            })
            ws_a.push({
                "type": "response.function_call_arguments.done",
                "response_id": "r_barge",
                "call_id": "c_bg_barge",
                "name": "slow_bg_tool",
                "arguments": '{"tag": "barge"}',
            })
            ws_a.push({"type": "response.done", "response": {"id": "r_barge", "status": "completed"}})
            _recv_until(ws, "tool.requested")

            # Barge-in interrupt MUST NOT cancel slow_bg_tool!
            ws.send_json({
                "type": "response.interrupt",
                "audio_end_ms": 250,
                "heard_transcript": "Working on",
            })
            _recv_until(ws, "response.interrupted")
            assert bg_state["barge_in_cancelled"] is False

            # Release slow background tool -> completes cleanly and writes paired tool_exchange!
            assert client.portal is not None
            client.portal.call(release_barge_bg.set)
            _, wb_barge_tool = _recv_until(ws, "session.write_back")
            assert wb_barge_tool["record_kind"] == "tool_exchange"
            assert bg_state["barge_in_done"] is True
            assert bg_state["barge_in_cancelled"] is False

            # Now start another slow background tool and HANG UP while it is still running!
            ws_a.push({"type": "response.created", "response": {"id": "r_hang"}})
            ws_a.push({
                "type": "response.function_call_arguments.done",
                "response_id": "r_hang",
                "call_id": "c_bg_hangup",
                "name": "slow_bg_tool",
                "arguments": '{"tag": "hangup"}',
            })
            ws_a.push({"type": "response.done", "response": {"id": "r_hang", "status": "completed"}})
            _recv_until(ws, "tool.requested")

            ws.send_json({"type": "call.end"})
            _, ended_a = _recv_until(ws, "call.ended")
            # Unanswered background tool at hangup is counted in tool_calls_aborted,
            # while persisted message honestly reports status="unknown", cancelled=False, ok=None!
            assert ended_a["tool_calls_aborted"] == 1
            assert bg_state["hangup_cancelled"] is False
            # Let detached task wind down cleanly after call ended
            client.portal.call(release_hangup_bg.set)

        # Verify persisted messages in REAL FlopsDatabase:
        stored = rt_env.database.load_messages(cid, owner_id=uid)
        sens_tool_msg = next(m for m in stored if m.get("tool_call_id") == "c_sens")
        assert json.loads(sens_tool_msg["content"])["error"] == "confirmation_required"
        assert sens_tool_msg["metadata"]["realtime"]["ok"] is False

        hang_tool_msg = next(m for m in stored if m.get("tool_call_id") == "c_bg_hangup")
        hang_body = json.loads(hang_tool_msg["content"])
        assert hang_body["status"] == "unknown"
        assert hang_body["execution_status"] == "unknown"
        assert hang_body["cancelled"] is False
        assert hang_body["retry_safe"] is False
        assert hang_tool_msg["metadata"]["realtime"]["ok"] is None

        # Call B: uncertain wire send -> tool.delivery_uncertain emitted, NO duplicate tool execution!
        exec_count_before_b = len(seen_exec_calls)
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws2:
            ws2.send_json({"type": "call.start", "provider": "openai"})
            assert ws2.receive_json()["type"] == "call.ready"
            _, unc_ev = _recv_until(ws2, "tool.delivery_uncertain")
            assert unc_ev["call_id"] == "c_unc"
            assert unc_ev["delivery_uncertain"] is True
            assert unc_ev["retry_safe"] is False
            ws2.send_json({"type": "call.end"})
            _, ended_b = _recv_until(ws2, "call.ended")
            assert ended_b["tool_calls_uncertain"] == 1
        assert len(seen_exec_calls) == exec_count_before_b + 1


# ── 5. WS security: auth, cookie CSWSH Origin, validation limits, disconnect ──


def test_e2e_ws_security_auth_origin_limits_and_disconnect(rt_env: Any) -> None:
    """Verify WebSocket security gates and abnormal upstream disconnect cleanup."""
    uid = f"u_rt_sec_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_rt_sec_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-test-sec-byok")
    rt_env.create_conv(uid, cid)

    ws_good = _OfflineProviderWS()
    ws_drop = _OfflineProviderWS([
        {"type": "response.created", "response": {"id": "r_drop"}},
        {
            "type": "response.output_audio_transcript.delta",
            "response_id": "r_drop",
            "item_id": "a_drop",
            "delta": "Partial before drop",
        },
    ])
    transport = _QueuedProviderTransport([ws_good, ws_drop])
    realtime_call_manager.configure(transport_factory=transport)

    with TestClient(rt_env.server.app) as client:
        # 1. Missing token -> pre-accept close 4401
        with pytest.raises(WebSocketDisconnect) as exc1:
            with client.websocket_connect(f"/api/ws/realtime/{cid}"):
                pass
        assert exc1.value.code == 4401

        # 2. Invalid token -> pre-accept close 4401
        with pytest.raises(WebSocketDisconnect) as exc2:
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token=bogus"):
                pass
        assert exc2.value.code == 4401

        # 3. Malformed conversation_id -> pre-accept close 4400
        with pytest.raises(WebSocketDisconnect) as exc3:
            with client.websocket_connect(f"/api/ws/realtime/bad:id?access_token={tok}"):
                pass
        assert exc3.value.code == 4400

        # 4. Cookie-authenticated WS with cross-origin Origin -> CSWSH blocked (1008)!
        with pytest.raises(WebSocketDisconnect) as exc4:
            with client.websocket_connect(
                f"/api/ws/realtime/{cid}",
                headers={"Origin": "https://evil.example", "Cookie": f"estore_access_token={tok}"},
            ):
                pass
        assert exc4.value.code == 1008

        # 5. Cookie-authenticated WS with same-host Origin -> accepted!
        with client.websocket_connect(
            f"/api/ws/realtime/{cid}",
            headers={"Origin": "http://testserver", "Cookie": f"estore_access_token={tok}"},
        ) as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            assert ws.receive_json()["type"] == "call.ready"

            # Oversized binary audio chunk (> 256 KiB) -> recoverable error without killing call!
            ws.send_bytes(b"\x00" * (MAX_AUDIO_CHUNK_BYTES + 1))
            _, err = _recv_until(ws, "error")
            assert err["type"] == "error" and err["code"] == "payload_too_large" and err["recoverable"] is True

            # Ping still works cleanly
            ws.send_json({"type": "ping"})
            _, pong = _recv_until(ws, "pong")
            assert pong == {"type": "pong"}

            ws.send_json({"type": "call.end"})
            _recv_until(ws, "call.ended")

        # 6. First frame != call.start -> 4400
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "ping"})
            err = ws.receive_json()
            assert err["code"] == "expected_call_start"
            with pytest.raises(WebSocketDisconnect) as exc6:
                ws.receive_json()
            assert exc6.value.code == 4400

        # 7. Oversized control frame (> 64 KiB) -> 4400
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_text('{"type":"call.start","instructions":"' + ("a" * (MAX_CONTROL_FRAME_BYTES + 100)) + '"}')
            err = ws.receive_json()
            assert err["code"] == "frame_too_large"
            with pytest.raises(WebSocketDisconnect) as exc7:
                ws.receive_json()
            assert exc7.value.code == 4400

        # 8. Upstream abnormal disconnect (1006) -> flushes partial turn & releases mutual exclusion!
        websockets_exc = pytest.importorskip("websockets.exceptions")
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            assert ws.receive_json()["type"] == "call.ready"
            _recv_until(ws, "transcript.assistant.delta")
            ws_drop.push_exc(websockets_exc.ConnectionClosedError(None, None))
            evs, ended = _recv_until(ws, "call.ended")
            assert any(
                e.get("type") == "error"
                and e.get("category") == "transport_closed"
                and e.get("action") == "retry_or_reconnect"
                for e in evs
            )
            assert ended["write_back_count"] >= 1

        assert realtime_call_manager.has_active_call(uid, cid) is False
        stored_drop = rt_env.database.load_messages(cid, owner_id=uid)
        assert any(m.get("content") == "Partial before drop" for m in stored_drop)


# ── 6. Qwen-Omni provider BYOK + conservative history degradation fidelity ──


def test_e2e_qwen_omni_byok_and_history_degradation_fidelity(rt_env: Any) -> None:
    """Verify DashScope BYOK resolution, Qwen-Omni conservative instructions_context
    history replay with fidelity report, and real FlopsDatabase write-back."""
    uid = f"u_rt_qwen_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_rt_qwen_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "dashscope", "sk-dashscope-test-byok")
    rt_env.create_conv(
        uid,
        cid,
        messages=[
            {"role": "user", "content": "Prior Qwen question", "_msg_id": "mq0"},
            {"role": "assistant", "content": "Prior Qwen answer", "_msg_id": "mq1"},
        ],
    )

    def _on_send_qwen(frame: Dict[str, Any], ws: _OfflineProviderWS) -> None:
        if frame.get("type") == "response.create":
            ws.push({"type": "response.created", "response": {"id": "rq1"}})
            ws.push({
                "type": "response.audio_transcript.done",
                "response_id": "rq1",
                "item_id": "aq1",
                "transcript": "Qwen voice reply",
            })
            ws.push({"type": "response.done", "response": {"id": "rq1", "status": "completed"}})

    ws_qwen = _OfflineProviderWS(on_send=_on_send_qwen)
    transport = _QueuedProviderTransport([ws_qwen])
    realtime_call_manager.configure(transport_factory=transport)

    with TestClient(rt_env.server.app) as client:
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "qwen_omni", "enable_tools": False})
            ready = ws.receive_json()
            assert ready["type"] == "call.ready"
            assert ready["provider"] == "qwen_omni"
            assert ready["history_report"]["mode"] == "instructions_context"
            assert ready["history_report"]["degraded_item_count"] == 2

            ws.send_json({"type": "response.create"})
            _recv_until(ws, "response.done")
            ws.send_json({"type": "call.end"})
            _, ended = _recv_until(ws, "call.ended")
            assert ended["provider"] == "qwen_omni"

    stored = rt_env.database.load_messages(cid, owner_id=uid)
    assert stored[-1]["content"] == "Qwen voice reply"
    assert realtime_call_manager.has_active_call(uid, cid) is False
