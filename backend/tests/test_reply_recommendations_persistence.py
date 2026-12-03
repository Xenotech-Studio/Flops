"""Persistence, restart recovery, Redis fail-closed authorization, background-task unknown
propagation, unpublished/legacy archive gates, and interleaved protected publish race tests.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from typing import Any

import pytest
import redis
from fastapi.testclient import TestClient

from agent.conversation_system import protected_reply, reply_recommendations
from agent.conversation_system.data import completions, protected_replies
from agent.conversation_system.protected_reply_envelope import ReplyScope, open_envelope, seal
from agent.conversation_system.store import patch_conversation_root_meta, pending_user_injection_key
from agent.identity_system.storage import _agent_record_key
from flops_agent.crypto import aes_gcm_decrypt
from flops_agent.crypto.field_crypto import encrypt_fields_for_storage
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk, ToolCallStreamChunk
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
    conn.execute(
        "INSERT INTO conversations(id, user_id, title, encrypted, meta_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (cid, uid, "synthetic-title", int(encrypted), json.dumps(meta), now, now),
    )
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


def _setup_http_server(monkeypatch: pytest.MonkeyPatch, uid: str, model: Any):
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
    user_provider_keys.set_user_provider_key(uid, "deepseek", "sk-synthetic-persist")
    return server, backing


def test_real_http_ordinary_recommendation_persists_recovers_after_cache_loss_and_invalidates_on_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = "synthetic-http-ord-user"

    class _ChatAndRecModel:
        async def acompletion(self, **request: Any) -> Any:
            if reply_recommendations.RECOMMENDATION_MODEL_KWARG in request:
                async def rec() -> Any:
                    yield ToolCallStreamChunk(
                        index=0, id="s1", name=reply_recommendations.TOOL_NAME,
                        arguments_delta=json.dumps({"common_ids": [], "custom_reply": "继续核对下一步"}, ensure_ascii=False),
                    )
                    yield FinishStreamChunk("tool_calls", {})
                return rec()

            async def chat() -> Any:
                yield TextStreamChunk("Synthetic reply")
                yield FinishStreamChunk("stop", {})
            return chat()

    server, backing = _setup_http_server(monkeypatch, uid, _ChatAndRecModel())
    headers = {"X-Flops-Device-Id": "synthetic-http-dev"}

    with TestClient(server.app) as tc:
        cid = tc.post("/api/conversations", json={"encrypted": False}, headers=headers).json()["id"]
        resp = tc.post(
            f"/api/conversations/{cid}/chat_v2",
            headers=headers,
            json={"message": "hello", "client_msg_id": "cmid-http-ord-1", "device_id": headers["X-Flops-Device-Id"]},
        )
        assert resp.status_code == 200

        rec: dict[str, Any] | None = None
        for _ in range(80):
            rec = tc.get(f"/api/chat/v2/reply-recommendations?conversation_id={cid}").json()
            if rec:
                break
            time.sleep(0.05)
        assert rec is not None
        assert rec["persistent"] is True
        assert rec["options"] == ["继续核对下一步"]
        rid, mid, ver = rec["run_id"], rec["assistant_msg_id"], rec["message_version"]

        # Simulate >10m and >30d wall-clock passage + Redis recommendation cache eviction.
        future = time.time() + 30 * 24 * 3600.0
        monkeypatch.setattr(reply_recommendations.time, "time", lambda: future)
        backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
        assert backing.get(reply_recommendations._key(uid, cid, rid, mid, ver)) is None

        recovered = tc.get(f"/api/chat/v2/reply-recommendations?conversation_id={cid}").json()
        assert recovered is not None
        assert recovered["persistent"] is True
        assert recovered["options"] == ["继续核对下一步"]
        assert future < recovered["expires_at"] <= future + reply_recommendations.COMPAT_TTL + 1.0

        # Editing source message content bumps completion_message_versions -> invalidates via HTTP.
        sqlite.get_conn().execute(
            "UPDATE messages SET content=? WHERE conversation_id=? AND msg_id=?",
            ("edited reply", cid, mid),
        )
        assert tc.get(f"/api/chat/v2/reply-recommendations?conversation_id={cid}").json() is None


def test_redis_missing_root_or_agent_keys_and_redis_errors_fail_closed_without_bypass_or_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid = "synthetic-u-failclosed", "synthetic-c-failclosed"
    rid, mid = "run-fc-1", "msg-fc-1"
    _seed_conv(backing, uid, cid, encrypted=False)
    ver = _seed_tail_turn(uid, cid, rid, mid, encrypted=False)

    # 1. Publish an ordinary recommendation first.
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("普通明文建议"),
        backing, uid, cid, rid, mid, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
    ))
    assert reply_recommendations.get_result(backing, uid, cid) is not None

    # 2. Delete Redis conversation root key -> MUST fail closed (NOT treat as empty `{}`).
    saved_root = backing.get(f"conversation:{uid}:{cid}")
    backing.delete(f"conversation:{uid}:{cid}")
    assert reply_recommendations.get_result(backing, uid, cid) is None
    backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 3. Restore root key, bind an encrypted Agent (dual-written to SQLite & Redis).
    assert saved_root is not None
    backing.set(f"conversation:{uid}:{cid}", saved_root)
    aid = "synthetic-fc-agent"
    backing.set(
        _agent_record_key(uid, aid),
        json.dumps({"encrypted": True, "k_agent_blob": "synthetic-blob-1", "key_revision": "rev-1", "created_at": "synthetic"}),
    )
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{cid}", {"bound_agent_id": aid, "agent_binding_revision": "bind-1"},
    )
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 4. Delete Redis conversation root key while SQLite still holds encrypted Agent binding -> MUST NOT leak ordinary archive!
    root_with_agent = backing.get(f"conversation:{uid}:{cid}")
    backing.delete(f"conversation:{uid}:{cid}")
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 5. Restore root key, delete Redis Agent record -> unknown Agent state MUST fail closed (NOT treat as unbound!).
    assert root_with_agent is not None
    backing.set(f"conversation:{uid}:{cid}", root_with_agent)
    saved_agent = backing.get(_agent_record_key(uid, aid))
    backing.delete(_agent_record_key(uid, aid))
    assert protected_reply.binding_state(backing, uid, cid) == ("unknown", None)
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 6. Stale Redis root key missing bound_agent_id while SQLite still has bound_agent_id -> MUST fail closed!
    assert saved_agent is not None
    backing.set(_agent_record_key(uid, aid), saved_agent)
    backing.set(f"conversation:{uid}:{cid}", json.dumps({"id": cid, "user_id": uid, "encrypted": False}))
    assert protected_reply.binding_state(backing, uid, cid) == ("unknown", None)
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 7. Protected offer under transient Redis failure -> read fails closed, AND offer is NOT deleted from SQLite!
    backing.set(f"conversation:{uid}:{cid}", root_with_agent)
    rid2, mid2 = "run-fc-prot", "msg-fc-prot"
    _seed_tail_turn(uid, cid, rid2, mid2, msg_index=2, encrypted=False)
    binding = protected_reply.binding(backing, uid, cid)
    assert binding is not None
    agent_key = b"z" * 32
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("保护已发布数据"),
        backing, uid, cid, rid2, mid2, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done 2"}, "synthetic-model", 0,
        agent_binding=binding, agent_key=agent_key,
    ))
    assert reply_recommendations.get_result(backing, uid, cid) is not None

    class _BrokenRedis:
        def get(self, *_a: Any, **_kw: Any) -> Any:
            raise redis.ConnectionError("redis down")

        def llen(self, *_a: Any, **_kw: Any) -> Any:
            raise redis.ConnectionError("redis down")

    broken = _BrokenRedis()
    assert reply_recommendations.get_result(broken, uid, cid) is None
    assert protected_reply.read_snapshot(broken, uid, cid, include_history=True) == {}
    # Once Redis returns, the published offer MUST still exist intact!
    restored = reply_recommendations.get_result(backing, uid, cid)
    assert restored is not None and restored["run_id"] == rid2


def test_real_http_and_sse_report_unknown_background_tasks_on_redis_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = "synthetic-bg-unknown-user"

    class _DummyModel:
        async def acompletion(self, **_kw: Any) -> Any:
            raise AssertionError("not called")

    server, backing = _setup_http_server(monkeypatch, uid, _DummyModel())
    headers = {"X-Flops-Device-Id": "synthetic-bg-dev"}

    with TestClient(server.app) as tc:
        cid = tc.post("/api/conversations", json={"encrypted": False}, headers=headers).json()["id"]
        backing.sadd(f"conversations:{uid}", cid)

        # 1. Normal healthy Redis: GET /api/conversations/{cid} reports has_running_tasks=False (confirmed idle).
        ok_conv = tc.get(f"/api/conversations/{cid}", headers=headers).json()
        assert ok_conv["has_running_tasks"] is False

        # 2. Executor background-task Redis query fails -> has_running_tasks MUST be None (unknown), NEVER False!
        monkeypatch.setattr(server, "running_bg_tasks_state", lambda *_a, **_kw: None)
        err_conv = tc.get(f"/api/conversations/{cid}", headers=headers).json()
        assert err_conv["has_running_tasks"] is None

        # 3. Cloud background projection raises -> has_running_tasks MUST be None (unknown), NEVER False!
        monkeypatch.setattr(server, "running_bg_tasks_state", lambda *_a, **_kw: False)
        monkeypatch.setattr(
            server,
            "_cloud_background_projection",
            lambda *_a, **_kw: (_ for _ in ()).throw(redis.ConnectionError("cloud bg down")),
        )
        err_cloud_conv = tc.get(f"/api/conversations/{cid}", headers=headers).json()
        assert err_cloud_conv["has_running_tasks"] is None

        # 4. SSE /api/conversations/inbox/stream when tasks pipeline fails -> inbox_snapshot emits tasks=None!
        async def _first_sse_frame() -> dict[str, Any]:
            resp = await server.conversations_inbox_stream(user_id=uid)
            it = resp.body_iterator.__aiter__()
            try:
                raw_chunk = await it.__anext__()
                text = raw_chunk.decode("utf-8") if isinstance(raw_chunk, (bytes, bytearray)) else str(raw_chunk)
                for line in text.splitlines():
                    if line.startswith("data:"):
                        return json.loads(line[5:].strip())
                raise AssertionError(f"no data line in {text!r}")
            finally:
                aclose = getattr(it, "aclose", None)
                if callable(aclose):
                    await aclose()

        monkeypatch.setattr(server, "running_bg_task_ids_by_conversation_checked", lambda *_a, **_kw: None)
        monkeypatch.setattr(server, "_cloud_background_projection", lambda *_a, **_kw: {})
        first_frame = asyncio.run(_first_sse_frame())
        assert first_frame["type"] == "inbox_snapshot"
        assert first_frame["tasks"] is None
        assert isinstance(first_frame["cloud_tasks"], dict)

        # 5. SSE when cloud projection fails -> inbox_snapshot emits cloud_tasks=None!
        monkeypatch.setattr(server, "running_bg_task_ids_by_conversation_checked", lambda *_a, **_kw: {})
        monkeypatch.setattr(
            server,
            "_cloud_background_projection",
            lambda *_a, **_kw: (_ for _ in ()).throw(redis.ConnectionError("cloud down")),
        )
        second_frame = asyncio.run(_first_sse_frame())
        assert second_frame["type"] == "inbox_snapshot"
        assert second_frame["cloud_tasks"] is None


def test_unpublished_ready_archive_and_prepatch_legacy_archives_are_never_promoted_to_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid = "synthetic-u-unpub", "synthetic-c-unpub"
    _seed_conv(backing, uid, cid, encrypted=False)

    # 1. Generate while pending user injection exists (live=False) -> archived as ready, NOT published!
    rid1, mid1 = "run-unpub-1", "msg-unpub-1"
    _seed_tail_turn(uid, cid, rid1, mid1, msg_index=1, encrypted=False)
    inj_key = pending_user_injection_key(uid, cid)
    backing.rpush(inj_key, json.dumps({"text": "queued while generating"}))
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("未发布建议不应复活"),
        backing, uid, cid, rid1, mid1, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
    ))
    # Queued injection is later cancelled while tail remains unchanged -> MUST STILL return None!
    backing.delete(inj_key)
    assert reply_recommendations.get_result(backing, uid, cid) is None
    # History endpoint still retains the record cleanly.
    hist = reply_recommendations.read_history(backing, uid, cid, rid1)
    assert len(hist["records"]) == 1 and hist["records"][0]["outcome"] == "ready"
    assert hist["records"][0].get("published") is not True

    # 2. Pre-patch ordinary archive (no published/persistent flags) -> never promoted to live.
    rid2, mid2 = "run-legacy-ord", "msg-legacy-ord"
    ver2 = _seed_tail_turn(uid, cid, rid2, mid2, msg_index=2, encrypted=False)
    completions.save_recommendation(
        uid, cid, rid2, mid2, ver2, False, None,
        {"outcome": "ready", "call": {"model": "synthetic-model"}}, 1, json.dumps(["旧普通归档"], ensure_ascii=False),
    )
    assert reply_recommendations.get_result(backing, uid, cid) is None

    # 3. Pre-patch encrypted archive (expired inner expires_at, no published/persistent flags) -> never promoted!
    cid_enc = "synthetic-c-unpub-enc"
    k_conv = b"k" * 32
    _seed_conv(backing, uid, cid_enc, encrypted=True)
    rid3, mid3 = "run-legacy-enc", "msg-legacy-enc"
    ver3 = _seed_tail_turn(uid, cid_enc, rid3, mid3, msg_index=1, encrypted=True)
    legacy_ct = encrypt_fields_for_storage(
        {"payload": {
            "conversation_id": cid_enc, "run_id": rid3, "assistant_msg_id": mid3,
            "message_version": ver3, "expires_at": time.time() - 3600.0, "options": ["旧加密归档"],
        }},
        k_conv, [("payload", "ciphertext")],
    )["ciphertext"]
    completions.save_recommendation(
        uid, cid_enc, rid3, mid3, ver3, True, None,
        {"outcome": "ready", "call": {"model": "synthetic-model"}}, 1, legacy_ct,
    )
    assert reply_recommendations.get_result(backing, uid, cid_enc) is None

    # 4. New persistent encrypted recommendation survives both within 20-day compat window and beyond (>25 days).
    rid4, mid4 = "run-new-enc", "msg-new-enc"
    ver4 = _seed_tail_turn(uid, cid_enc, rid4, mid4, msg_index=2, encrypted=True)
    base_time = 1_800_000_000.0
    now = {"t": base_time}
    monkeypatch.setattr(reply_recommendations.time, "time", lambda: now["t"])
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("新加密持久建议"),
        backing, uid, cid_enc, rid4, mid4, True, k_conv,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
    ))
    # Within 20-day compat window after Redis flush -> outer expires_at == inner expires_at.
    now["t"] = base_time + 5 * 24 * 3600.0
    backing.delete(reply_recommendations._key(uid, cid_enc, rid4, mid4, ver4))
    within = reply_recommendations.get_result(backing, uid, cid_enc)
    assert within is not None and within["persistent"] is True
    assert within["expires_at"] == pytest.approx(base_time + reply_recommendations.COMPAT_TTL)
    inner = json.loads(aes_gcm_decrypt(base64.b64decode(within["ciphertext"]), k_conv).decode("utf-8"))
    assert inner["persistent"] is True and inner["expires_at"] == within["expires_at"]
    assert inner["options"] == ["新加密持久建议"]

    # Past 20-day compat window after Redis flush -> outer expires_at is None, persistent=True remains authenticated inside.
    now["t"] = base_time + 25 * 24 * 3600.0
    backing.delete(reply_recommendations._key(uid, cid_enc, rid4, mid4, ver4))
    beyond = reply_recommendations.get_result(backing, uid, cid_enc)
    assert beyond is not None and beyond["persistent"] is True and beyond["expires_at"] is None


def test_interleaved_protected_publish_race_never_deletes_newer_offer_and_revocation_reclaims_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid, cid, aid = "synthetic-u-race", "synthetic-c-race", "synthetic-agent-race"
    agent_key = b"r" * 32
    _seed_conv(backing, uid, cid, encrypted=False, bound_agent_id=aid, binding_rev="bind-1", key_rev="rev-1")

    rid1, mid1 = "run-race-1", "msg-race-1"
    ver1 = _seed_tail_turn(uid, cid, rid1, mid1, msg_index=1, encrypted=False)
    binding = protected_reply.binding(backing, uid, cid)
    assert binding is not None
    scope1 = ReplyScope(uid, cid, *binding, rid1, mid1, ver1)

    # Simulate Turn 1 passing pre-check while tail is rid1, then pausing BEFORE storage.publish().
    assert protected_reply.authorized(backing, scope1) is True
    turn1_entered = threading.Event()
    turn2_done = threading.Event()
    turn1_result: dict[str, Any] = {}

    storage = protected_reply.store()

    def run_delayed_turn1_publish() -> None:
        turn1_entered.set()
        turn2_done.wait(timeout=5.0)
        turn1_result["inserted"] = storage.publish(
            scope1, agent_key, rid1, ["旧轮建议不应删新轮"],
            [{"role": "user", "content": "turn 1"}], protected_replies.NO_EXPIRY, "synthetic-model",
            authorized=lambda s: protected_reply.authorized(backing, s),
        )

    t1 = threading.Thread(target=run_delayed_turn1_publish)
    t1.start()
    assert turn1_entered.wait(timeout=5.0)

    # Meanwhile Turn 2 completes and publishes its offer!
    rid2, mid2 = "run-race-2", "msg-race-2"
    ver2 = _seed_tail_turn(uid, cid, rid2, mid2, msg_index=2, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("新轮受保护建议"),
        backing, uid, cid, rid2, mid2, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done 2"}, "synthetic-model", 0,
        agent_binding=binding, agent_key=agent_key,
    ))
    turn2_done.set()
    t1.join(timeout=5.0)

    # Turn 1's late publish MUST be rejected atomically inside BEGIN IMMEDIATE, and Turn 2's offer MUST remain intact!
    assert turn1_result.get("inserted") is False
    live_res = reply_recommendations.get_result(backing, uid, cid)
    assert live_res is not None and live_res["run_id"] == rid2
    scope2 = ReplyScope(**live_res["scope"])
    assert open_envelope(agent_key, scope2, "options", rid2, live_res["ciphertext"]) == ["新轮受保护建议"]

    # Seed a completed historical sealed turn on rid2, then revoke (unbind) WITHOUT any next protected publish.
    hist_turn = "sealed-turn-keep"
    with storage._connect() as db:
        db.execute(
            "INSERT INTO turns VALUES (?,?,?,?,?,'complete')",
            (
                storage._scope(scope2), hist_turn, rid2,
                seal(agent_key, scope2, "edited-input", hist_turn, {"text": "q", "options_id": rid2}),
                seal(agent_key, scope2, "assistant-result", hist_turn, {"text": "a"}),
            ),
        )

    assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {"bound_agent_id": ""})
    # Reading snapshot / result after revocation reclaims offer context_ciphertext while retaining completed turns!
    assert protected_reply.read_snapshot(backing, uid, cid, include_history=True) == {}
    with storage._connect() as db:
        row = db.execute("SELECT options_ciphertext, context_ciphertext FROM offers WHERE id=?", (rid2,)).fetchone()
        assert row == ("", "")
        turns_count = db.execute("SELECT COUNT(*) FROM turns WHERE offer_id=?", (rid2,)).fetchone()[0]
        assert turns_count == 1
