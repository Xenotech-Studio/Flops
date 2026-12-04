"""Guard tests for unified external_wait queue, standard run wake, and protection boundaries."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid

import pytest

import server
from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto, receipt_key_for_agent
from agent.conversation_system.protected_reply import RunAuthorization, binding as agent_binding
from agent.conversation_system.store import (
    create_empty_conversation,
    drain_pending_task_events,
    has_wakeable_pending_task_events,
    push_pending_task_event_once,
)
from agent.conversation_system.task_events import project_agent_wait_notification, task_event_injection_sse
from agent.identity_system.storage import set_agent_profile
from flops_agent.crypto.aes import aes_gcm_encrypt
from infra.sqlite import get_conn
from subsystems.external_wait_system import api as xapi, data as xdata, service as xservice


def _seal_agent_receipt(
    agent_key: bytes, *, cid: str, aid: str, origin: str, phase: str, binding_id: str,
    notification: dict[str, str], binding_rev: str, key_rev: str,
) -> str:
    binding = {"conversationId": cid, "agentId": aid, "origin": origin, "phase": phase, "id": binding_id}
    key = receipt_key_for_agent(agent_key, binding)
    raw = json.dumps({
        **binding,
        "notification": notification,
        "agentBindingRevision": binding_rev,
        "agentKeyRevision": key_rev,
    }, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(aes_gcm_encrypt(raw, key)).decode("ascii")


def test_agent_protected_registration_and_completion_set_wake_true_and_heartbeat_never_wakes():
    uid = "u_xwait_" + uuid.uuid4().hex[:8]
    cid = "c_xwait_" + uuid.uuid4().hex[:8]
    aid = "agent_enc_" + uuid.uuid4().hex[:6]
    origin = "https://tasks.example.test"
    agent_key = secrets.token_bytes(32)
    now = time.time()

    reg_ct = _seal_agent_receipt(
        agent_key, cid=cid, aid=aid, origin=origin, phase="registered", binding_id="req-1",
        notification={"title": "登记标题", "agentText": "登记上下文"},
        binding_rev="initial", key_rev="kr1",
    )
    view, events = xservice.authorize(
        uid,
        {
            "mode": "frontend", "conversation_id": cid, "origin": origin, "request_id": "req-1",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_agent_id": aid,
            "notification_agent_ciphertext": reg_ct,
        },
        encrypted=True, now=now,
        probe=lambda _u, _c: aid,
        notification_binding_revision=(aid, "initial", "kr1"),
    )
    wid = view["wait_id"]
    assert events == [f"xwait:{wid}:registered"]
    reg_outbox = xdata.outbox_get(events[0])
    assert reg_outbox is not None and reg_outbox["wake"] is True
    assert "登记标题" not in json.dumps(reg_outbox, ensure_ascii=False)
    assert "登记上下文" not in json.dumps(reg_outbox, ensure_ascii=False)

    # Heartbeat only renews lease, produces 0 outbox events
    hb_view, hb_events = xservice.heartbeat(wid, None, {"progress": {"percent": 50}}, now=now + 15, user_id=uid)
    assert hb_view["state"] == "active"
    assert hb_events == []

    # Business completion produces wake=True outbox event
    done_ct = _seal_agent_receipt(
        agent_key, cid=cid, aid=aid, origin=origin, phase="terminal", binding_id=wid,
        notification={"title": "完成标题", "agentText": "完成上下文"},
        binding_rev="initial", key_rev="kr1",
    )
    done_view, done_events = xservice.complete(
        wid, None,
        {
            "completion_id": "c1", "outcome": "failed",
            "notification_agent_id": aid, "notification_agent_ciphertext": done_ct,
        },
        now=now + 30, user_id=uid, probe=lambda _u, _c: aid,
    )
    assert done_view["state"] == "failed"
    assert done_events == [f"xwait:{wid}:terminal"]
    done_outbox = xdata.outbox_get(done_events[0])
    assert done_outbox is not None and done_outbox["wake"] is True
    assert "完成标题" not in json.dumps(done_outbox, ensure_ascii=False)
    assert "完成上下文" not in json.dumps(done_outbox, ensure_ascii=False)


def test_expiry_and_revoke_stay_wake_false_and_wire_keys_never_persist():
    uid = "u_xwait_" + uuid.uuid4().hex[:8]
    cid = "c_xwait_" + uuid.uuid4().hex[:8]
    origin = "https://tasks.example.test"
    now = time.time()

    body = {
        "mode": "frontend", "conversation_id": cid, "origin": origin, "request_id": "req-wire",
        "title": "网站任务", "lease_seconds": 30, "max_duration_seconds": 120,
        "k_conv_wire": "ONE_SHOT_KCONV_WIRE", "k_agent_wire": "ONE_SHOT_KAGENT_WIRE",
    }
    kcw, kaw = xapi._pop_wire_keys(body)  # pyright: ignore[reportPrivateUsage]
    assert (kcw, kaw) == ("ONE_SHOT_KCONV_WIRE", "ONE_SHOT_KAGENT_WIRE")
    assert "k_conv_wire" not in body and "k_agent_wire" not in body

    v1, _ = xservice.authorize(uid, body, encrypted=False, now=now, probe=lambda _u, _c: False)
    w1 = v1["wait_id"]
    # Lease expiry -> wake=False
    expired_events = xdata.sweep(now + 31)
    assert f"xwait:{w1}:terminal" in expired_events
    exp_box = xdata.outbox_get(f"xwait:{w1}:terminal")
    assert exp_box is not None and exp_box["wake"] is False

    # Revoke -> wake=False
    v2, _ = xservice.authorize(
        uid, {**body, "request_id": "req-rev"}, encrypted=False, now=now, probe=lambda _u, _c: False,
    )
    w2 = v2["wait_id"]
    rev_view, rev_events = xdata.revoke(user_id=uid, wait_id=w2, now=now + 1)
    assert rev_view["state"] == "revoked"
    rev_box = xdata.outbox_get(rev_events[0])
    assert rev_box is not None and rev_box["wake"] is False

    # Confirm wire strings never touched SQLite
    rows = get_conn().execute(
        "SELECT * FROM external_wait WHERE id IN (?, ?)", (w1, w2),
    ).fetchall()
    dumped = json.dumps([dict(r) for r in rows], ensure_ascii=False)
    assert "ONE_SHOT_KCONV_WIRE" not in dumped and "ONE_SHOT_KAGENT_WIRE" not in dumped


def test_project_agent_wait_notification_opens_multiple_queued_receipts_and_blocks_revoked():
    import redis as _redis
    from subsystems.user_system import user_apis as _uapis

    if not getattr(server.app.state, "redis_user", None):
        server.app.state.redis_user = _redis.Redis(
            host=_uapis.REDIS_HOST, port=_uapis.REDIS_PORT, db=_uapis.REDIS_USER_DB, decode_responses=False,
        )
    server.startup_event()
    r = server.redis_client_user
    assert r is not None
    uid = "u_proj_" + uuid.uuid4().hex[:8]
    cid = "c_proj_" + uuid.uuid4().hex[:8]
    aid = "agent_proj_" + uuid.uuid4().hex[:6]
    origin = "https://tasks.example.test"
    agent_key = secrets.token_bytes(32)
    now = time.time()

    r.set(f"agent:{uid}:{aid}", json.dumps({
        "agent_id": aid, "display_name": "ProjAgent", "encrypted": True,
        "k_agent_blob": base64.b64encode(secrets.token_bytes(60)).decode("ascii"),
        "created_at": "2026-12-04T00:00:00+00:00",
    }))
    create_empty_conversation(r, uid, cid, {
        "encrypted": False, "bound_agent_id": aid, "agent_binding_revision": "brev1",
    })
    rev = agent_binding(r, uid, cid)
    assert rev is not None and rev[0] == aid and rev[1] == "brev1" and bool(rev[2])
    key_rev = rev[2]

    reg_ct = _seal_agent_receipt(
        agent_key, cid=cid, aid=aid, origin=origin, phase="registered", binding_id="r-multi",
        notification={"title": "多事件登记", "agentText": "MULTI_REG_SECRET"},
        binding_rev="brev1", key_rev=key_rev,
    )
    view, reg_evs = xservice.authorize(
        uid,
        {
            "mode": "frontend", "conversation_id": cid, "origin": origin, "request_id": "r-multi",
            "title": "任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_agent_id": aid,
            "notification_agent_ciphertext": reg_ct,
        },
        encrypted=True, now=now, probe=lambda _u, _c: aid, notification_binding_revision=rev,
    )
    wid = view["wait_id"]
    done_ct = _seal_agent_receipt(
        agent_key, cid=cid, aid=aid, origin=origin, phase="terminal", binding_id=wid,
        notification={"title": "多事件完成", "agentText": "MULTI_DONE_SECRET"},
        binding_rev="brev1", key_rev=key_rev,
    )
    _, done_evs = xservice.complete(
        wid, None,
        {"completion_id": "done1", "outcome": "succeeded",
         "notification_agent_id": aid, "notification_agent_ciphertext": done_ct},
        now=now + 10, user_id=uid, probe=lambda _u, _c: aid,
    )

    auth = RunAuthorization(uid, cid, rev)
    scope = AgentRunCrypto(auth, "run-multi-1", agent_key)
    tok = active_agent_run_crypto.set(scope)
    try:
        reg_msg = {
            "_msg_id": "task-event-" + reg_evs[0], "role": "user", "isMeta": True,
            "kind": "task_event", "content": "minimal-reg",
            "task_event": {
                "kind": "external_wait", "phase": "registered", "wait_id": wid,
                "notification_id": reg_evs[0], "origin": origin,
                "notification_agent_id": aid, "notification_agent_ciphertext": reg_ct,
                "notification_conversation_id": cid, "notification_binding_id": "r-multi",
            },
        }
        done_msg = {
            "_msg_id": "task-event-" + done_evs[0], "role": "user", "isMeta": True,
            "kind": "task_event", "content": "minimal-done",
            "task_event": {
                "kind": "external_wait", "phase": "terminal", "wait_id": wid,
                "notification_id": done_evs[0], "origin": origin,
                "notification_agent_id": aid, "notification_agent_ciphertext": done_ct,
                "notification_conversation_id": cid, "notification_binding_id": wid,
            },
        }
        # Both queued receipts open dynamically in-memory without mutating canonical messages
        p_reg = project_agent_wait_notification(reg_msg)
        p_done = project_agent_wait_notification(done_msg)
        assert "MULTI_REG_SECRET" in p_reg["content"] and "MULTI_REG_SECRET" not in reg_msg["content"]
        assert "MULTI_DONE_SECRET" in p_done["content"] and "MULTI_DONE_SECRET" not in done_msg["content"]

        # Revoke immediately blocks projection
        xdata.revoke(user_id=uid, wait_id=wid, now=now + 20)
        p_after_revoke = project_agent_wait_notification(done_msg)
        assert "MULTI_DONE_SECRET" not in p_after_revoke["content"]
    finally:
        active_agent_run_crypto.reset(tok)

    # SSE task_event frame carries stable _msg_id for deduplication
    frame = task_event_injection_sse(
        {"kind": "external_wait", "notification_id": done_evs[0], "wait_id": wid, "phase": "terminal"},
        arrival="trigger",
    )
    parsed = json.loads(frame.removeprefix("data: ").strip())
    assert parsed["_msg_id"] == "task-event-" + done_evs[0]
    assert parsed["arrival"] == "trigger"


def test_json_body_handles_client_disconnect_without_500():
    """Client aborting a heartbeat during reload must yield 499 instead of unhandled 500."""
    import asyncio
    from starlette.requests import ClientDisconnect
    from subsystems.external_wait_system import api as xapi
    from subsystems.external_wait_system.data import WaitError

    class _AbortedRequest:
        async def stream(self):
            raise ClientDisconnect()
            yield b""  # pragma: no cover

    async def _run():
        try:
            await xapi._json_body(_AbortedRequest(), required=False)  # type: ignore[arg-type]
        except WaitError as exc:
            return exc.status, exc.code
        return 200, ""

    status, code = asyncio.run(_run())
    assert (status, code) == (499, "client_disconnected")
