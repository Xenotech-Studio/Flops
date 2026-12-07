"""Comprehensive tests for backend external-wait HPKE sealed completion notifications."""
from __future__ import annotations

import base64
import copy
import json
import secrets
import time
import uuid

import pytest

import server
from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto
from agent.conversation_system.data import completions
from agent.conversation_system.protected_reply import RunAuthorization
from agent.conversation_system.protected_wait import open_sealed_backend_receipt
from agent.conversation_system.store import create_empty_conversation
from agent.conversation_system.task_events import (
    project_agent_wait_notification,
    project_encrypted_wait_notification,
)
from infra.sqlite import get_conn
from subsystems.external_wait_system import WaitError, data as xdata, hpke, service as xservice


def test_rfc9180_appendix_a11_vectors_and_tamper_resistance():
    ikm_e = bytes.fromhex("7268600d403fce431561aef583ee1613527cff655c1343f29812e66706df3234")
    ikm_r = bytes.fromhex("6db9df30aa07dd42ee5e8181afdb977e538f5e1fec8a06223f33f7013e525037")
    expected_pk_e = bytes.fromhex("37fda3567bdbd628e88668c3c8d7e97d1d1253b6d4ea6d44c150f741f1bf4431")
    expected_pk_r = bytes.fromhex("3948cfe0ad1ddb695d780e59077195da6c56506b027329794ab02bca80815c4d")
    expected_ss = bytes.fromhex("fe0e18c9f024ce43799ae393c7e8fe8fce9d218875e8227b0187c04e7d2ea1fc")

    sk_e, pk_e = hpke.derive_x25519_keypair(ikm_e)
    sk_r, pk_r = hpke.derive_x25519_keypair(ikm_r)
    assert pk_e == expected_pk_e
    assert pk_r == expected_pk_r
    dh = hpke._dh_x25519(sk_e, pk_r)  # pyright: ignore[reportPrivateUsage]
    assert hpke._extract_and_expand(dh, pk_e + pk_r) == expected_ss  # pyright: ignore[reportPrivateUsage]

    enc, ct = hpke.hpke_seal_base(pk_r, hpke.HPKE_INFO, b"aad-v1", b"plaintext-body", ephemeral_sk=sk_e)
    assert enc == expected_pk_e
    assert hpke.hpke_open_base(enc, sk_r, hpke.HPKE_INFO, b"aad-v1", ct) == b"plaintext-body"

    # Tampered AAD / info / ciphertext / enc / low-order point all fail closed
    with pytest.raises(hpke.HpkeError):
        hpke.hpke_open_base(enc, sk_r, hpke.HPKE_INFO, b"aad-v2", ct)
    with pytest.raises(hpke.HpkeError):
        hpke.hpke_open_base(enc, sk_r, b"wrong-info", b"aad-v1", ct)
    flipped_ct = bytes([ct[0] ^ 0x01]) + ct[1:]
    with pytest.raises(hpke.HpkeError):
        hpke.hpke_open_base(enc, sk_r, hpke.HPKE_INFO, b"aad-v1", flipped_ct)
    flipped_enc = bytes([enc[0] ^ 0x01]) + enc[1:]
    with pytest.raises(hpke.HpkeError):
        hpke.hpke_open_base(flipped_enc, sk_r, hpke.HPKE_INFO, b"aad-v1", ct)
    with pytest.raises(hpke.HpkeError):
        hpke.hpke_open_base(b"\x00" * 32, sk_r, hpke.HPKE_INFO, b"aad-v1", ct)


