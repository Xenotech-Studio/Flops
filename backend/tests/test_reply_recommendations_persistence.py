"""Persistence, restart recovery, invalidation, authorization, and legacy-archive tests
for reply recommendations across ordinary, encrypted, and encrypted-Agent conversations.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import pytest
import redis

from agent.conversation_system import protected_reply, reply_recommendations
from agent.conversation_system.data import completions, protected_replies
from agent.conversation_system.protected_reply_envelope import ReplyScope, open_envelope, seal
from agent.conversation_system.store import patch_conversation_root_meta
from agent.identity_system.storage import _agent_record_key
from flops_agent.crypto import aes_gcm_decrypt
from flops_agent.crypto.field_crypto import encrypt_fields_for_storage
from flops_agent.entities.contracts import FinishStreamChunk, ToolCallStreamChunk
from infra import sqlite


def _seed_conv(
    backing: Any,
    uid: str,
    cid: str,
    *,
    encrypted: bool = False,
    bound_agent_id: str | None = None,
    binding_rev: str = "bind-1",
    key_rev: str = "key-1",
) -> None:
    conn = sqlite.get_conn()
    now = time.time()
    conn.execute(
        "INSERT INTO conversations(id, user_id, title, encrypted, created_at, updated_at) VALUES(?,?,?,?,?,?)",
        (cid, uid, "synthetic-title", int(encrypted), now, now),
    )
    meta: dict[str, Any] = {
        "id": cid,
        "user_id": uid,
        "encrypted": encrypted,
    }
    if bound_agent_id:
        backing.set(
            _agent_record_key(uid, bound_agent_id),
            json.dumps({
                "encrypted": True,
                "k_agent_blob": f"synthetic-blob-{key_rev}",
                "key_revision": key_rev,
                "created_at": "synthetic",
            }),
        )
        meta["bound_agent_id"] = bound_agent_id
        meta["agent_binding_revision"] = binding_rev
    backing.set(f"conversation:{uid}:{cid}", json.dumps(meta))


def _seed_tail_turn(
    uid: str,
    cid: str,
    rid: str,
    mid: str,
    *,
    msg_index: int = 1,
    encrypted: bool = False,
    content: str = "Synthetic assistant reply",
) -> int:
    completions.init_schema()
    conn = sqlite.get_conn()
    now = time.time()
    conn.execute(
        """INSERT INTO messages(
               msg_id, conversation_id, user_id, role, content, content_ciphertext,
               run_id, msg_index, created_at, is_meta, is_canonical
           ) VALUES(?,?,?,?,?,?,?,?,?,?,1)""",
        (
            mid, cid, uid, "assistant",
            None if encrypted else content,
            "synthetic-ct" if encrypted else None,
            rid, msg_index, now, 0,
        ),
    )
    completions.capture(uid, cid, rid, "stop")
    ver = conn.execute(
        "SELECT COALESCE(version,0) FROM completion_message_versions WHERE conversation_id=? AND msg_id=?",
        (cid, mid),
    ).fetchone()
    return int(ver[0]) if ver else 0


class _SingleOptionModel:
    def __init__(self, option: str) -> None:
        self.option = option

    async def acompletion(self, **_request: Any) -> Any:
        option = self.option

        async def _stream() -> Any:
            yield ToolCallStreamChunk(
                index=0,
                id="call-1",
                name=reply_recommendations.TOOL_NAME,
                arguments_delta=json.dumps({"common_ids": [], "custom_reply": option}, ensure_ascii=False),
            )
            yield FinishStreamChunk("tool_calls", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})

        return _stream()


def _fake_main_request() -> dict[str, Any]:
    return {
        "model": "synthetic-model",
        "messages": [{"role": "user", "content": "synthetic question"}],
        "tools": [reply_recommendations.TOOL_SCHEMA],
    }


def test_ordinary_recommendation_persists_past_10m_and_recovers_after_redis_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid, rid, mid = "synthetic-u-ord", "synthetic-c-ord", "run-ord-1", "msg-ord-1"
    _seed_conv(backing, uid, cid, encrypted=False)
    ver = _seed_tail_turn(uid, cid, rid, mid, encrypted=False)

    base_time = 1_800_000_000.0
    now = {"t": base_time}
    monkeypatch.setattr(reply_recommendations.time, "time", lambda: now["t"])

    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("继续核对下一步"),
        backing, uid, cid, rid, mid, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
    ))

    # 1. Survives well past old 10-minute (600s) TTL and past 3 hours (and even 20 days).
    for delta in (700.0, 4 * 3600.0, 20 * 24 * 3600.0):
        now["t"] = base_time + delta
        res = reply_recommendations.get_result(backing, uid, cid)
        assert res is not None
        assert res["persistent"] is True
        assert res["options"] == ["继续核对下一步"]
        # Compatibility expires_at stays bounded under JS 32-bit setTimeout limit (<24.85d).
        assert now["t"] < res["expires_at"] <= now["t"] + reply_recommendations.COMPAT_TTL + 1.0

    # 2. Redis cache cleared (simulating Redis restart/eviction) -> recovers cleanly from SQLite archive.
    backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
    assert backing.get(reply_recommendations._key(uid, cid, rid, mid, ver)) is None
    recovered = reply_recommendations.get_result(backing, uid, cid)
    assert recovered is not None
    assert recovered["persistent"] is True
    assert recovered["options"] == ["继续核对下一步"]
    assert recovered["run_id"] == rid and recovered["assistant_msg_id"] == mid
    # Cache is repopulated.
    assert backing.get(reply_recommendations._key(uid, cid, rid, mid, ver)) is not None

    # 3. Source message changes (edit bumps completion_message_versions trigger -> deletes archive & invalidates).
    sqlite.get_conn().execute(
        "UPDATE messages SET content=? WHERE conversation_id=? AND msg_id=?",
        ("edited assistant reply", cid, mid),
    )
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 4. New turn supersedes tail -> old recommendation never returned.
    _seed_tail_turn(uid, cid, "run-ord-2", "msg-ord-2", msg_index=2, encrypted=False)
    assert reply_recommendations.get_result(backing, uid, cid) is None


def test_encrypted_conversation_persists_recovers_after_restart_and_recovers_legacy_archive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid = "synthetic-u-enc", "synthetic-c-enc"
    k_conv = b"k" * 32
    _seed_conv(backing, uid, cid, encrypted=True)

    # Part A: New encrypted recommendation survives >10m, Redis flush, and >14d compat window.
    rid1, mid1 = "run-enc-1", "msg-enc-1"
    ver1 = _seed_tail_turn(uid, cid, rid1, mid1, msg_index=1, encrypted=True)

    base_time = 1_800_000_000.0
    now = {"t": base_time}
    monkeypatch.setattr(reply_recommendations.time, "time", lambda: now["t"])

    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("加密对话持久化建议"),
        backing, uid, cid, rid1, mid1, True, k_conv,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
    ))

    # Plaintext never written to Redis or SQLite.
    raw_cache = backing.get(reply_recommendations._key(uid, cid, rid1, mid1, ver1))
    assert raw_cache is not None and "加密对话持久化建议" not in raw_cache.decode("utf-8")

    # Flush Redis at +2 hours (still within 14-day compat window -> compat_expires_at preserved for old clients).
    now["t"] = base_time + 2 * 3600.0
    backing.delete(reply_recommendations._key(uid, cid, rid1, mid1, ver1))
    rec_within_compat = reply_recommendations.get_result(backing, uid, cid)
    assert rec_within_compat is not None
    assert rec_within_compat["persistent"] is True
    assert "options" not in rec_within_compat and isinstance(rec_within_compat["ciphertext"], str)
    assert rec_within_compat["expires_at"] == pytest.approx(base_time + reply_recommendations.COMPAT_TTL)
    inner = json.loads(aes_gcm_decrypt(base64.b64decode(rec_within_compat["ciphertext"]), k_conv).decode("utf-8"))
    assert inner["options"] == ["加密对话持久化建议"]
    assert inner["expires_at"] == rec_within_compat["expires_at"]
    assert inner["persistent"] is True

    # At +20 days (past 14-day compat window) after Redis flush -> still recovers with persistent=True, expires_at=None.
    now["t"] = base_time + 20 * 24 * 3600.0
    backing.delete(reply_recommendations._key(uid, cid, rid1, mid1, ver1))
    rec_long_term = reply_recommendations.get_result(backing, uid, cid)
    assert rec_long_term is not None
    assert rec_long_term["persistent"] is True
    assert rec_long_term["expires_at"] is None
    inner2 = json.loads(aes_gcm_decrypt(base64.b64decode(rec_long_term["ciphertext"]), k_conv).decode("utf-8"))
    assert inner2["options"] == ["加密对话持久化建议"]

    # History endpoint strips internal compat_expires_at metadata.
    hist = reply_recommendations.read_history(backing, uid, cid, rid1)
    assert len(hist["records"]) == 1
    assert "compat_expires_at" not in hist["records"][0]

    # Part B: Legacy pre-patch archived encrypted record (old expired expires_at sealed inside ciphertext,
    # no persistent/compat_expires_at in details, Redis key already gone).
    rid2, mid2 = "run-enc-legacy", "msg-enc-legacy"
    ver2 = _seed_tail_turn(uid, cid, rid2, mid2, msg_index=2, encrypted=True)
    legacy_expired_at = base_time - 3600.0
    legacy_inner = {
        "conversation_id": cid,
        "run_id": rid2,
        "assistant_msg_id": mid2,
        "message_version": ver2,
        "expires_at": legacy_expired_at,
        "options": ["旧归档加密建议"],
    }
    legacy_ct = encrypt_fields_for_storage({"payload": legacy_inner}, k_conv, [("payload", "ciphertext")])["ciphertext"]
    completions.save_recommendation(
        uid, cid, rid2, mid2, ver2, True, None,
        {"outcome": "ready", "call": {"model": "synthetic-model"}}, 1, legacy_ct,
    )

    recovered_legacy = reply_recommendations.get_result(backing, uid, cid)
    assert recovered_legacy is not None
    assert recovered_legacy["persistent"] is True
    assert recovered_legacy["expires_at"] is None
    assert recovered_legacy["run_id"] == rid2
    assert recovered_legacy["ciphertext"] == legacy_ct

    # Encryption toggle invalidates via DB trigger + tail check.
    sqlite.get_conn().execute("UPDATE conversations SET encrypted=0 WHERE id=?", (cid,))
    assert reply_recommendations.get_result(backing, uid, cid) is None


def test_protected_agent_recommendation_persists_recovers_prunes_and_enforces_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid, aid = "synthetic-u-prot", "synthetic-c-prot", "synthetic-agent-enc"
    agent_key = b"a" * 32
    _seed_conv(backing, uid, cid, encrypted=False, bound_agent_id=aid, binding_rev="bind-1", key_rev="rev-1")

    rid1, mid1 = "run-prot-1", "msg-prot-1"
    ver1 = _seed_tail_turn(uid, cid, rid1, mid1, msg_index=1, encrypted=False)

    base_time = 1_800_000_000.0
    now = {"t": base_time}
    monkeypatch.setattr(reply_recommendations.time, "time", lambda: now["t"])
    monkeypatch.setattr(protected_replies.time, "time", lambda: now["t"])

    binding = protected_reply.binding(backing, uid, cid)
    assert binding is not None and binding[:2] == (aid, "bind-1") and binding[2]
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("加密Agent长期建议"),
        backing, uid, cid, rid1, mid1, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
        agent_binding=binding, agent_key=agent_key,
    ))

    # 1. Survives past 10m and past 5 days AND recovers after Redis flush.
    now["t"] = base_time + 5 * 24 * 3600.0
    backing.delete(reply_recommendations._key(uid, cid, rid1, mid1, ver1))
    recovered = reply_recommendations.get_result(backing, uid, cid)
    assert recovered is not None
    assert recovered["persistent"] is True
    assert recovered["expires_at"] is None
    assert "options" not in recovered
    scope1 = ReplyScope(**recovered["scope"])
    opened = open_envelope(agent_key, scope1, "options", rid1, recovered["ciphertext"])
    assert opened == ["加密Agent长期建议"]
    # Snapshot endpoint helper also recovers it cleanly.
    snap = protected_reply.read_snapshot(backing, uid, cid, include_history=True)
    assert snap["offer"] is not None and snap["offer"]["options_id"] == rid1

    # 2. Key rotation / unbind / rebind immediately fails closed (even when Redis cache was repopulated).
    backing.set(
        _agent_record_key(uid, aid),
        json.dumps({"encrypted": True, "k_agent_blob": "synthetic-blob-rev-2", "key_revision": "rev-2"}),
    )
    assert reply_recommendations.get_result(backing, uid, cid) is None
    assert protected_reply.read_snapshot(backing, uid, cid, include_history=True)["offer"] is None

    # Restore rev-1, then unbind -> fails closed.
    backing.set(
        _agent_record_key(uid, aid),
        json.dumps({"encrypted": True, "k_agent_blob": "synthetic-blob-rev-1", "key_revision": "rev-1", "created_at": "synthetic"}),
    )
    assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {"bound_agent_id": ""})
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # Restore binding -> works again.
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{cid}", {"bound_agent_id": aid, "agent_binding_revision": "bind-1"},
    )
    assert reply_recommendations.get_result(backing, uid, cid) is not None

    # 3. Publishing a new turn's offer prunes the superseded offer while keeping sealed turns if any.
    storage = protected_reply.store()
    hist_turn = "sealed-turn-1"
    with storage._connect() as db:
        db.execute(
            "INSERT INTO turns VALUES (?,?,?,?,?,'complete')",
            (
                storage._scope(scope1), hist_turn, rid1,
                seal(agent_key, scope1, "edited-input", hist_turn, {"text": "q", "options_id": rid1}),
                seal(agent_key, scope1, "assistant-result", hist_turn, {"text": "a"}),
            ),
        )
    rid2, mid2 = "run-prot-2", "msg-prot-2"
    _seed_tail_turn(uid, cid, rid2, mid2, msg_index=2, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("第二轮Agent建议"),
        backing, uid, cid, rid2, mid2, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done 2"}, "synthetic-model", 0,
        agent_binding=binding, agent_key=agent_key,
    ))
    # Superseded offer's ciphertexts are scrubbed, while sealed turn history survives.
    with storage._connect() as db:
        old_offer = db.execute("SELECT options_ciphertext, context_ciphertext FROM offers WHERE id=?", (rid1,)).fetchone()
        assert old_offer == ("", "")
    snap2 = protected_reply.read_snapshot(backing, uid, cid, include_history=True)
    assert snap2["offer"]["options_id"] == rid2
    assert len(snap2["history"]) == 2

    # 4. Legacy / explicitly expired protected offer (positive expires <= now) stays strictly fail-closed.
    with storage._connect() as db:
        db.execute("UPDATE offers SET expires=? WHERE id=?", (now["t"] - 10.0, rid2))
    # Even if Redis still holds a cached copy, get_result validates against ProtectedReplyStore and returns None!
    assert reply_recommendations.get_result(backing, uid, cid) is None
    # And after Redis flush, archive recovery also refuses to resurrect expired protected offers.
    backing.delete(reply_recommendations._key(uid, cid, rid2, mid2, 1))
    assert reply_recommendations.get_result(backing, uid, cid) is None


def test_ordinary_archive_never_leaks_after_binding_encrypted_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid, rid, mid = "synthetic-u-bind", "synthetic-c-bind", "run-bind-1", "msg-bind-1"
    _seed_conv(backing, uid, cid, encrypted=False)
    ver = _seed_tail_turn(uid, cid, rid, mid, encrypted=False)

    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("普通建议"),
        backing, uid, cid, rid, mid, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
    ))
    assert reply_recommendations.get_result(backing, uid, cid) is not None

    # Bind conversation to an encrypted Agent -> ordinary recommendation must NOT be served from cache or archive.
    aid = "synthetic-late-agent"
    backing.set(
        _agent_record_key(uid, aid),
        json.dumps({"encrypted": True, "k_agent_blob": "synthetic-blob", "key_revision": "rev-1"}),
    )
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{cid}", {"bound_agent_id": aid, "agent_binding_revision": "bind-late"},
    )
    assert reply_recommendations.get_result(backing, uid, cid) is None
    backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
    assert reply_recommendations.get_result(backing, uid, cid) is None
