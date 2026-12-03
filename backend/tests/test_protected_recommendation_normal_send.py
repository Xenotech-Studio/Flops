"""End-to-end tests: adopting encrypted-Agent protected recommendations via normal chat_v2 send.

Covers:
1. Real Desktop Core (RuntimeService + RemoteClient + InputOutbox) -> Real FastAPI server.app
   full flow (>8s model latency, transport-pubkey K_agent wrapping, plaintext audit of SQLite/WAL/Redis/InputOutbox,
   idempotency, historical sealed turn continuity without plaintext prompt leakage, mid-run revocation).
2. Pre-enqueue revocation, unbind, rebind to another encrypted Agent, key rotation, offer expiry,
   malformed adoption payloads, and /send_queue bypass rejection (400/409).
3. Enqueue-to-deliver revocation/rebind races at both _spawn_send_queue_drain_run and durable_input.deliver.
4. Concurrent/rapid duplicate adoption (different client_msg_ids) and new chat_v2 vs legacy POST /protected-replies
   mutual serialization under _chat_start_gate.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
import redis
from fastapi.testclient import TestClient

from agent.conversation_system import durable_input, protected_reply, reply_recommendations
from agent.conversation_system.data import inbound
from agent.conversation_system.protected_reply_envelope import ReplyScope, open_envelope, seal
from agent.conversation_system.store import patch_conversation_root_meta
from agent.identity_system.storage import _agent_record_key
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk, ToolCallStreamChunk

ROOT = Path(__file__).resolve().parents[2]
DESKTOP_ROOT = ROOT / "FlopsDesktop"
for _p in (ROOT, DESKTOP_ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def _parse_sse_frames(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for raw in text.split("\n\n"):
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        payload = line.removeprefix("data:").strip()
        if payload:
            frames.append(json.loads(payload))
    return frames


def _assert_no_plaintext_in_storage(
    backing: Any, protected_db_path: Path, secret: str,
) -> None:
    needle = secret.encode("utf-8")
    for candidate in (
        protected_db_path,
        Path(str(protected_db_path) + "-wal"),
        Path(str(protected_db_path) + "-shm"),
    ):
        if candidate.exists():
            assert needle not in candidate.read_bytes(), f"Plaintext leaked into {candidate}"
    for key in backing.keys("*"):
        ktype = backing.type(key)
        ktype_s = ktype.decode() if isinstance(ktype, bytes) else str(ktype)
        if ktype_s == "string":
            raw = backing.get(key) or b""
            assert needle not in (raw if isinstance(raw, bytes) else str(raw).encode()), f"Plaintext leaked into Redis key {key}"
        elif ktype_s == "hash":
            for v in backing.hvals(key):
                assert needle not in (v if isinstance(v, bytes) else str(v).encode()), f"Plaintext leaked into Redis hash {key}"
        elif ktype_s == "list":
            for v in backing.lrange(key, 0, -1):
                assert needle not in (v if isinstance(v, bytes) else str(v).encode()), f"Plaintext leaked into Redis list {key}"


def _setup_test_server(
    monkeypatch: pytest.MonkeyPatch,
    uid: str,
    model: Any,
):
    import server
    from agent.llm_system import user_provider_keys
    from agent.tools import chat_dispatch
    from subsystems.auth_system.current_user import get_current_user_id

    backing = redis.Redis(db=7)
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _: None)
    monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: uid)
    server.startup_event()
    monkeypatch.setattr(chat_dispatch, "_llm_stream_client", model)
    user_provider_keys.set_user_provider_key(uid, "deepseek", "sk-synthetic-rec-adopt")
    return server, backing


def _seed_encrypted_agent(backing: Any, uid: str, agent_id: str, *, key_revision: str = "rev-1") -> None:
    backing.set(
        _agent_record_key(uid, agent_id),
        json.dumps({
            "encrypted": True,
            "k_agent_blob": f"synthetic-k-agent-envelope-{key_revision}",
            "key_revision": key_revision,
            "created_at": "synthetic",
        }),
    )


def _wire_core_to_testclient(
    monkeypatch: pytest.MonkeyPatch,
    tc: TestClient,
    uid: str,
    agent_keys: dict[str, bytes],
    tmp_path: Path,
):
    """Build a real Desktop Core RuntimeService talking over HTTP to real FastAPI server.app."""
    from python_core.client import remote as core_remote_mod, srp_client
    from python_core.shared import http as core_http_mod
    from python_core.shared.config.errors import RuntimeErrorResponse
    from python_core.shared.service.runtime_service import RuntimeService

    outbox_path = tmp_path / "core_input_outbox.sqlite"
    monkeypatch.setenv("FLOPS_INPUT_OUTBOX_PATH", str(outbox_path))

    class _UrllibBridgeResponse:
        def __init__(self, resp: httpx.Response):
            self._resp = resp
            self._buf = io.BytesIO(resp.content)
            self.status = resp.status_code
            self.headers = resp.headers

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

        def __iter__(self):
            return iter(self._buf)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def bridge_open_business(req: Any, timeout: Any = 30) -> Any:
        parsed = urlsplit(req.full_url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        method = req.get_method() if hasattr(req, "get_method") else "GET"
        headers = dict(req.header_items()) if hasattr(req, "header_items") else {}
        data = req.data if hasattr(req, "data") else None
        resp = tc.request(method, path, headers=headers, content=data)
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                req.full_url,
                resp.status_code,
                resp.reason_phrase,
                resp.headers,  # type: ignore[arg-type]
                io.BytesIO(resp.content),
            )
        return _UrllibBridgeResponse(resp)

    def bridge_request_json(
        base_url: str,
        path: str,
        *,
        method: str = "GET",
        payload: Any = None,
        headers: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: int = 30,
        **_kwargs: Any,
    ) -> Any:
        merged_headers = {**(headers or {}), **(extra_headers or {})}
        resp = tc.request(method, path, headers=merged_headers, json=payload)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                detail = body.get("detail", resp.text)
            except Exception:
                detail = resp.text
            raise RuntimeErrorResponse(resp.status_code, str(detail))
        return resp.json()

    monkeypatch.setattr(core_remote_mod, "open_business", bridge_open_business)
    if hasattr(core_remote_mod, "request_json"):
        monkeypatch.setattr(core_remote_mod, "request_json", bridge_request_json)
    monkeypatch.setattr(core_http_mod, "request_json", bridge_request_json)
    monkeypatch.setattr(srp_client, "request_json", bridge_request_json)
    srp_client.reset_transport_pubkey_cache()
    monkeypatch.setattr(
        srp_client,
        "derive_kagent_from_blob",
        lambda blob, _kuser: agent_keys[next(
            aid for aid in agent_keys
            if aid in str(blob) or len(agent_keys) == 1
        )],
    )

    session = SimpleNamespace(
        user_id=uid,
        device_id="synthetic-core-device",
        server_base_url="http://testserver",
        access_token="synthetic-core-token",
        k_user_base64=base64.b64encode(b"u" * 32).decode(),
    )
    service = RuntimeService.__new__(RuntimeService)
    service._load_session_or_raise = lambda: session  # type: ignore[method-assign]
    service.client_remote = core_remote_mod.ClientRemote()
    service._kconv_cache = {}
    service._kagent_cache = {}
    service._conv_meta_cache = {}
    service._resolve_kconv_for_conv = lambda _s, _cid: None  # type: ignore[method-assign]
    service._resolve_kagent_for_conv = lambda _s, cid: (  # type: ignore[method-assign]
        agent_keys.get(
            str(
                (tc.get(f"/api/conversations/{cid}/meta").json() or {}).get("bound_agent_id") or ""
            )
        )
    )
    service._resolve_flops_ref_keys = lambda _s, _cid, _refs: {}  # type: ignore[method-assign]
    service._open_agent_run_events = lambda _s, _cid, it: it  # type: ignore[method-assign]
    return service, session, outbox_path


def test_core_to_server_adopted_protected_recommendation_e2e_over_8s_and_storage_audit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    """Real Core RuntimeService -> Real FastAPI server.app full lifecycle (>8s), rest/Redis/Outbox audit,
    historical sealed turn continuity without plaintext prompt leakage, idempotency, and mid-run revocation."""
    from infra import sqlite
    from python_core.client.input_outbox import InputOutbox

    uid = "synthetic-rec-adopt-e2e-user"
    agent_id = "synthetic-rec-adopt-e2e-agent"
    agent_key = b"a" * 32
    secret_suggestion = "Check encrypted agent config safely"
    second_suggestion = "Follow up after normal turn"
    legacy_secret_q = "legacy protected question never in plaintext prompt"
    legacy_secret_a = "legacy protected answer never in plaintext prompt"

    chat_calls: list[dict[str, Any]] = []
    slow_next_chat = {"delay": 0.0}
    revoke_mid_run = {"enabled": False, "cid": ""}

    class SyntheticModel:
        async def acompletion(self, **request: Any):
            if reply_recommendations.RECOMMENDATION_MODEL_KWARG in request and request.get("tools"):
                suggestion = second_suggestion if len(chat_calls) >= 2 else secret_suggestion

                async def rec_stream():
                    yield ToolCallStreamChunk(
                        index=0,
                        id="suggest",
                        name=reply_recommendations.TOOL_NAME,
                        arguments_delta=json.dumps({"common_ids": [], "custom_reply": suggestion}),
                    )
                    yield FinishStreamChunk("tool_calls", {})

                return rec_stream()

            msgs = list(request.get("messages") or [])
            last_user = next(
                (str(m.get("content") or "") for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"),
                "",
            )
            chat_calls.append({"user": last_user, "messages": msgs})
            delay = slow_next_chat["delay"]
            slow_next_chat["delay"] = 0.0

            async def chat_stream():
                if delay > 0:
                    await asyncio.sleep(delay)
                if revoke_mid_run["enabled"]:
                    assert patch_conversation_root_meta(
                        backing, f"conversation:{uid}:{revoke_mid_run['cid']}", {"bound_agent_id": ""},
                    )
                yield TextStreamChunk(f"Normal chat reply to: {last_user}")
                yield FinishStreamChunk("stop", {})

            return chat_stream()

    server, backing = _setup_test_server(monkeypatch, uid, SyntheticModel())
    headers = {"X-Flops-Device-Id": "synthetic-core-device"}

    with TestClient(server.app) as tc:
        service, session, outbox_path = _wire_core_to_testclient(
            monkeypatch, tc, uid, {agent_id: agent_key}, tmp_path,
        )
        created = tc.post("/api/conversations", json={"encrypted": False}, headers=headers)
        assert created.status_code == 200
        cid = created.json()["id"]
        _seed_encrypted_agent(backing, uid, agent_id, key_revision="rev-1")
        assert patch_conversation_root_meta(
            backing, f"conversation:{uid}:{cid}", {"encrypted": False, "bound_agent_id": agent_id, "agent_binding_revision": "bind-1"},
        )

        # 1. Initial normal chat_v2 run via Core produces an encrypted protected recommendation offer.
        _, _, init_events = service.prepare_chat_stream({
            "conversation_id": cid,
            "message": "Hello encrypted agent",
            "client_msg_id": "cmid-e2e-initial-1",
        })
        assert any(ev.get("done") for ev in list(init_events))

        # Core protected_reply(snapshot) fetches and decrypts the real offer.
        core_snap: dict[str, Any] = {}
        for _ in range(80):
            core_snap = service.protected_reply({"conversation_id": cid, "operation": "snapshot"})
            if core_snap.get("offer"):
                break
            time.sleep(0.05)

        offer = core_snap.get("offer")
        assert isinstance(offer, dict)
        assert offer["options"] == [secret_suggestion]
        scope = ReplyScope(**offer["scope"])

        # Audit: NO plaintext of unadopted recommendation in protected-replies SQLite/WAL/SHM or Redis.
        _assert_no_plaintext_in_storage(backing, protected_reply.store().path, secret_suggestion)

        # Seed a historical sealed turn to verify read-only continuity without plaintext prompt leakage.
        storage = protected_reply.store()
        hist_turn = "legacy-sealed-turn-e2e"
        hist_in = seal(
            agent_key, scope, "edited-input", hist_turn,
            {"text": legacy_secret_q, "options_id": offer["options_id"]},
        )
        hist_out = seal(
            agent_key, scope, "assistant-result", hist_turn,
            {"text": legacy_secret_a},
        )
        with storage._connect() as db:
            db.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?, ?, 'complete')",
                (storage._scope(scope), hist_turn, offer["options_id"], hist_in, hist_out),
            )

        # 2. Adopt decrypted recommendation (edited) via real Core prepare_chat_stream (>8s model delay).
        adopted_text = f"{offer['options'][0]} and run checks"
        adoption = {"scope": offer["scope"], "options_id": offer["options_id"]}
        slow_next_chat["delay"] = 8.2
        started = time.monotonic()
        _, _, adopted_stream = service.prepare_chat_stream({
            "conversation_id": cid,
            "message": adopted_text,
            "client_msg_id": "cmid-e2e-adopted-1",
            "protected_recommendation_adoption": adoption,
        })
        adopted_events = list(adopted_stream)
        elapsed = time.monotonic() - started
        assert elapsed >= 8.1
        assert any(ev.get("type") == "input_accepted" for ev in adopted_events)
        assert any(adopted_text in str(ev.get("content") or "") for ev in adopted_events)
        assert any(ev.get("done") for ev in adopted_events)

        # Audit: protected adoption NEVER entered plaintext Core InputOutbox.
        outbox_scope = f"{session.server_base_url}:{session.user_id}:{cid}"
        assert InputOutbox(outbox_path).list(outbox_scope) == []
        assert adopted_text.encode() not in outbox_path.read_bytes()

        # Verify canonical messages landed cleanly AND historical sealed turn did NOT leak into prompt/messages.
        rows = sqlite.get_conn().execute(
            "SELECT role, content FROM messages WHERE conversation_id=? AND is_canonical=1 ORDER BY msg_index",
            (cid,),
        ).fetchall()
        assert [(r["role"], r["content"]) for r in rows] == [
            ("user", "Hello encrypted agent"),
            ("assistant", "Normal chat reply to: Hello encrypted agent"),
            ("user", adopted_text),
            ("assistant", f"Normal chat reply to: {adopted_text}"),
        ]
        prompt_dump = json.dumps(chat_calls[-1]["messages"], ensure_ascii=False)
        assert legacy_secret_q not in prompt_dump
        assert legacy_secret_a not in prompt_dump

        # Old offer invalidated -> replaced by new encrypted offer; historical sealed turn remains visible in Core snapshot.
        next_snap: dict[str, Any] = {}
        for _ in range(80):
            next_snap = service.protected_reply({"conversation_id": cid, "operation": "snapshot"})
            if isinstance(next_snap.get("offer"), dict) and next_snap["offer"]["options_id"] != offer["options_id"]:
                break
            time.sleep(0.05)

        assert next_snap["offer"]["options"] == [second_suggestion]
        assert next_snap["messages"] == [
            {"turn_id": hist_turn, "role": "user", "text": legacy_secret_q},
            {"turn_id": hist_turn, "role": "assistant", "text": legacy_secret_a},
        ]

        # 3. Idempotent retry with SAME client_msg_id + same adoption succeeds without duplicate message or extra LLM call.
        calls_before = len(chat_calls)
        _, _, retry_stream = service.prepare_chat_stream({
            "conversation_id": cid,
            "message": adopted_text,
            "client_msg_id": "cmid-e2e-adopted-1",
            "protected_recommendation_adoption": adoption,
        })
        assert any(ev.get("type") == "input_accepted" for ev in list(retry_stream))
        assert len(chat_calls) == calls_before
        assert sqlite.get_conn().execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1", (cid,),
        ).fetchone()[0] == 4

        # 4. Missing k_agent_wire fails closed (400).
        missing_key = tc.post(
            f"/api/conversations/{cid}/chat_v2",
            headers=headers,
            json={"message": "missing key", "client_msg_id": "cmid-no-key", "device_id": headers["X-Flops-Device-Id"]},
        )
        assert missing_key.status_code == 400

        # 5. Mid-run revocation aborts assistant persistence and immediately hides snapshot + historical turns.
        revoke_mid_run["enabled"] = True
        revoke_mid_run["cid"] = cid
        _, _, revoked_stream = service.prepare_chat_stream({
            "conversation_id": cid,
            "message": second_suggestion,
            "client_msg_id": "cmid-e2e-midrun-revoke",
            "protected_recommendation_adoption": {
                "scope": next_snap["offer"]["scope"],
                "options_id": next_snap["offer"]["options_id"],
            },
        })
        list(revoked_stream)
        rows_after = sqlite.get_conn().execute(
            "SELECT role, content FROM messages WHERE conversation_id=? AND is_canonical=1 ORDER BY msg_index",
            (cid,),
        ).fetchall()
        assert not any(
            r["role"] == "assistant" and second_suggestion in str(r["content"] or "")
            for r in rows_after
        )
        assert tc.get(f"/api/conversations/{cid}/protected-replies/snapshot").json() == {}
        after_snap = service.protected_reply({"conversation_id": cid, "operation": "snapshot"})
        assert after_snap.get("eligible") is False
        assert after_snap.get("offer") is None
        assert not after_snap.get("messages")


def test_protected_adoption_rejects_pre_enqueue_revocation_rebind_expiry_and_send_queue_bypass(
    monkeypatch: pytest.MonkeyPatch,
):
    """Pre-enqueue unbind, rebind to Agent B, key rotation, offer expiry, malformed adoption,
    and /send_queue bypass must all fail closed with 400/409 and zero writes to inbound/messages."""
    from infra import sqlite

    uid = "synthetic-rec-precheck-user"
    agent_a = "synthetic-rec-precheck-agent-a"
    agent_b = "synthetic-rec-precheck-agent-b"
    key_a = b"a" * 32
    key_b = b"b" * 32

    class SimpleModel:
        async def acompletion(self, **request: Any):
            if reply_recommendations.RECOMMENDATION_MODEL_KWARG in request and request.get("tools"):
                async def rec():
                    yield ToolCallStreamChunk(
                        index=0, id="s", name=reply_recommendations.TOOL_NAME,
                        arguments_delta=json.dumps({"common_ids": [], "custom_reply": "Sensitive option"}),
                    )
                    yield FinishStreamChunk("tool_calls", {})
                return rec()

            async def chat():
                yield TextStreamChunk("ok")
                yield FinishStreamChunk("stop", {})
            return chat()

    server, backing = _setup_test_server(monkeypatch, uid, SimpleModel())

    async def scenario() -> None:
        headers = {"X-Flops-Device-Id": "synthetic-precheck-dev"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver",
        ) as client:
            cid = (await client.post("/api/conversations", json={}, headers=headers)).json()["id"]
            _seed_encrypted_agent(backing, uid, agent_a, key_revision="rev-a1")
            _seed_encrypted_agent(backing, uid, agent_b, key_revision="rev-b1")
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_a, "agent_binding_revision": "bind-a1"},
            )
            init = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "seed",
                    "client_msg_id": "cmid-precheck-seed",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(key_a),
                },
            )
            init.raise_for_status()

            offer: dict[str, Any] = {}
            for _ in range(80):
                snap = (await client.get(f"/api/conversations/{cid}/protected-replies/snapshot")).json()
                if snap.get("offer"):
                    offer = snap["offer"]
                    break
                await asyncio.sleep(0.05)
            assert offer
            adoption = {"scope": offer["scope"], "options_id": offer["options_id"]}

            def counts() -> tuple[int, int]:
                c = sqlite.get_conn()
                inb = c.execute("SELECT COUNT(*) FROM conversation_inbound WHERE conversation_id=?", (cid,)).fetchone()[0]
                msg = c.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1", (cid,)).fetchone()[0]
                return inb, msg

            base_inb, base_msg = counts()

            # 1. Malformed adoption payload -> 400
            bad = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Sensitive option",
                    "client_msg_id": "cmid-bad-shape",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(key_a),
                    "protected_recommendation_adoption": {"scope": offer["scope"], "options_id": "wrong-id"},
                },
            )
            assert bad.status_code == 400
            assert counts() == (base_inb, base_msg)

            # 2. Direct /send_queue bypass with protected_recommendation_adoption -> 409,
            #    EVEN WHEN an external HTTP caller spoofs "_direct_input": True!
            for spoof_direct in (False, True):
                sq_body: dict[str, Any] = {
                    "message": "Sensitive option",
                    "client_msg_id": f"cmid-sq-bypass-{spoof_direct}",
                    "protected_recommendation_adoption": adoption,
                }
                if spoof_direct:
                    sq_body["_direct_input"] = True
                sq_bypass = await client.post(
                    f"/api/conversations/{cid}/send_queue",
                    headers=headers,
                    json=sq_body,
                )
                assert sq_bypass.status_code == 409
                assert counts() == (base_inb, base_msg)

            # 3. Unbind Agent A before arrival -> 409, zero writes
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": ""},
            )
            unbound_resp = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Sensitive option",
                    "client_msg_id": "cmid-unbound",
                    "device_id": headers["X-Flops-Device-Id"],
                    "protected_recommendation_adoption": adoption,
                },
            )
            assert unbound_resp.status_code == 409
            assert counts() == (base_inb, base_msg)

            # 4. Rebind to encrypted Agent B -> 409, zero writes
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_b, "agent_binding_revision": "bind-b1"},
            )
            rebound_resp = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Sensitive option",
                    "client_msg_id": "cmid-rebound-b",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(key_b),
                    "protected_recommendation_adoption": adoption,
                },
            )
            assert rebound_resp.status_code == 409
            assert counts() == (base_inb, base_msg)

            # 5. Restore Agent A with rotated key_revision -> 409, zero writes
            _seed_encrypted_agent(backing, uid, agent_a, key_revision="rev-a2")
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_a, "agent_binding_revision": "bind-a1"},
            )
            rotated_resp = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Sensitive option",
                    "client_msg_id": "cmid-key-rotated",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(key_a),
                    "protected_recommendation_adoption": adoption,
                },
            )
            assert rotated_resp.status_code == 409
            assert counts() == (base_inb, base_msg)

            # 6. Restore original revision, then expire offer in ProtectedReplyStore -> 409, zero writes
            _seed_encrypted_agent(backing, uid, agent_a, key_revision="rev-a1")
            storage = protected_reply.store()
            with storage._connect() as db:
                db.execute("UPDATE offers SET expires=? WHERE id=?", (time.time() - 5.0, offer["options_id"]))
            expired_resp = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Sensitive option",
                    "client_msg_id": "cmid-expired",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(key_a),
                    "protected_recommendation_adoption": adoption,
                },
            )
            assert expired_resp.status_code == 409
            assert counts() == (base_inb, base_msg)

    asyncio.run(scenario())


def test_enqueue_to_deliver_revocation_and_rebind_races_cancel_without_writing_messages(
    monkeypatch: pytest.MonkeyPatch,
):
    """If the encrypted Agent is unbound or rebound BETWEEN enqueue_send_message and
    _spawn_send_queue_drain_run OR durable_input.deliver, the queued input MUST be cancelled
    with zero rows written to messages and zero LLM calls."""
    from infra import sqlite

    uid = "synthetic-rec-race-user"
    agent_a = "synthetic-rec-race-agent-a"
    agent_b = "synthetic-rec-race-agent-b"
    key_a = b"a" * 32
    key_b = b"b" * 32
    llm_calls = 0

    class CountingModel:
        async def acompletion(self, **request: Any):
            nonlocal llm_calls
            llm_calls += 1
            async def chat():
                yield TextStreamChunk("should not run")
                yield FinishStreamChunk("stop", {})
            return chat()

    server, backing = _setup_test_server(monkeypatch, uid, CountingModel())

    async def scenario() -> None:
        headers = {"X-Flops-Device-Id": "synthetic-race-dev"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver",
        ) as client:
            cid = (await client.post("/api/conversations", json={}, headers=headers)).json()["id"]
            _seed_encrypted_agent(backing, uid, agent_a, key_revision="rev-1")
            _seed_encrypted_agent(backing, uid, agent_b, key_revision="rev-1")
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_a, "agent_binding_revision": "bind-a"},
            )
            expected_a = protected_reply.binding(backing, uid, cid)
            assert expected_a is not None and expected_a[:2] == (agent_a, "bind-a")

            # Race A: protected adoption enqueued with expected_agent_binding, then rebound to Agent B BEFORE _spawn_send_queue_drain_run.
            accepted_a = await server._enqueue_send_message_internal(
                cid,
                {
                    "message": "Adopted text must not drain into Agent B",
                    "client_msg_id": "cmid-race-drain",
                },
                uid,
                headers["X-Flops-Device-Id"],
                from_chat_stream=True,
                expected_agent_binding=expected_a,
            )
            assert accepted_a["receipt"]["state"] == "pending"

            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_b, "agent_binding_revision": "bind-b"},
            )
            await server._spawn_send_queue_drain_run(
                uid, cid, None, server._wrap_kconv_wire(key_b),
            )
            rec_a = inbound.get(uid, cid, "cmid-race-drain")
            assert rec_a is not None and rec_a["state"] == "cancelled"
            # Cancelled revoked adoption must also scrub payload from conversation_inbound.
            raw_payload_a = sqlite.get_conn().execute(
                "SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?",
                (uid, cid, "cmid-race-drain"),
            ).fetchone()["payload"]
            assert raw_payload_a == "{}"
            assert llm_calls == 0
            assert sqlite.get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1", (cid,),
            ).fetchone()[0] == 0

            # Race B: protected adoption enqueued under Agent B, then unbound right BEFORE durable_input.deliver executes.
            expected_b = protected_reply.binding(backing, uid, cid)
            assert expected_b is not None and expected_b[:2] == (agent_b, "bind-b")
            await server._enqueue_send_message_internal(
                cid,
                {
                    "message": "Adopted text must not deliver after unbind",
                    "client_msg_id": "cmid-race-deliver",
                },
                uid,
                headers["X-Flops-Device-Id"],
                from_chat_stream=True,
                expected_agent_binding=expected_b,
            )
            item = inbound.next_input(uid, cid, client_msg_id="cmid-race-deliver")
            assert item is not None
            session = await server.runtime.load_session(cid, owner_id=uid, create_if_missing=False)
            assert session is not None

            # Unbind Agent B before deliver().
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": ""},
            )
            delivered = durable_input.deliver(item, session=session, key=None, redis=backing, run_id="run-race")
            assert delivered == []
            rec_b = inbound.get(uid, cid, "cmid-race-deliver")
            assert rec_b is not None and rec_b["state"] == "cancelled"
            raw_payload_b = sqlite.get_conn().execute(
                "SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?",
                (uid, cid, "cmid-race-deliver"),
            ).fetchone()["payload"]
            assert raw_payload_b == "{}"
            assert sqlite.get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1", (cid,),
            ).fetchone()[0] == 0
            assert llm_calls == 0

            # Ordinary (non-adoption) user message under encrypted Agent A MUST NOT carry _expected_agent_binding!
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_a, "agent_binding_revision": "bind-a2"},
            )
            ordinary_resp = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Ordinary user typed message",
                    "client_msg_id": "cmid-ordinary-no-binding",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(key_a),
                },
            )
            assert ordinary_resp.status_code == 200
            ordinary_payload = json.loads(
                sqlite.get_conn().execute(
                    "SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?",
                    (uid, cid, "cmid-ordinary-no-binding"),
                ).fetchone()["payload"]
            )
            assert "_expected_agent_binding" not in ordinary_payload

    asyncio.run(scenario())


def test_concurrent_duplicate_adoption_and_legacy_protected_reply_serialization(
    monkeypatch: pytest.MonkeyPatch,
):
    """Concurrent adoptions of the same offer (different client_msg_ids) AND concurrent
    new chat_v2 adoption vs legacy POST /protected-replies must serialize under _chat_start_gate
    so at most one succeeds."""
    from infra import sqlite

    uid = "synthetic-rec-conc-user"
    agent_id = "synthetic-rec-conc-agent"
    agent_key = b"c" * 32
    chat_calls = 0

    class SlowOnceModel:
        async def acompletion(self, **request: Any):
            nonlocal chat_calls
            if reply_recommendations.RECOMMENDATION_MODEL_KWARG in request and request.get("tools"):
                async def rec():
                    yield ToolCallStreamChunk(
                        index=0, id="s", name=reply_recommendations.TOOL_NAME,
                        arguments_delta=json.dumps({"common_ids": [], "custom_reply": "Only adopt once"}),
                    )
                    yield FinishStreamChunk("tool_calls", {})
                return rec()

            chat_calls += 1
            async def chat():
                await asyncio.sleep(0.15)
                yield TextStreamChunk(f"Reply #{chat_calls}")
                yield FinishStreamChunk("stop", {})
            return chat()

    server, backing = _setup_test_server(monkeypatch, uid, SlowOnceModel())

    async def scenario() -> None:
        headers = {"X-Flops-Device-Id": "synthetic-conc-dev"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver",
        ) as client:
            cid = (await client.post("/api/conversations", json={}, headers=headers)).json()["id"]
            _seed_encrypted_agent(backing, uid, agent_id, key_revision="rev-c1")
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_id, "agent_binding_revision": "bind-c1"},
            )
            init = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "seed",
                    "client_msg_id": "cmid-conc-seed",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(agent_key),
                },
            )
            init.raise_for_status()

            offer: dict[str, Any] = {}
            for _ in range(80):
                snap = (await client.get(f"/api/conversations/{cid}/protected-replies/snapshot")).json()
                if snap.get("offer"):
                    offer = snap["offer"]
                    break
                await asyncio.sleep(0.05)
            assert offer
            adoption = {"scope": offer["scope"], "options_id": offer["options_id"]}

            # 1. Two concurrent chat_v2 adoptions with DIFFERENT client_msg_ids -> exactly 1 succeeds (200), 1 gets 409.
            def post_adopt(cmid: str):
                return client.post(
                    f"/api/conversations/{cid}/chat_v2",
                    headers=headers,
                    json={
                        "message": "Only adopt once",
                        "client_msg_id": cmid,
                        "device_id": headers["X-Flops-Device-Id"],
                        "k_agent_wire": server._wrap_kconv_wire(agent_key),
                        "protected_recommendation_adoption": adoption,
                    },
                )

            r1, r2 = await asyncio.gather(post_adopt("cmid-conc-1"), post_adopt("cmid-conc-2"))
            statuses = sorted([r1.status_code, r2.status_code])
            assert statuses == [200, 409], f"Expected [200, 409], got {statuses}"
            adopted_user_rows = sqlite.get_conn().execute(
                "SELECT content FROM messages WHERE conversation_id=? AND is_canonical=1 AND role='user'",
                (cid,),
            ).fetchall()
            assert [r["content"] for r in adopted_user_rows] == ["seed", "Only adopt once"]

            # Wait for fresh offer from the winning turn, then race new chat_v2 adoption vs legacy POST /protected-replies.
            offer2: dict[str, Any] = {}
            for _ in range(80):
                snap = (await client.get(f"/api/conversations/{cid}/protected-replies/snapshot")).json()
                if isinstance(snap.get("offer"), dict) and snap["offer"]["options_id"] != offer["options_id"]:
                    offer2 = snap["offer"]
                    break
                await asyncio.sleep(0.05)
            assert offer2
            scope2 = ReplyScope(**offer2["scope"])
            legacy_body = {
                "scope": offer2["scope"],
                "options_id": offer2["options_id"],
                "turn_id": "legacy-race-turn-1",
                "ciphertext": seal(
                    agent_key, scope2, "edited-input", "legacy-race-turn-1",
                    {"text": "Only adopt once", "options_id": offer2["options_id"]},
                ),
                "key_wire": server._wrap_kconv_wire(agent_key),
            }
            new_req = client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "Only adopt once",
                    "client_msg_id": "cmid-conc-vs-legacy",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(agent_key),
                    "protected_recommendation_adoption": {
                        "scope": offer2["scope"],
                        "options_id": offer2["options_id"],
                    },
                },
            )
            legacy_req = client.post(
                f"/api/conversations/{cid}/protected-replies",
                headers=headers,
                json=legacy_body,
            )
            new_resp, legacy_resp = await asyncio.gather(new_req, legacy_req)
            legacy_state = legacy_resp.json().get("state")
            # Exactly one wins: either new chat_v2 wins (200) and legacy is revoked/busy,
            # OR legacy wins (accepted) and new chat_v2 gets 409.
            if new_resp.status_code == 200:
                assert legacy_state in {"revoked", "busy"}
            else:
                assert new_resp.status_code == 409
                assert legacy_state in {"accepted", "pending", "complete"}

    asyncio.run(scenario())