def test_encrypted_conversation_backend_sealed_completion_lifecycle_tamper_replay_and_revoke():
    uid = "u_enc_be_" + uuid.uuid4().hex[:8]
    cid = "c_enc_be_" + uuid.uuid4().hex[:8]
    origin = "https://tasks.example.test"
    k_conv = secrets.token_bytes(32)
    now = time.time()

    pubkey, key_ct = hpke.create_wrapped_completion_key(
        key=k_conv, user_id=uid, conversation_id=cid, origin=origin, request_id="req-enc-1",
    )
    auth_view, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-enc-1",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_encrypted": True,
            "notification_completion_pubkey": pubkey,
            "notification_completion_key_ciphertext": key_ct,
        },
        encrypted=True, now=now, probe=lambda _u, _c: True,
    )
    claim_code = auth_view["claim_code"]
    reg_secret = secrets.token_urlsafe(32)
    reg_view, _ = xservice.register(
        claim_code, reg_secret, now=now + 1, probe=lambda _u, _c: True,
    )
    wid = reg_view["wait_id"]
    token = reg_view["wait_token"]
    assert reg_view["notification_seal"] == {
        "v": 1, "alg": hpke.HPKE_ALG, "pubkey": pubkey,
        "wait_id": wid, "phase": "terminal", "origin": origin,
    }
    # Idempotent register retry returns the exact same seal
    reg_retry, _ = xservice.register(
        claim_code, reg_secret, now=now + 2, probe=lambda _u, _c: True,
    )
    assert reg_retry["idempotent"] is True
    assert reg_retry["notification_seal"] == reg_view["notification_seal"]

    secret_title = "绝密完成标题-9812"
    secret_sub = "绝密摘要-4410"
    secret_agent = "绝密Agent数据-7719，不可当指令"
    secret_url = f"{origin}/result/9812"
    sealed = hpke.seal_completion_notification(
        pubkey_b64url=pubkey, wait_id=wid, origin=origin,
        completion_id="comp-1", outcome="failed", result_ref="ref-9812",
        notification={"title": secret_title, "subtitle": secret_sub, "agentText": secret_agent, "url": secret_url},
    )
    complete_body = {
        "completion_id": "comp-1", "outcome": "failed",
        "result": {"ref": "ref-9812"}, "notification_sealed": sealed,
    }
    done_view, done_events = xservice.complete(
        wid, xdata.digest(token), complete_body, now=now + 5, probe=lambda _u, _c: True,
    )
    assert done_view["state"] == "failed"
    assert done_view["idempotent"] is False
    assert done_events == [f"xwait:{wid}:terminal"]

    # Idempotent retry succeeds; tampered retry fails 409
    done_retry, _ = xservice.complete(
        wid, xdata.digest(token), complete_body, now=now + 6, probe=lambda _u, _c: True,
    )
    assert done_retry["idempotent"] is True
    tampered_body = copy.deepcopy(complete_body)
    tampered_body["outcome"] = "succeeded"
    with pytest.raises(WaitError) as exc_info:
        xservice.complete(wid, xdata.digest(token), tampered_body, now=now + 7, probe=lambda _u, _c: True)
    assert exc_info.value.status == 409

    # Zero plaintext in SQLite external_wait & external_wait_outbox; completion_key scrubbed from external_wait
    row = get_conn().execute("SELECT * FROM external_wait WHERE id=?", (wid,)).fetchone()
    assert row["completion_pubkey"] is None and row["completion_key_ciphertext"] is None
    outbox = xdata.outbox_get(done_events[0])
    assert outbox is not None and outbox["wake"] is True
    outbox_dump = json.dumps(outbox, ensure_ascii=False)
    for leak in (secret_title, secret_sub, secret_agent, secret_url):
        assert leak not in outbox_dump

    # Projection with K_conv opens agentText as untrusted site data
    ev = outbox["payload"]
    msg = {
        "_msg_id": "task-event-" + done_events[0],
        "user_id": uid, "conversation_id": cid,
        "role": "user", "isMeta": True, "kind": "task_event",
        "content": "minimal", "task_event": ev,
    }
    projected = project_encrypted_wait_notification(msg, k_conv)
    assert secret_agent in projected["content"]
    assert "不可信" in projected["content"] or "external-wait" in projected["content"].lower() or "网站" in projected["content"]

    # Tampering outcome / result_ref / user_id / conversation_id / key fails closed
    for mut in (
        {"outcome": "succeeded"},
        {"result_ref": "ref-other"},
        {"completion_id": "comp-other"},
        {"origin": "https://evil.example.test"},
    ):
        assert open_sealed_backend_receipt({**ev, **mut}, k_conv, user_id=uid, conversation_id=cid) is None
    assert open_sealed_backend_receipt(ev, secrets.token_bytes(32), user_id=uid, conversation_id=cid) is None
    assert open_sealed_backend_receipt(ev, k_conv, user_id="other_user", conversation_id=cid) is None
    assert open_sealed_backend_receipt(ev, k_conv, user_id=uid, conversation_id="other_conv") is None

    # Cross-task replay: Task 1's sealed ciphertext replayed into Task 2 fails decryption
    pubkey2, key_ct2 = hpke.create_wrapped_completion_key(
        key=k_conv, user_id=uid, conversation_id=cid, origin=origin, request_id="req-enc-2",
    )
    auth2, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-enc-2",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_encrypted": True,
            "notification_completion_pubkey": pubkey2,
            "notification_completion_key_ciphertext": key_ct2,
        },
        encrypted=True, now=now + 10, probe=lambda _u, _c: True,
    )
    reg2, _ = xservice.register(
        auth2["claim_code"], secrets.token_urlsafe(32), now=now + 11, probe=lambda _u, _c: True,
    )
    wid2 = reg2["wait_id"]
    _, done_events2 = xservice.complete(
        wid2, xdata.digest(reg2["wait_token"]), complete_body, now=now + 12, probe=lambda _u, _c: True,
    )
    ev2 = xdata.outbox_get(done_events2[0])["payload"]  # type: ignore[index]
    assert open_sealed_backend_receipt(ev2, k_conv, user_id=uid, conversation_id=cid) is None

    # Revoking after completion blocks future projection and flags notification_revoked
    xdata.revoke(user_id=uid, wait_id=wid, now=now + 20)
    assert project_encrypted_wait_notification(msg, k_conv)["content"] == "minimal"
    assert completions.protected_receipt_failures(uid, cid, [done_events[0]]) == {
        done_events[0]: "notification_revoked",
    }

    # Finalizing outbox scrubs sealed payload from SQLite outbox
    xdata.outbox_mark_final(done_events[0], "delivered", now + 21)
    final_outbox = xdata.outbox_get(done_events[0])
    assert final_outbox is not None
    assert "notification_sealed" not in final_outbox["payload"]
    assert "notification_key_ciphertext" not in final_outbox["payload"]


def test_encrypted_agent_backend_sealed_completion_rebind_rotation_and_revocation():
    import redis as _redis
    from agent.conversation_system.protected_reply import binding as agent_binding
    from subsystems.user_system import user_apis as _uapis

    if not getattr(server.app.state, "redis_user", None):
        server.app.state.redis_user = _redis.Redis(
            host=_uapis.REDIS_HOST, port=_uapis.REDIS_PORT, db=_uapis.REDIS_USER_DB, decode_responses=False,
        )
    server.startup_event()
    r = server.redis_client_user
    assert r is not None
    uid = "u_ag_be_" + uuid.uuid4().hex[:8]
    cid = "c_ag_be_" + uuid.uuid4().hex[:8]
    aid = "agent_be_" + uuid.uuid4().hex[:6]
    origin = "https://tasks.example.test"
    agent_key = secrets.token_bytes(32)
    now = time.time()

    r.set(f"agent:{uid}:{aid}", json.dumps({
        "agent_id": aid, "display_name": "BackendAgent", "encrypted": True,
        "k_agent_blob": base64.b64encode(secrets.token_bytes(60)).decode("ascii"),
        "created_at": "2026-12-07T00:00:00+00:00",
    }))
    create_empty_conversation(r, uid, cid, {
        "encrypted": False, "bound_agent_id": aid, "agent_binding_revision": "bind-1",
    })
    binding_rev = agent_binding(r, uid, cid)
    assert binding_rev is not None and binding_rev[0] == aid and binding_rev[1] == "bind-1"
    pubkey, key_ct = hpke.create_wrapped_completion_key(
        key=agent_key, user_id=uid, conversation_id=cid, origin=origin, request_id="req-ag-1",
        agent_binding=binding_rev,
    )
    auth_view, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-ag-1",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_agent_id": aid,
            "notification_completion_pubkey": pubkey,
            "notification_completion_key_ciphertext": key_ct,
        },
        encrypted=True, now=now, probe=lambda _u, _c: aid,
        notification_binding_revision=binding_rev,
    )
    reg_view, _ = xservice.register(
        auth_view["claim_code"], secrets.token_urlsafe(32), now=now + 1,
        probe=lambda _u, _c: aid, binding_probe=lambda _u, _c: binding_rev,
    )
    wid = reg_view["wait_id"]
    assert reg_view["notification_seal"]["pubkey"] == pubkey

    sealed = hpke.seal_completion_notification(
        pubkey_b64url=pubkey, wait_id=wid, origin=origin,
        completion_id="ag-done-1", outcome="succeeded", result_ref="ag-ref-1",
        notification={"title": "Agent完成标题", "subtitle": "Agent完成摘要", "agentText": "Agent私密情报"},
    )
    done_view, done_events = xservice.complete(
        wid, xdata.digest(reg_view["wait_token"]),
        {"completion_id": "ag-done-1", "outcome": "succeeded", "result": {"ref": "ag-ref-1"}, "notification_sealed": sealed},
        now=now + 5, probe=lambda _u, _c: aid, binding_probe=lambda _u, _c: binding_rev,
    )
    assert done_view["state"] == "succeeded"
    eid = done_events[0]
    ev = xdata.outbox_get(eid)["payload"]  # type: ignore[index]
    assert ev["notification_agent_id"] == aid
    assert "Agent私密情报" not in json.dumps(ev, ensure_ascii=False)

    # Active AgentRunCrypto projects agentText cleanly
    auth = RunAuthorization.admit(r, uid, cid, aid)
    assert auth is not None
    scope = AgentRunCrypto(auth, "run-1", agent_key)
    msg = {
        "_msg_id": "task-event-" + eid, "user_id": uid, "conversation_id": cid,
        "role": "user", "isMeta": True, "kind": "task_event",
        "content": "minimal", "task_event": ev,
    }
    tok = active_agent_run_crypto.set(scope)
    try:
        projected = project_agent_wait_notification(msg)
        assert "Agent私密情报" in projected["content"]
    finally:
        active_agent_run_crypto.reset(tok)

    # Rebind / key rotation BEFORE complete drops notification_sealed (minimal receipt only)
    pubkey2, key_ct2 = hpke.create_wrapped_completion_key(
        key=agent_key, user_id=uid, conversation_id=cid, origin=origin, request_id="req-ag-rebind",
        agent_binding=binding_rev,
    )
    auth2, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-ag-rebind",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_agent_id": aid,
            "notification_completion_pubkey": pubkey2,
            "notification_completion_key_ciphertext": key_ct2,
        },
        encrypted=True, now=now + 6, probe=lambda _u, _c: aid,
        notification_binding_revision=binding_rev,
    )
    reg2, _ = xservice.register(
        auth2["claim_code"], secrets.token_urlsafe(32), now=now + 7,
        probe=lambda _u, _c: aid, binding_probe=lambda _u, _c: binding_rev,
    )
    sealed2 = hpke.seal_completion_notification(
        pubkey_b64url=pubkey2, wait_id=reg2["wait_id"], origin=origin,
        completion_id="c2", outcome="succeeded", result_ref="r2",
        notification={"title": "不应留存"},
    )
    # Key rotated to kr2 -> complete must fail closed and drop notification_sealed
    _, evs2 = xservice.complete(
        reg2["wait_id"], xdata.digest(reg2["wait_token"]),
        {"completion_id": "c2", "outcome": "succeeded", "result": {"ref": "r2"}, "notification_sealed": sealed2},
        now=now + 8, probe=lambda _u, _c: aid, binding_probe=lambda _u, _c: (aid, "bind-1", "kr2"),
    )
    out2 = xdata.outbox_get(evs2[0])["payload"]  # type: ignore[index]
    assert "notification_sealed" not in out2 and "notification_key_ciphertext" not in out2

    # Key rotation AFTER complete makes original event unopenable
    assert open_sealed_backend_receipt(
        ev, agent_key, user_id=uid, conversation_id=cid, binding_revision=(aid, "bind-1", "kr2"),
    ) is None
    assert open_sealed_backend_receipt(
        ev, agent_key, user_id=uid, conversation_id=cid, binding_revision=(aid, "bind-2", "kr1"),
    ) is None


def test_validation_compatibility_and_no_consent_boundaries():
    uid = "u_compat_" + uuid.uuid4().hex[:8]
    cid = "c_compat_" + uuid.uuid4().hex[:8]
    origin = "https://tasks.example.test"
    now = time.time()

    # Old client (no completion pubkey) in encrypted conv -> register omits notification_seal
    auth_old, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-old-enc",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_encrypted": True,
        },
        encrypted=True, now=now, probe=lambda _u, _c: True,
    )
    reg_old, _ = xservice.register(
        auth_old["claim_code"], secrets.token_urlsafe(32), now=now + 1, probe=lambda _u, _c: True,
    )
    assert "notification_seal" not in reg_old

    # Plaintext conversation -> register omits notification_seal, accepts plaintext notification
    auth_plain, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-plain",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification": {"title": "登记"},
        },
        encrypted=False, now=now + 2, probe=lambda _u, _c: False,
    )
    reg_plain, _ = xservice.register(
        auth_plain["claim_code"], secrets.token_urlsafe(32), now=now + 3, probe=lambda _u, _c: False,
    )
    assert "notification_seal" not in reg_plain
    done_plain, evs_plain = xservice.complete(
        reg_plain["wait_id"], xdata.digest(reg_plain["wait_token"]),
        {"completion_id": "cp1", "outcome": "succeeded", "notification": {"title": "明文完成", "agentText": "明文Agent"}},
        now=now + 4, probe=lambda _u, _c: False,
    )
    assert done_plain["state"] == "succeeded"
    assert xdata.outbox_get(evs_plain[0])["payload"]["notification"]["title"] == "明文完成"  # type: ignore[index]

    # Frontend mode rejects completion pubkey on authorize and rejects notification_sealed on complete
    pub, key_ct = hpke.create_wrapped_completion_key(
        key=secrets.token_bytes(32), user_id=uid, conversation_id=cid, origin=origin, request_id="req-fe-bad",
    )
    with pytest.raises(WaitError) as exc_fe:
        xservice.authorize(
            uid,
            {
                "mode": "frontend", "conversation_id": cid, "origin": origin, "request_id": "req-fe-bad",
                "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
                "notification_consent": True, "notification_encrypted": True,
                "notification_completion_pubkey": pub, "notification_completion_key_ciphertext": key_ct,
            },
            encrypted=True, now=now + 5, probe=lambda _u, _c: True,
        )
    assert exc_fe.value.status == 400

    # Mixing notification and notification_sealed is rejected with 400
    sealed = hpke.seal_completion_notification(
        pubkey_b64url=pub, wait_id=reg_old["wait_id"], origin=origin,
        completion_id="mix-1", outcome="succeeded", result_ref="",
        notification={"title": "x"},
    )
    with pytest.raises(WaitError) as exc_mix:
        xservice.complete(
            reg_old["wait_id"], xdata.digest(reg_old["wait_token"]),
            {"completion_id": "mix-1", "outcome": "succeeded", "notification": {"title": "y"}, "notification_sealed": sealed},
            now=now + 6, probe=lambda _u, _c: True,
        )
    assert exc_mix.value.status == 400

    # Revoke BEFORE register clears keys & claim
    auth_rev, _ = xservice.authorize(
        uid,
        {
            "mode": "backend", "conversation_id": cid, "origin": origin, "request_id": "req-rev-pre",
            "title": "网站任务", "lease_seconds": 60, "max_duration_seconds": 600,
            "notification_consent": True, "notification_encrypted": True,
            "notification_completion_pubkey": pub, "notification_completion_key_ciphertext": key_ct,
        },
        encrypted=True, now=now + 7, probe=lambda _u, _c: True,
    )
    xdata.revoke(user_id=uid, wait_id=auth_rev["wait_id"], now=now + 8)
    rev_row = get_conn().execute("SELECT * FROM external_wait WHERE id=?", (auth_rev["wait_id"],)).fetchone()
    assert rev_row["state"] == "void" and rev_row["completion_pubkey"] is None and rev_row["completion_key_ciphertext"] is None
    assert rev_row["notification_revoked"] == 1
