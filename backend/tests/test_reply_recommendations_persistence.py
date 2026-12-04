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

import httpx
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
    monkeypatch.setattr(server, "redis_client_user", backing)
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

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver",
        ) as client:
            cid = (await client.post("/api/conversations", json={"encrypted": False}, headers=headers)).json()["id"]
            resp = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={"message": "hello", "client_msg_id": "cmid-http-ord-1", "device_id": headers["X-Flops-Device-Id"]},
            )
            assert resp.status_code == 200

            rec: dict[str, Any] | None = None
            for _ in range(80):
                rec = (await client.get(f"/api/chat/v2/reply-recommendations?conversation_id={cid}")).json()
                if rec:
                    break
                await asyncio.sleep(0.05)
            assert rec is not None
            assert rec["persistent"] is True
            assert rec["options"] == ["继续核对下一步"]
            rid, mid, ver = rec["run_id"], rec["assistant_msg_id"], rec["message_version"]

            # Simulate >10m and >30d wall-clock passage + Redis recommendation cache eviction.
            future = time.time() + 30 * 24 * 3600.0
            monkeypatch.setattr(reply_recommendations.time, "time", lambda: future)
            backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
            assert backing.get(reply_recommendations._key(uid, cid, rid, mid, ver)) is None

            recovered = (await client.get(f"/api/chat/v2/reply-recommendations?conversation_id={cid}")).json()
            assert recovered is not None
            assert recovered["persistent"] is True
            assert recovered["options"] == ["继续核对下一步"]
            assert future < recovered["expires_at"] <= future + reply_recommendations.COMPAT_TTL + 1.0

            # Editing source message content bumps completion_message_versions -> invalidates via HTTP.
            sqlite.get_conn().execute(
                "UPDATE messages SET content=? WHERE conversation_id=? AND msg_id=?",
                ("edited reply", cid, mid),
            )
            assert (await client.get(f"/api/chat/v2/reply-recommendations?conversation_id={cid}")).json() is None

    asyncio.run(scenario())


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

    # 6b. Empty Agent JSON `{}` in Redis -> MUST fail closed (NEVER treat `{}` as unencrypted ordinary conversation!).
    backing.set(f"conversation:{uid}:{cid}", root_with_agent)
    backing.set(_agent_record_key(uid, aid), "{}")
    assert protected_reply.binding_state(backing, uid, cid) == ("unknown", None)
    assert protected_reply.ordinary_allowed(backing, uid, cid) is False
    assert reply_recommendations.get_result(backing, uid, cid) is None
    backing.set(_agent_record_key(uid, aid), saved_agent)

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

    # 7b. Same bound_agent_id rebind in SQLite (bind-2) while stale Redis replays bind-1 -> MUST fail closed!
    # Neither old bind-1 protected offer/history nor ordinary fallback may pass, and offer is NOT deleted.
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{cid}", {"bound_agent_id": aid, "agent_binding_revision": "bind-2"},
    )
    root_bind2 = backing.get(f"conversation:{uid}:{cid}")
    assert root_bind2 is not None
    backing.set(f"conversation:{uid}:{cid}", root_with_agent)  # stale Redis replay of bind-1
    assert protected_reply.binding_state(backing, uid, cid) == ("unknown", None)
    assert protected_reply.binding(backing, uid, cid) is None
    assert protected_reply.ordinary_allowed(backing, uid, cid) is False
    assert reply_recommendations.get_result(backing, uid, cid) is None
    assert protected_reply.read_snapshot(backing, uid, cid, include_history=True) == {}
    # Restore bind-1 in both stores to verify the offer was NOT deleted during unknown mismatch.
    backing.set(f"conversation:{uid}:{cid}", root_bind2)
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{cid}", {"bound_agent_id": aid, "agent_binding_revision": "bind-1"},
    )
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

    tc = TestClient(server.app)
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

    # 6. Real cloud_background projection + real _publish_cloud_background (no projection stubbing!):
    #    - missing child conversation root key -> has_running_tasks=None, inbox_snapshot cloud_tasks=None,
    #      AND live _publish_cloud_background broadcasts cloud_tasks=None (NEVER `{}`).
    #    - subagent index Redis read error -> live _publish_cloud_background broadcasts cloud_tasks=None.
    monkeypatch.undo()
    server, backing = _setup_http_server(monkeypatch, uid, _DummyModel())
    from agent.conversation_system import cloud_background
    from agent.conversation_system.store import subagent_sessions_index_key

    tc = TestClient(server.app)
    parent_cid = tc.post("/api/conversations", json={"encrypted": False}, headers=headers).json()["id"]
    child_cid = tc.post("/api/conversations", json={"encrypted": False}, headers=headers).json()["id"]
    backing.sadd(f"conversations:{uid}", parent_cid, child_cid)
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{child_cid}",
        {"subagent_spawner_conversation_id": parent_cid, "subagent_track": "notify"},
    )
    cloud_background.begin_wait(backing, uid, child_cid, parent_cid, "notify", kind="flops")

    # Delete child conversation root key while active wait still exists -> unknown, NOT idle!
    saved_child = backing.get(f"conversation:{uid}:{child_cid}")
    backing.delete(f"conversation:{uid}:{child_cid}")
    missing_child_conv = tc.get(f"/api/conversations/{parent_cid}", headers=headers).json()
    assert missing_child_conv["has_running_tasks"] is None

    async def _check_sse_and_live_broadcast() -> tuple[dict[str, Any], dict[str, Any]]:
        resp = await server.conversations_inbox_stream(user_id=uid)
        it = resp.body_iterator.__aiter__()
        try:
            raw_chunk = await it.__anext__()
            text = raw_chunk.decode("utf-8") if isinstance(raw_chunk, (bytes, bytearray)) else str(raw_chunk)
            snap = json.loads([line[5:].strip() for line in text.splitlines() if line.startswith("data:")][0])
        finally:
            aclose = getattr(it, "aclose", None)
            if callable(aclose):
                await aclose()

        q = await server._inbox_sse_register(uid)
        try:
            await server._publish_cloud_background(uid)
            raw_bcast = q.get_nowait()
            bcast = json.loads(raw_bcast.split("data:", 1)[1].strip())
        finally:
            await server._inbox_sse_unregister(uid, q)
        return snap, bcast

    snap_missing, bcast_missing = asyncio.run(_check_sse_and_live_broadcast())
    assert snap_missing["type"] == "inbox_snapshot" and snap_missing["cloud_tasks"] is None
    assert bcast_missing["type"] == "cloud_background" and bcast_missing["cloud_tasks"] is None

    # Restore child key, then test missing/empty subagent_session record while index still contains child_cid!
    assert saved_child is not None
    backing.set(f"conversation:{uid}:{child_cid}", saved_child)
    from agent.conversation_system.store import subagent_session_key

    sess_key = subagent_session_key(uid, child_cid)
    saved_sess = backing.get(sess_key)
    assert saved_sess is not None

    # 6b. Session key missing (None) while still in subagent_sessions_index -> unknown (None), NEVER `{}` / idle!
    backing.delete(sess_key)
    assert tc.get(f"/api/conversations/{parent_cid}", headers=headers).json()["has_running_tasks"] is None
    snap_none_sess, bcast_none_sess = asyncio.run(_check_sse_and_live_broadcast())
    assert snap_none_sess["type"] == "inbox_snapshot" and snap_none_sess["cloud_tasks"] is None
    assert bcast_none_sess["type"] == "cloud_background" and bcast_none_sess["cloud_tasks"] is None

    # 6c. Incomplete / malformed session records (`{}`, `{"status":"running"}` missing kind,
    #     unknown status, unknown kind, missing waits/track) -> unknown (None), NEVER `{}` / idle!
    for bad_payload in (
        "{}",
        json.dumps({"status": "running"}),
        json.dumps({"kind": "flops", "status": "mystery_state"}),
        json.dumps({"kind": "unknown_kind", "status": "running"}),
        json.dumps({"kind": "flops", "status": "running", "session_id": child_cid}),
    ):
        backing.set(sess_key, bad_payload)
        assert tc.get(f"/api/conversations/{parent_cid}", headers=headers).json()["has_running_tasks"] is None
        snap_bad, bcast_bad = asyncio.run(_check_sse_and_live_broadcast())
        assert snap_bad["type"] == "inbox_snapshot" and snap_bad["cloud_tasks"] is None
        assert bcast_bad["type"] == "cloud_background" and bcast_bad["cloud_tasks"] is None

    # 6d. Session record recovers as completed -> real HTTP, SSE snapshot, and live broadcast recover as confirmed idle!
    backing.set(sess_key, json.dumps({
        "session_id": child_cid, "kind": "flops", "status": "completed", "notification_waits": {},
    }))
    assert tc.get(f"/api/conversations/{parent_cid}", headers=headers).json()["has_running_tasks"] is False
    snap_ok, bcast_ok = asyncio.run(_check_sse_and_live_broadcast())
    assert snap_ok["type"] == "inbox_snapshot" and snap_ok["cloud_tasks"] == {}
    assert bcast_ok["type"] == "cloud_background" and bcast_ok["cloud_tasks"] == {}

    # 6e. Inject Redis smembers error on subagent_sessions_index_key -> live broadcast emits None!
    orig_smembers = backing.smembers
    idx_key = subagent_sessions_index_key(uid)

    def _failing_smembers(key: Any) -> Any:
        if key == idx_key:
            raise redis.ConnectionError("subagent index down")
        return orig_smembers(key)

    monkeypatch.setattr(backing, "smembers", _failing_smembers)
    _, bcast_err = asyncio.run(_check_sse_and_live_broadcast())
    assert bcast_err["type"] == "cloud_background" and bcast_err["cloud_tasks"] is None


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

    # 1b. Durable-first ordering: SQLite publish failure MUST NOT make suggestion visible in Redis or claim persistence!
    rid1b, mid1b = "run-unpub-sqlfail", "msg-unpub-sqlfail"
    ver1b = _seed_tail_turn(uid, cid, rid1b, mid1b, msg_index=2, encrypted=False)
    orig_publish_rec = completions.publish_recommendation

    def _fail_durable_publish(*_a: Any, **_kw: Any) -> bool:
        raise sqlite.sqlite3.OperationalError("simulated sqlite durable write failure")

    monkeypatch.setattr(completions, "publish_recommendation", _fail_durable_publish)
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("持久写失败不得写入Redis可见"),
        backing, uid, cid, rid1b, mid1b, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done 1b"}, "synthetic-model", 0,
    ))
    monkeypatch.setattr(completions, "publish_recommendation", orig_publish_rec)
    assert backing.get(reply_recommendations._key(uid, cid, rid1b, mid1b, ver1b)) is None
    assert reply_recommendations.get_result(backing, uid, cid) is None
    hist1b = reply_recommendations.read_history(backing, uid, cid, rid1b)
    assert len(hist1b["records"]) == 1 and hist1b["records"][0]["outcome"] == "publish_failed"
    assert hist1b["records"][0].get("published") is not True

    # 1c. Crash window eliminated: SQLite durable truth commits BEFORE redis.set;
    #     even if process exits / redis.set fails immediately after durable commit, zero loss on recovery!
    #     Also verify duplicate publish_recommendation for the same run deduplicates (returns False).
    rid1c, mid1c = "run-durable-crashwin", "msg-durable-crashwin"
    ver1c = _seed_tail_turn(uid, cid, rid1c, mid1c, msg_index=3, encrypted=False)

    class _FailSetRedis:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def get(self, key: Any) -> Any:
            return self._inner.get(key)

        def llen(self, key: Any) -> Any:
            return self._inner.llen(key)

        def set(self, *_a: Any, **_kw: Any) -> Any:
            raise redis.ConnectionError("simulated exit/outage before cache warm")

    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("持久真源先落盘崩溃不丢"),
        _FailSetRedis(backing), uid, cid, rid1c, mid1c, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done 1c"}, "synthetic-model", 0,
    ))
    # Cache was never warmed, yet SQLite durable truth is committed -> recovery succeeds with zero loss!
    assert backing.get(reply_recommendations._key(uid, cid, rid1c, mid1c, ver1c)) is None
    recovered_1c = reply_recommendations.get_result(backing, uid, cid)
    assert recovered_1c is not None
    assert recovered_1c["persistent"] is True
    assert recovered_1c["options"] == ["持久真源先落盘崩溃不丢"]
    # Duplicate durable publish for the already-finalized run is rejected (dedup invariant).
    assert completions.publish_recommendation(
        uid, cid, rid1c, mid1c, ver1c, False, None,
        {"outcome": "ready", "published": True, "persistent": True}, 1, json.dumps(["重复覆盖"]),
    ) is False
    # 1d. Protected offer crash window: SQLite durable truth + ProtectedReplyStore commit before redis.set -> zero loss!
    cid_prot = "synthetic-c-crash-prot"
    aid_prot = "synthetic-a-crash-prot"
    k_agent = b"p" * 32
    _seed_conv(backing, uid, cid_prot, encrypted=False, bound_agent_id=aid_prot, binding_rev="bind-p1", key_rev="rev-p1")
    rid_p, mid_p = "run-prot-crashwin", "msg-prot-crashwin"
    ver_p = _seed_tail_turn(uid, cid_prot, rid_p, mid_p, msg_index=1, encrypted=False)
    binding_p = protected_reply.binding(backing, uid, cid_prot)
    assert binding_p is not None
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("受保护持久真源崩溃不丢"),
        _FailSetRedis(backing), uid, cid_prot, rid_p, mid_p, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done p"}, "synthetic-model", 0,
        agent_binding=binding_p, agent_key=k_agent,
    ))
    assert backing.get(reply_recommendations._key(uid, cid_prot, rid_p, mid_p, ver_p)) is None
    snap_p = protected_reply.read_snapshot(backing, uid, cid_prot, include_history=True)
    assert snap_p.get("offer") is not None and snap_p["offer"]["run_id"] == rid_p
    assert open_envelope(k_agent, ReplyScope(**snap_p["offer"]["scope"]), "options", rid_p, snap_p["offer"]["ciphertext"]) == ["受保护持久真源崩溃不丢"]

    # 2. Pre-patch ordinary archive (no published/persistent flags) -> never promoted to live.
    rid2, mid2 = "run-legacy-ord", "msg-legacy-ord"
    ver2 = _seed_tail_turn(uid, cid, rid2, mid2, msg_index=4, encrypted=False)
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

    # Interleaved prune_stale_offers vs new publish (Turn 3):
    # Pause a prune caller started while tail is rid2 RIGHT BEFORE BEGIN IMMEDIATE;
    # meanwhile Turn 3 becomes the current tail and publishes its valid offer;
    # resume prune -> MUST sample live tail INSIDE BEGIN IMMEDIATE and NEVER delete Turn 3's offer!
    prune_ready = threading.Event()
    turn3_published = threading.Event()
    prune_count: dict[str, int] = {}
    orig_store_prune = protected_replies.ProtectedReplyStore.prune_stale_offers

    def _paused_once_prune(self_store: Any, p_uid: str, p_cid: str, make_pred: Any) -> int:
        if not prune_ready.is_set():
            prune_ready.set()
            turn3_published.wait(timeout=5.0)
        return orig_store_prune(self_store, p_uid, p_cid, make_pred)

    monkeypatch.setattr(protected_replies.ProtectedReplyStore, "prune_stale_offers", _paused_once_prune)

    def _run_interleaved_prune() -> None:
        prune_count["pruned"] = protected_reply.prune_stale_offers(backing, uid, cid)

    t_prune = threading.Thread(target=_run_interleaved_prune)
    t_prune.start()
    assert prune_ready.wait(timeout=5.0)

    rid3, mid3 = "run-race-3", "msg-race-3"
    _seed_tail_turn(uid, cid, rid3, mid3, msg_index=3, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("新轮发布不得被交错清理误删"),
        backing, uid, cid, rid3, mid3, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done 3"}, "synthetic-model", 0,
        agent_binding=binding, agent_key=agent_key,
    ))
    turn3_published.set()
    t_prune.join(timeout=5.0)
    monkeypatch.setattr(protected_replies.ProtectedReplyStore, "prune_stale_offers", orig_store_prune)

    assert prune_count.get("pruned") == 0
    # Turn 3's offer MUST still exist intact in ProtectedReplyStore and be readable after cache eviction!
    backing.delete(reply_recommendations._key(uid, cid, rid3, mid3, 0))
    live_res3 = reply_recommendations.get_result(backing, uid, cid)
    assert live_res3 is not None and live_res3["run_id"] == rid3
    scope3 = ReplyScope(**live_res3["scope"])
    assert open_envelope(agent_key, scope3, "options", rid3, live_res3["ciphertext"]) == ["新轮发布不得被交错清理误删"]
    with storage._connect() as db:
        row3 = db.execute("SELECT options_ciphertext, context_ciphertext FROM offers WHERE id=?", (rid3,)).fetchone()
        assert row3 is not None and row3[0] != "" and row3[1] != ""

    # Seed a completed historical sealed turn on rid3, then revoke (unbind) WITHOUT any next protected publish.
    hist_turn = "sealed-turn-keep"
    with storage._connect() as db:
        db.execute(
            "INSERT INTO turns VALUES (?,?,?,?,?,'complete')",
            (
                storage._scope(scope3), hist_turn, rid3,
                seal(agent_key, scope3, "edited-input", hist_turn, {"text": "q", "options_id": rid3}),
                seal(agent_key, scope3, "assistant-result", hist_turn, {"text": "a"}),
            ),
        )

    assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {"bound_agent_id": ""})
    # Reading snapshot after revocation reclaims offer context_ciphertext while retaining completed turns!
    assert protected_reply.read_snapshot(backing, uid, cid, include_history=True) == {}
    with storage._connect() as db:
        row = db.execute("SELECT options_ciphertext, context_ciphertext FROM offers WHERE id=?", (rid3,)).fetchone()
        assert row == ("", "")
        turns_count = db.execute("SELECT COUNT(*) FROM turns WHERE offer_id=?", (rid3,)).fetchone()[0]
        assert turns_count == 1


def test_protected_offer_two_db_commit_fault_blocks_both_adoptions_and_retries_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ProtectedReplyStore.publish commits but main SQLite publish_recommendation fails/crashes:
    - snapshot MUST NOT surface the unpublished offer (and MUST NOT delete it prematurely while tail matches),
    - BOTH standard chat_v2 adoption AND legacy POST /protected-replies MUST reject it,
    - retrying generation for the same run MUST idempotently resume without IntegrityError and succeed,
    - pre-patch finite-TTL offers remain compatible until their TTL expires."""
    uid = "synthetic-split-commit-user"
    aid = "synthetic-split-commit-agent"
    agent_key = b"s" * 32

    class _ChatAndRecModel:
        async def acompletion(self, **request: Any) -> Any:
            if reply_recommendations.RECOMMENDATION_MODEL_KWARG in request and request.get("tools"):
                async def rec() -> Any:
                    yield ToolCallStreamChunk(
                        index=0, id="s1", name=reply_recommendations.TOOL_NAME,
                        arguments_delta=json.dumps({"common_ids": [], "custom_reply": "仅在双库提交后可采纳"}, ensure_ascii=False),
                    )
                    yield FinishStreamChunk("tool_calls", {})
                return rec()

            async def chat() -> Any:
                yield TextStreamChunk("Protected assistant reply")
                yield FinishStreamChunk("stop", {})
            return chat()

    server, backing = _setup_http_server(monkeypatch, uid, _ChatAndRecModel())
    headers = {"X-Flops-Device-Id": "synthetic-split-dev"}
    # Suppress auto-scheduling from chat_v2 so we control the exact fault-injected _generate call.
    monkeypatch.setattr(reply_recommendations, "schedule", lambda *_a, **_kw: None)

    async def scenario() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://testserver",
        ) as client:
            cid = (await client.post("/api/conversations", json={"encrypted": False}, headers=headers)).json()["id"]
            backing.set(
                _agent_record_key(uid, aid),
                json.dumps({
                    "encrypted": True, "k_agent_blob": "synthetic-blob-split",
                    "key_revision": "rev-s1", "created_at": "synthetic",
                }),
            )
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid}",
                {"bound_agent_id": aid, "agent_binding_revision": "bind-s1"},
            )
            init = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "seed split commit",
                    "client_msg_id": "cmid-split-seed",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(agent_key),
                },
            )
            init.raise_for_status()

            tail = completions.recommendation_tail(uid, cid)
            assert tail is not None
            rid, mid, ver, enc = tail
            assert enc is False
            binding = protected_reply.binding(backing, uid, cid)
            assert binding is not None
            scope = ReplyScope(uid, cid, *binding, rid, mid, ver)

            # 1. Fault-inject main SQLite commit failure AFTER ProtectedReplyStore.publish commits!
            orig_pub = completions.publish_recommendation

            def _fail_main_db(*_a: Any, **_kw: Any) -> bool:
                raise sqlite.sqlite3.OperationalError("simulated crash/failure between two SQLite DBs")

            monkeypatch.setattr(completions, "publish_recommendation", _fail_main_db)
            await reply_recommendations._generate(
                _SingleOptionModel("未完成主库提交不应可采纳"),
                backing, uid, cid, rid, mid, False, None,
                _fake_main_request(), {"role": "assistant", "content": "Protected assistant reply"},
                "deepseek/synthetic", 0,
                agent_binding=binding, agent_key=agent_key,
            )
            monkeypatch.setattr(completions, "publish_recommendation", orig_pub)

            # Verify Commit 1 wrote the sealed offer (expires=0) while main SQLite recorded publish_failed.
            storage = protected_reply.store()
            with storage._connect() as db:
                row = db.execute("SELECT expires, options_ciphertext FROM offers WHERE id=?", (rid,)).fetchone()
                assert row is not None and row[0] == 0.0 and row[1] != ""
            hist = reply_recommendations.read_history(backing, uid, cid, rid)
            assert len(hist["records"]) == 1 and hist["records"][0]["outcome"] == "publish_failed"

            # Snapshot MUST NOT expose the unpublished offer AND MUST NOT wipe it prematurely while tail matches!
            snap_unpub = (await client.get(f"/api/conversations/{cid}/protected-replies/snapshot")).json()
            assert snap_unpub.get("offer") is None
            with storage._connect() as db:
                row_after_snap = db.execute("SELECT options_ciphertext FROM offers WHERE id=?", (rid,)).fetchone()
                assert row_after_snap is not None and row_after_snap[0] != ""

            # 2a. Standard chat_v2 adoption MUST reject (409) and write zero messages!
            msg_count_before = sqlite.get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1", (cid,),
            ).fetchone()[0]
            adopt_fail = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "未完成主库提交不应可采纳",
                    "client_msg_id": "cmid-split-adopt-fail",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(agent_key),
                    "protected_recommendation_adoption": {
                        "scope": {
                            "account_id": scope.account_id, "conversation_id": scope.conversation_id,
                            "agent_id": scope.agent_id, "binding_revision": scope.binding_revision,
                            "agent_key_revision": scope.agent_key_revision,
                            "source_run_id": scope.source_run_id, "source_message_id": scope.source_message_id,
                            "source_message_version": scope.source_message_version,
                        },
                        "options_id": rid,
                    },
                },
            )
            assert adopt_fail.status_code == 409
            assert sqlite.get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1", (cid,),
            ).fetchone()[0] == msg_count_before

            # 2b. Legacy POST /protected-replies MUST ALSO reject (state='revoked') and write zero turns!
            scope_dict = {
                "account_id": scope.account_id, "conversation_id": scope.conversation_id,
                "agent_id": scope.agent_id, "binding_revision": scope.binding_revision,
                "agent_key_revision": scope.agent_key_revision,
                "source_run_id": scope.source_run_id, "source_message_id": scope.source_message_id,
                "source_message_version": scope.source_message_version,
            }
            legacy_fail = await client.post(
                f"/api/conversations/{cid}/protected-replies",
                headers=headers,
                json={
                    "scope": scope_dict,
                    "options_id": rid,
                    "turn_id": "legacy-unpub-turn-1",
                    "ciphertext": seal(
                        agent_key, scope, "edited-input", "legacy-unpub-turn-1",
                        {"text": "未完成主库提交不应可采纳", "options_id": rid},
                    ),
                    "key_wire": server._wrap_kconv_wire(agent_key),
                },
            )
            assert legacy_fail.status_code == 200
            assert legacy_fail.json()["state"] == "revoked"
            with storage._connect() as db:
                assert db.execute("SELECT COUNT(*) FROM turns WHERE offer_id=?", (rid,)).fetchone()[0] == 0

            # 3. Retry _generate for the SAME run after DB recovers -> NO IntegrityError, completes publication!
            await reply_recommendations._generate(
                _SingleOptionModel("重试幂等恢复成功"),
                backing, uid, cid, rid, mid, False, None,
                _fake_main_request(), {"role": "assistant", "content": "Protected assistant reply"},
                "deepseek/synthetic", 0,
                agent_binding=binding, agent_key=agent_key,
            )
            snap_ok = (await client.get(f"/api/conversations/{cid}/protected-replies/snapshot")).json()
            assert snap_ok.get("offer") is not None and snap_ok["offer"]["options_id"] == rid
            assert open_envelope(agent_key, scope, "options", rid, snap_ok["offer"]["ciphertext"]) == ["重试幂等恢复成功"]

            # Duplicate publish after completion is rejected idempotently (does NOT overwrite published offer).
            assert storage.publish(
                scope, agent_key, rid, ["不得覆盖已发布"],
                [{"role": "user", "content": "x"}], protected_replies.NO_EXPIRY, "deepseek/synthetic",
                authorized=lambda s: protected_reply.authorized(backing, s),
                can_replace_unpublished=lambda s: (
                    protected_reply.offer_publication_state(s, rid, allow_legacy_unexpired=False) == "unpublished"
                ),
            ) is False

            # 3b. Query failure on main SQLite publication check -> state is 'unknown' (fail-closed!),
            #     so NEITHER direct storage.publish NOR full _generate retry may overwrite the published sealed offer!
            orig_rec_for_tail = completions.recommendation_for_tail

            def _fail_rec_for_tail(*_a: Any, **_kw: Any) -> Any:
                raise sqlite.sqlite3.OperationalError("simulated main db read error")

            monkeypatch.setattr(completions, "recommendation_for_tail", _fail_rec_for_tail)
            assert protected_reply.offer_publication_state(scope, rid, allow_legacy_unexpired=False) == "unknown"
            assert protected_reply.offer_published(scope, rid) is False
            assert storage.publish(
                scope, agent_key, rid, ["查询异常不得覆盖已发布"],
                [{"role": "user", "content": "x"}], protected_replies.NO_EXPIRY, "deepseek/synthetic",
                authorized=lambda s: protected_reply.authorized(backing, s),
                can_replace_unpublished=lambda s: (
                    protected_reply.offer_publication_state(s, rid, allow_legacy_unexpired=False) == "unpublished"
                ),
            ) is False
            await reply_recommendations._generate(
                _SingleOptionModel("全链路查询异常也不得覆盖已发布"),
                backing, uid, cid, rid, mid, False, None,
                _fake_main_request(), {"role": "assistant", "content": "Protected assistant reply"},
                "deepseek/synthetic", 0,
                agent_binding=binding, agent_key=agent_key,
            )
            monkeypatch.setattr(completions, "recommendation_for_tail", orig_rec_for_tail)
            backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
            snap_unchanged = (await client.get(f"/api/conversations/{cid}/protected-replies/snapshot")).json()
            assert snap_unchanged.get("offer") is not None
            assert open_envelope(agent_key, scope, "options", rid, snap_unchanged["offer"]["ciphertext"]) == [
                "重试幂等恢复成功",
            ]

            # 3c. Transient Redis failure inside publish_recommendation's verify callback (returns False without raising):
            #     MUST record outcome='publish_failed' (NOT terminal unpublished 'ready') so explicit retry succeeds once Redis recovers!
            cid_rv = (await client.post("/api/conversations", json={"encrypted": False}, headers=headers)).json()["id"]
            assert patch_conversation_root_meta(
                backing, f"conversation:{uid}:{cid_rv}",
                {"bound_agent_id": aid, "agent_binding_revision": "bind-rv1"},
            )
            init_rv = await client.post(
                f"/api/conversations/{cid_rv}/chat_v2",
                headers=headers,
                json={
                    "message": "seed redis verify blip",
                    "client_msg_id": "cmid-rv-seed",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(agent_key),
                },
            )
            init_rv.raise_for_status()
            tail_rv = completions.recommendation_tail(uid, cid_rv)
            assert tail_rv is not None
            rid_rv, mid_rv, ver_rv, _ = tail_rv
            binding_rv = protected_reply.binding(backing, uid, cid_rv)
            assert binding_rv is not None
            scope_rv = ReplyScope(uid, cid_rv, *binding_rv, rid_rv, mid_rv, ver_rv)

            orig_pub_rec = completions.publish_recommendation
            fail_redis_during_verify = {"active": False}
            orig_backing_get = backing.get

            def _blip_get(k: Any) -> Any:
                if fail_redis_during_verify["active"]:
                    raise redis.ConnectionError("transient redis read blip during tx verify")
                return orig_backing_get(k)

            def _wrap_pub_rec(*args: Any, **kwargs: Any) -> bool:
                orig_verify = kwargs.get("verify")

                def _blip_verify() -> bool:
                    fail_redis_during_verify["active"] = True
                    try:
                        return bool(orig_verify()) if callable(orig_verify) else True
                    finally:
                        fail_redis_during_verify["active"] = False

                kwargs["verify"] = _blip_verify
                return orig_pub_rec(*args, **kwargs)

            monkeypatch.setattr(backing, "get", _blip_get)
            monkeypatch.setattr(completions, "publish_recommendation", _wrap_pub_rec)
            await reply_recommendations._generate(
                _SingleOptionModel("校验闪断不应锁死终态"),
                backing, uid, cid_rv, rid_rv, mid_rv, False, None,
                _fake_main_request(), {"role": "assistant", "content": "Protected assistant reply"},
                "deepseek/synthetic", 0,
                agent_binding=binding_rv, agent_key=agent_key,
            )
            monkeypatch.setattr(completions, "publish_recommendation", orig_pub_rec)
            monkeypatch.setattr(backing, "get", orig_backing_get)

            # Verify: NOT visible, NOT adoptable, AND main SQLite recorded publish_failed (NOT terminal ready)!
            hist_rv = reply_recommendations.read_history(backing, uid, cid_rv, rid_rv)
            assert len(hist_rv["records"]) == 1 and hist_rv["records"][0]["outcome"] == "publish_failed"
            assert hist_rv["records"][0].get("published") is not True
            assert (await client.get(f"/api/conversations/{cid_rv}/protected-replies/snapshot")).json().get("offer") is None

            # Explicit retry once Redis is healthy -> resumes from publish_failed and publishes cleanly!
            await reply_recommendations._generate(
                _SingleOptionModel("Redis恢复后显式重试成功"),
                backing, uid, cid_rv, rid_rv, mid_rv, False, None,
                _fake_main_request(), {"role": "assistant", "content": "Protected assistant reply"},
                "deepseek/synthetic", 0,
                agent_binding=binding_rv, agent_key=agent_key,
            )
            snap_rv_ok = (await client.get(f"/api/conversations/{cid_rv}/protected-replies/snapshot")).json()
            assert snap_rv_ok.get("offer") is not None and snap_rv_ok["offer"]["options_id"] == rid_rv
            assert open_envelope(agent_key, scope_rv, "options", rid_rv, snap_rv_ok["offer"]["ciphertext"]) == [
                "Redis恢复后显式重试成功",
            ]

            # Standard chat_v2 adoption NOW succeeds (200)!
            adopt_ok = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": "重试幂等恢复成功",
                    "client_msg_id": "cmid-split-adopt-ok",
                    "device_id": headers["X-Flops-Device-Id"],
                    "k_agent_wire": server._wrap_kconv_wire(agent_key),
                    "protected_recommendation_adoption": {"scope": scope_dict, "options_id": rid},
                },
            )
            assert adopt_ok.status_code == 200

            # 4. Pre-patch historical compatibility: unexpired finite-TTL offer without main DB `published=1`
            #    remains adoptable during rolling upgrade, and stops being eligible once expired.
            cid_leg = "synthetic-c-prepatch-prot"
            _seed_conv(backing, uid, cid_leg, encrypted=False, bound_agent_id=aid, binding_rev="bind-s1", key_rev="rev-s1")
            rid_leg, mid_leg = "run-prepatch-prot", "msg-prepatch-prot"
            ver_leg = _seed_tail_turn(uid, cid_leg, rid_leg, mid_leg, msg_index=1, encrypted=False)
            binding_leg = protected_reply.binding(backing, uid, cid_leg)
            assert binding_leg is not None
            scope_leg = ReplyScope(uid, cid_leg, *binding_leg, rid_leg, mid_leg, ver_leg)
            assert storage.publish(
                scope_leg, agent_key, rid_leg, ["旧版有限期受保护建议"],
                [{"role": "user", "content": "hi"}], time.time() + 300.0, "deepseek/synthetic",
                authorized=lambda s: protected_reply.authorized(backing, s),
            ) is True
            assert protected_reply.offer_published(scope_leg, rid_leg) is True
            with storage._connect() as db:
                db.execute("UPDATE offers SET expires=? WHERE id=?", (time.time() - 5.0, rid_leg))
            assert protected_reply.offer_published(scope_leg, rid_leg) is False

    asyncio.run(scenario())


def test_mid_generation_redis_blip_records_publish_failed_while_real_revocation_stays_obsolete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """During the 0.35s in-flight LLM authorization poll:
    - A transient Redis read error MUST fail closed (cancel stream, publish nothing),
      yet archive `publish_failed` (NOT terminal `obsolete`) so explicit retry after recovery succeeds.
    - A genuine revocation (Agent unbound) MUST cancel stream and archive terminal `obsolete`,
      so subsequent explicit retries cannot resurrect the revoked run."""
    backing = redis.Redis(db=7)
    uid = "synthetic-midgen-user"
    aid = "synthetic-midgen-agent"
    agent_key = b"m" * 32

    # 1. Transient Redis error during mid-generation poll -> fail-closed cancel + publish_failed -> explicit retry succeeds!
    cid1 = "synthetic-midgen-blip"
    _seed_conv(backing, uid, cid1, encrypted=False, bound_agent_id=aid, binding_rev="bind-m1", key_rev="rev-m1")
    rid1, mid1 = "run-midgen-blip", "msg-midgen-blip"
    ver1 = _seed_tail_turn(uid, cid1, rid1, mid1, msg_index=1, encrypted=False)
    binding1 = protected_reply.binding(backing, uid, cid1)
    assert binding1 is not None
    scope1 = ReplyScope(uid, cid1, *binding1, rid1, mid1, ver1)

    orig_get = backing.get
    blip = {"on": False}
    cancelled = {"hit": False}

    class _SlowBlipModel:
        async def acompletion(self, **_request: Any) -> Any:
            async def _stream() -> Any:
                blip["on"] = True
                try:
                    await asyncio.sleep(2.0)
                    yield ToolCallStreamChunk(
                        index=0, id="c1", name=reply_recommendations.TOOL_NAME,
                        arguments_delta=json.dumps({"common_ids": [], "custom_reply": "不应完成"}, ensure_ascii=False),
                    )
                    yield FinishStreamChunk("tool_calls", {})
                except asyncio.CancelledError:
                    cancelled["hit"] = True
                    raise
            return _stream()

    def _failing_get(k: Any) -> Any:
        if blip["on"]:
            raise redis.ConnectionError("transient redis blip mid-generation")
        return orig_get(k)

    monkeypatch.setattr(backing, "get", _failing_get)
    asyncio.run(reply_recommendations._generate(
        _SlowBlipModel(), backing, uid, cid1, rid1, mid1, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
        agent_binding=binding1, agent_key=agent_key,
    ))
    blip["on"] = False
    monkeypatch.setattr(backing, "get", orig_get)

    # Stream was cancelled fail-closed, nothing published, and archive is recoverable `publish_failed` (NOT `obsolete`)!
    assert cancelled["hit"] is True
    assert backing.get(reply_recommendations._key(uid, cid1, rid1, mid1, ver1)) is None
    assert protected_reply.read_snapshot(backing, uid, cid1, include_history=True).get("offer") is None
    hist1 = reply_recommendations.read_history(backing, uid, cid1, rid1)
    assert len(hist1["records"]) == 1 and hist1["records"][0]["outcome"] == "publish_failed"

    # Explicit retry once Redis recovers -> succeeds and publishes cleanly!
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("生成中闪断恢复后重试成功"),
        backing, uid, cid1, rid1, mid1, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
        agent_binding=binding1, agent_key=agent_key,
    ))
    snap1 = protected_reply.read_snapshot(backing, uid, cid1, include_history=True)
    assert snap1.get("offer") is not None and snap1["offer"]["options_id"] == rid1
    assert open_envelope(agent_key, scope1, "options", rid1, snap1["offer"]["ciphertext"]) == [
        "生成中闪断恢复后重试成功",
    ]

    # 2. Genuine revocation (unbind) during mid-generation poll -> cancels stream & archives terminal `obsolete`!
    cid2 = "synthetic-midgen-revoke"
    _seed_conv(backing, uid, cid2, encrypted=False, bound_agent_id=aid, binding_rev="bind-m2", key_rev="rev-m1")
    rid2, mid2 = "run-midgen-revoke", "msg-midgen-revoke"
    _seed_tail_turn(uid, cid2, rid2, mid2, msg_index=1, encrypted=False)
    binding2 = protected_reply.binding(backing, uid, cid2)
    assert binding2 is not None
    cancelled2 = {"hit": False}

    class _SlowRevokeModel:
        async def acompletion(self, **_request: Any) -> Any:
            async def _stream() -> Any:
                # Definitively unbind the Agent while LLM generation is running.
                assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid2}", {"bound_agent_id": ""})
                try:
                    await asyncio.sleep(2.0)
                    yield FinishStreamChunk("stop", {})
                except asyncio.CancelledError:
                    cancelled2["hit"] = True
                    raise
            return _stream()

    asyncio.run(reply_recommendations._generate(
        _SlowRevokeModel(), backing, uid, cid2, rid2, mid2, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
        agent_binding=binding2, agent_key=agent_key,
    ))
    assert cancelled2["hit"] is True
    # Re-bind with same binding_rev to verify terminal `obsolete` row CANNOT be resurrected by explicit retry!
    assert patch_conversation_root_meta(
        backing, f"conversation:{uid}:{cid2}", {"bound_agent_id": aid, "agent_binding_revision": "bind-m2"},
    )
    hist2 = reply_recommendations.read_history(backing, uid, cid2, rid2)
    assert len(hist2["records"]) == 1 and hist2["records"][0]["outcome"] == "obsolete"
    asyncio.run(reply_recommendations._generate(
        _SingleOptionModel("明确撤权后不得复活"),
        backing, uid, cid2, rid2, mid2, False, None,
        _fake_main_request(), {"role": "assistant", "content": "done"}, "synthetic-model", 0,
        agent_binding=binding2, agent_key=agent_key,
    ))
    assert protected_reply.read_snapshot(backing, uid, cid2, include_history=True).get("offer") is None
    hist2_after = reply_recommendations.read_history(backing, uid, cid2, rid2)
    assert len(hist2_after["records"]) == 1 and hist2_after["records"][0]["outcome"] == "obsolete"


def test_builtin_catalog_schema_prompt_and_parser_reflect_v6_updates() -> None:
    expected = {
        "show_example": ("给我一个例子", "Give me an example"),
        "summarize": ("总结一下", "Summarize that"),
        "next_steps": ("下一步怎么做？", "What should I do next?"),
        "continue": ("继续", "Continue"),
        "go_ahead": ("就这么做", "Go ahead with that"),
        "what_next": ("接下来呢？", "What comes next?"),
        "after_done_next": ("我做完了，然后呢？", "I've done it. What's next?"),
        "ok": ("OK", "OK"),
        "commit_push_sync": ("代码提交推送同步", "Commit, push, and sync the code"),
        "summarize_task_status": ("概括一下任务状态", "Summarize the task status"),
        reply_recommendations.PROGRESS_ID: ("进展如何", "How is it going?"),
        "retry": ("重试", "Retry"),
        "any_wrap_up_left": ("好的，是否还有什么收尾工作要做", "Okay, is there anything left to wrap up?"),
        "consider_this_done": ("那这件事就算是结束了", "So we can consider this done"),
    }
    assert reply_recommendations.CATALOG_VERSION == 6
    assert reply_recommendations.CATALOG == expected
    assert "explain_more" not in reply_recommendations.CATALOG

    enum_ids = reply_recommendations.TOOL_SCHEMA["function"]["parameters"]["properties"]["common_ids"]["items"]["enum"]
    assert enum_ids == list(expected)
    assert "any_wrap_up_left" in enum_ids
    assert "consider_this_done" in enum_ids
    assert "explain_more" not in enum_ids

    for locale in (0, 1):
        req = reply_recommendations.build_request(
            _fake_main_request(), {"role": "assistant", "content": "Done."}, "synthetic-model", locale,
        )
        prompt = req["messages"][-1]["content"]
        labels = {key: pair[locale] for key, pair in expected.items()}
        assert f"Common options (catalog v{reply_recommendations.CATALOG_VERSION}): " in prompt
        assert json.dumps(labels, ensure_ascii=False) in prompt
        assert "explain_more" not in prompt
        assert "再解释一下" not in prompt
        assert "Explain a bit more" not in prompt

        parsed_new = reply_recommendations.parse_options(
            json.dumps({"common_ids": ["any_wrap_up_left", "consider_this_done"], "custom_reply": None}),
            locale,
        )
        assert parsed_new == [expected["any_wrap_up_left"][locale], expected["consider_this_done"][locale]]

        for invalid_ids in (["explain_more"], ["ok", "explain_more"]):
            with pytest.raises(reply_recommendations.InvalidRecommendation):
                reply_recommendations.parse_options(
                    json.dumps({"common_ids": invalid_ids, "custom_reply": None}),
                    locale,
                )


def test_generate_allows_new_catalog_ids_rejects_removed_id_and_preserves_legacy_stored_options() -> None:
    backing = redis.Redis(db=7)
    uid = "synthetic-u-catalog-v6"

    class _CommonIdsModel:
        def __init__(self, common_ids: list[str]) -> None:
            self.common_ids = common_ids

        async def acompletion(self, **_request: Any) -> Any:
            ids = self.common_ids

            async def _stream() -> Any:
                yield ToolCallStreamChunk(
                    index=0,
                    id="call-cat",
                    name=reply_recommendations.TOOL_NAME,
                    arguments_delta=json.dumps({"common_ids": ids, "custom_reply": None}, ensure_ascii=False),
                )
                yield FinishStreamChunk("tool_calls", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})

            return _stream()

    # 1. Model selecting both new IDs succeeds and persists exact Chinese copy.
    cid_new = "synthetic-c-cat-new"
    rid_new, mid_new = "run-cat-new", "msg-cat-new"
    _seed_conv(backing, uid, cid_new, encrypted=False)
    _seed_tail_turn(uid, cid_new, rid_new, mid_new, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _CommonIdsModel(["any_wrap_up_left", "consider_this_done"]),
        backing, uid, cid_new, rid_new, mid_new, False, None,
        _fake_main_request(), {"role": "assistant", "content": "已处理完成"}, "synthetic-model", 0,
    ))
    live_new = reply_recommendations.get_result(backing, uid, cid_new)
    assert live_new is not None
    assert live_new["options"] == ["好的，是否还有什么收尾工作要做", "那这件事就算是结束了"]

    # 2. Model selecting removed ID `explain_more` is rejected as invalid_output and not published.
    cid_old = "synthetic-c-cat-removed"
    rid_old, mid_old = "run-cat-removed", "msg-cat-removed"
    _seed_conv(backing, uid, cid_old, encrypted=False)
    _seed_tail_turn(uid, cid_old, rid_old, mid_old, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _CommonIdsModel(["explain_more"]),
        backing, uid, cid_old, rid_old, mid_old, False, None,
        _fake_main_request(), {"role": "assistant", "content": "说明如下"}, "synthetic-model", 0,
    ))
    assert reply_recommendations.get_result(backing, uid, cid_old) is None
    hist_old = reply_recommendations.read_history(backing, uid, cid_old, rid_old)
    assert len(hist_old["records"]) == 1 and hist_old["records"][0]["outcome"] == "invalid_output"

    # 3. Historical persisted recommendations containing removed text ("再解释一下") stay readable
    # from Redis cache, SQLite archive recovery, and history API without invalidation.
    cid_legacy = "synthetic-c-cat-legacy"
    rid_legacy, mid_legacy = "run-cat-legacy", "msg-cat-legacy"
    _seed_conv(backing, uid, cid_legacy, encrypted=False)
    ver_legacy = _seed_tail_turn(uid, cid_legacy, rid_legacy, mid_legacy, encrypted=False)
    legacy_options = ["再解释一下", "总结一下"]
    assert completions.publish_recommendation(
        uid, cid_legacy, rid_legacy, mid_legacy, ver_legacy, False, None,
        {"outcome": "ready", "published": True, "persistent": True, "call": None},
        len(legacy_options),
        json.dumps(legacy_options, ensure_ascii=False),
    )
    backing.set(
        reply_recommendations._key(uid, cid_legacy, rid_legacy, mid_legacy, ver_legacy),
        json.dumps({
            "conversation_id": cid_legacy,
            "run_id": rid_legacy,
            "assistant_msg_id": mid_legacy,
            "message_version": ver_legacy,
            "persistent": True,
            "expires_at": time.time() + reply_recommendations.COMPAT_TTL,
            "options": legacy_options,
        }, ensure_ascii=False),
    )
    cached_legacy = reply_recommendations.get_result(backing, uid, cid_legacy)
    assert cached_legacy is not None and cached_legacy["options"] == legacy_options

    backing.delete(reply_recommendations._key(uid, cid_legacy, rid_legacy, mid_legacy, ver_legacy))
    recovered_legacy = reply_recommendations.get_result(backing, uid, cid_legacy)
    assert recovered_legacy is not None and recovered_legacy["options"] == legacy_options

    hist_legacy = reply_recommendations.read_history(backing, uid, cid_legacy, rid_legacy, include_options=True)
    assert len(hist_legacy["records"]) == 1 and hist_legacy["records"][0]["options"] == legacy_options


def test_build_request_prompt_weighs_full_context_and_preserves_prefix_and_guardrails() -> None:
    prefix_messages = [
        {"role": "system", "content": "Agent memory: user prefers concise progress recaps before deploy."},
        {"role": "user", "content": "帮我重构支付模块并跑完回归测试"},
        {"role": "assistant", "content": "已启动后台子任务执行测试。"},
        {"role": "user", "content": "【后台任务完成】回归测试阶段 1 通过，继续阶段 2。"},
        {"role": "assistant", "content": "阶段 1 已通过，继续执行阶段 2。"},
        {"role": "user", "content": "【后台任务完成】阶段 2 已全部完成。"},
    ]
    main = {
        "messages": prefix_messages,
        "tools": [reply_recommendations.TOOL_SCHEMA],
        "prompt_cache_key": "cache-prefix-key",
        "fallbacks": ["fallback-model"],
        "stop": ["END"],
    }
    answer = {"role": "assistant", "content": "两阶段回归都通过了，下一步建议先核对变更摘要再决定是否上线。"}

    req = reply_recommendations.build_request(main, answer, "synthetic-model", 0, background_pending=False)
    assert req["messages"][:-2] == prefix_messages
    assert req["messages"][-2] == answer
    assert req["messages"][-1]["role"] == "user"
    assert req["tools"] == [reply_recommendations.TOOL_SCHEMA]
    assert req["prompt_cache_key"] == "cache-prefix-key"
    assert "fallbacks" not in req and "stop" not in req
    assert req["num_retries"] == 0

    prompt = req["messages"][-1]["content"]
    # Emphasizes full-context weighing: awareness after autonomous turns, project progress & evidenced habits, assistant next actions, and multi-direction choices.
    assert "Weigh the full visible context rather than only the final reply" in prompt
    assert "autonomous, background, or system-triggered turns" in prompt
    assert "topic recall or stage-progress sync" in prompt
    assert "overall project/task progress and user habits directly evidenced in the conversation or memory" in prompt
    assert "next actions, recommendations, or still-pending user steps mentioned by the assistant" in prompt
    assert "when there are real, clear next directions for the user to choose among" in prompt
    assert "turn those distinct directions into separate ready-to-send choices rather than picking one on the user's behalf" in prompt
    assert "do not invent artificial branches when no real choice exists" in prompt
    assert "ready-to-send replies or instructions" in prompt

    # Removes overly narrow final-reply tunnel vision and hardcoded restart/export examples.
    assert "Focus on the final assistant reply" not in prompt
    assert "我已重启" not in prompt
    assert "I've restarted" not in prompt
    assert "showed Failed" not in prompt

    # Preserves epistemic, decision, authorization, tool, and length guardrails aligned with custom_replies schema.
    assert "do not assume the user forgot, already acted, or saw an outcome" in prompt
    assert "do not invent unstated habits" in prompt
    assert "do not fabricate check results or statuses" in prompt
    assert "do not make unconfirmed important decisions by default" in prompt
    assert "credentials, disclosure of private data, slash or shell commands, or new authorization for consequential actions" in prompt
    assert f"Use {reply_recommendations.TOOL_NAME} exactly once" in prompt
    assert "Use 0–3 distinct common IDs and 0–3 distinct custom replies in the user's language" in prompt
    assert "each custom reply at most 20 Han characters and 15 other words" in prompt
    assert "so that common_ids + custom_replies total 1–3 (never 0 or more than 3)" in prompt
    assert "Use an empty array [] for common_ids or custom_replies when unused." in prompt
    assert "Set custom_reply to null" not in prompt
    assert "background task started in this run is still pending" not in prompt

    req_pending = reply_recommendations.build_request(main, answer, "synthetic-model", 1, background_pending=True)
    prompt_pending = req_pending["messages"][-1]["content"]
    assert "At least one background task started in this run is still pending." in prompt_pending
    assert f"You may offer {reply_recommendations.PROGRESS_ID} if it is useful" in prompt_pending


def test_custom_replies_schema_parser_validation_legacy_compat_and_e2e_persistence() -> None:
    fn = reply_recommendations.TOOL_SCHEMA["function"]
    params = fn["parameters"]
    assert "1–3 total" in fn["description"]
    assert params["required"] == ["common_ids", "custom_replies"]
    assert params["additionalProperties"] is False
    assert "custom_reply" not in params["properties"]
    assert "1–3" in params["properties"]["common_ids"]["description"]
    assert params["properties"]["custom_replies"] == {
        "type": "array",
        "description": "0–3 distinct short custom replies; combined with common_ids must total 1–3.",
        "items": {"type": "string"},
        "minItems": 0,
        "maxItems": 3,
    }

    # 1. Up to 3 distinct custom directions, mixed combinations, emoji, and developer prose (no false positives).
    three_dirs = ["按方案A走Redis", "按方案B走SQLite", "先对比两个方案的利弊"]
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": [], "custom_replies": three_dirs}, ensure_ascii=False), 0,
    ) == three_dirs
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": [], "custom_replies": ["👍"]}, ensure_ascii=False), 0,
    ) == ["👍"]
    for benign in (
        "例" * 20 + " " + "word " * 15,
        "± × ÷ √ ∞ ≈ ≠ ≤ ≥",
        "∀∃∈∉⊂⊃∩∪∞",
        "看下ask-1234567890abcdef1234567890",
        "帮我检查 api_key 配置和 Bearer token 过期原因",
        "先跑 pytest 并检查 git status",
        "对比方案 A（Redis）和方案 B（SQLite），列出风险",
    ):
        assert reply_recommendations.parse_options(
            json.dumps({"common_ids": [], "custom_replies": [benign]}, ensure_ascii=False), 0,
        ) == [benign.strip()]
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": ["summarize_task_status"], "custom_replies": ["先补边界测试", "直接准备上线"]}, ensure_ascii=False),
        0,
        handoff=False,
    ) == ["概括一下任务状态", "先补边界测试", "直接准备上线"]
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": ["summarize_task_status"], "custom_replies": ["先补边界测试", "直接准备上线"]}, ensure_ascii=False),
        0,
        handoff=True,
    ) == ["先补边界测试", "直接准备上线", "概括一下任务状态"]
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": ["any_wrap_up_left", "consider_this_done"], "custom_replies": []}, ensure_ascii=False), 1,
    ) == [
        reply_recommendations.CATALOG["any_wrap_up_left"][1],
        reply_recommendations.CATALOG["consider_this_done"][1],
    ]

    # 2. Backward compatibility for legacy {"common_ids", "custom_reply"} payloads.
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": ["ok"], "custom_reply": None}), 0,
    ) == ["OK"]
    assert reply_recommendations.parse_options(
        json.dumps({"common_ids": ["ok"], "custom_reply": "继续核对"}, ensure_ascii=False), 0, handoff=True,
    ) == ["继续核对", "OK"]

    # 3. Strict rejection of invalid shapes, counts, duplicates, control chars, slash commands,
    #    over-length/punctuation bombs, and high-confidence credential literals.
    invalid_payloads = [
        json.dumps({"common_ids": [], "custom_replies": []}),
        json.dumps({"common_ids": [], "custom_replies": ["a", "b", "c", "d"]}),
        json.dumps({"common_ids": ["ok"], "custom_replies": ["a", "b", "c"]}),
        json.dumps({"common_ids": ["ok", "continue"], "custom_replies": ["a", "b"]}),
        json.dumps({"common_ids": [], "custom_replies": "not-a-list"}),
        json.dumps({"common_ids": [], "custom_replies": [None]}),
        json.dumps({"common_ids": [], "custom_replies": [123]}),
        json.dumps({"common_ids": [], "custom_reply": None, "custom_replies": []}),
        json.dumps({"common_ids": [], "custom_replies": ["a"], "extra": 1}),
        json.dumps({"common_ids": [], "custom_replies": ["Option A", "  option a "]}),
        json.dumps({"common_ids": ["ok"], "custom_replies": ["ok"]}),
        json.dumps({"common_ids": [], "custom_replies": ["正常方向", "   "]}),
        json.dumps({"common_ids": [], "custom_replies": ["正常方向", "/skill run"]}),
        json.dumps({"common_ids": [], "custom_replies": ["正常方向", "第一行\n第二行"]}),
        json.dumps({"common_ids": [], "custom_replies": ["正常方向", "字" * 21]}),
        json.dumps({"common_ids": [], "custom_replies": ["正常方向", " ".join(["word"] * 16)]}),
        json.dumps({"common_ids": [], "custom_replies": ["." * 500]}),
        json.dumps({"common_ids": [], "custom_replies": ["." * 33]}),
        json.dumps({"common_ids": [], "custom_replies": ["ok" + "!" * 33]}),
        json.dumps({"common_ids": [], "custom_replies": [" " * 260 + "ok"]}),
        json.dumps({"common_ids": [], "custom_replies": ["a" * 201]}),
        json.dumps({"common_ids": [], "custom_replies": ["用 sk-1234567890abcdef1234567890 登录"]}),
        json.dumps({"common_ids": [], "custom_replies": ["用sk-1234567890abcdef1234567890登录"]}),
        json.dumps({"common_ids": [], "custom_replies": ["Bearer abcdefghijklmnopqrstuvwxyz1234"]}),
        json.dumps({"common_ids": [], "custom_replies": ["发Bearer abcdefghijklmnopqrstuvwxyz1234给我"]}),
        json.dumps({"common_ids": [], "custom_replies": ["-----BEGIN RSA PRIVATE KEY-----"]}),
        json.dumps({"common_ids": [], "custom_replies": ["ghp_1234567890abcdefghij123456"]}),
        json.dumps({"common_ids": [], "custom_replies": ["用ghp_1234567890abcdefghij123456拉代码"]}),
        json.dumps({"common_ids": [], "custom_replies": ["AKIAIOSFODNN7EXAMPLE"]}),
        json.dumps({"common_ids": [], "custom_replies": ["用AKIAIOSFODNN7EXAMPLE登录"]}),
        json.dumps({"common_ids": [], "custom_replies": ["eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop"]}),
        json.dumps({"common_ids": [], "custom_replies": ["用eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijklmnop验证"]}),
        '{"common_ids": [], "custom_replies": ["a"], "custom_replies": ["b"]}',
    ]
    for raw in invalid_payloads:
        with pytest.raises(reply_recommendations.InvalidRecommendation):
            reply_recommendations.parse_options(raw, 0)

    # 4. End-to-end _generate persistence and archive recovery for 3 distinct custom direction options.
    backing = redis.Redis(db=7)
    uid = "synthetic-u-multi-custom"
    cid = "synthetic-c-multi-custom"
    rid, mid = "run-multi-custom", "msg-multi-custom"
    _seed_conv(backing, uid, cid, encrypted=False)
    ver = _seed_tail_turn(uid, cid, rid, mid, encrypted=False)

    class _MultiCustomModel:
        async def acompletion(self, **_request: Any) -> Any:
            async def _stream() -> Any:
                yield ToolCallStreamChunk(
                    index=0,
                    id="call-multi-custom",
                    name=reply_recommendations.TOOL_NAME,
                    arguments_delta=json.dumps({"common_ids": [], "custom_replies": three_dirs}, ensure_ascii=False),
                )
                yield FinishStreamChunk("tool_calls", {"prompt_tokens": 12, "completion_tokens": 18, "total_tokens": 30})

            return _stream()

    asyncio.run(reply_recommendations._generate(
        _MultiCustomModel(),
        backing, uid, cid, rid, mid, False, None,
        _fake_main_request(), {"role": "assistant", "content": "有方案A和方案B两条路，你倾向哪种？"}, "synthetic-model", 0,
    ))
    live = reply_recommendations.get_result(backing, uid, cid)
    assert live is not None and live["options"] == three_dirs
    backing.delete(reply_recommendations._key(uid, cid, rid, mid, ver))
    recovered = reply_recommendations.get_result(backing, uid, cid)
    assert recovered is not None and recovered["options"] == three_dirs


def test_collect_requires_provable_terminal_and_blocks_refusal_truncation_via_real_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.llm_system import responses_backend
    from agent.llm_system.stream_chunks import adapt_litellm_stream

    backing = redis.Redis(db=7)
    uid = "synthetic-u-terminal-guard"
    valid_args = json.dumps({"common_ids": [], "custom_replies": ["继续方案A", "改为方案B"]}, ensure_ascii=False)

    class _ChatAdapterModel:
        """Runs raw OpenAI chat.completion.chunk frames through the real adapt_litellm_stream adapter."""

        def __init__(self, raw_chunks: list[dict[str, Any]]) -> None:
            self.raw_chunks = raw_chunks

        async def acompletion(self, **_request: Any) -> Any:
            raw_chunks = self.raw_chunks

            async def _raw_stream() -> Any:
                for frame in raw_chunks:
                    yield frame

            return adapt_litellm_stream(_raw_stream())

    def _tool_frame() -> dict[str, Any]:
        return {
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": 0,
                        "id": "call-term",
                        "function": {"name": reply_recommendations.TOOL_NAME, "arguments": valid_args},
                    }],
                },
                "finish_reason": None,
            }],
        }

    # 1. Real Chat Completions adapter: EOF without terminal, usage-only without terminal,
    #    delta.refusal + stop/tool_calls, filtered/truncated reasons, and unknown abnormal reasons
    #    must all be rejected without misleading finish_reason="stop".
    bad_chat_cases: list[tuple[str, list[dict[str, Any]], str | None]] = [
        ("eof_no_finish", [_tool_frame()], None),
        (
            "usage_only_no_finish",
            [_tool_frame(), {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}],
            None,
        ),
        (
            "refusal_then_stop",
            [
                _tool_frame(),
                {"choices": [{"index": 0, "delta": {"refusal": "I cannot comply."}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ],
            "refusal",
        ),
        (
            "refusal_then_tool_calls",
            [
                {"choices": [{"index": 0, "delta": {"refusal": "Blocked."}, "finish_reason": None}]},
                _tool_frame(),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ],
            "refusal",
        ),
        (
            "content_filter",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]}],
            "content_filter",
        ),
        (
            "content_filter_upper",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "CONTENT_FILTER"}]}],
            "content_filter",
        ),
        (
            "length",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}],
            "length",
        ),
        (
            "max_tokens",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "max_tokens"}]}],
            "max_tokens",
        ),
        (
            "max_output_tokens",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "max_output_tokens"}]}],
            "max_output_tokens",
        ),
        (
            "safety",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "safety"}]}],
            "safety",
        ),
        (
            "content_filter_then_stop",
            [
                _tool_frame(),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ],
            "content_filter",
        ),
        (
            "stop_then_unknown_abnormal",
            [
                _tool_frame(),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "pause_turn"}]},
            ],
            None,
        ),
        (
            "unknown_abnormal_then_stop",
            [
                _tool_frame(),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "pause_turn"}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ],
            None,
        ),
    ]
    for label, frames, expected_reason in bad_chat_cases:
        cid = f"synthetic-c-chat-bad-{label}"
        rid, mid = f"run-chat-bad-{label}", f"msg-chat-bad-{label}"
        _seed_conv(backing, uid, cid, encrypted=False)
        _seed_tail_turn(uid, cid, rid, mid, encrypted=False)
        asyncio.run(reply_recommendations._generate(
            _ChatAdapterModel(frames),
            backing, uid, cid, rid, mid, False, None,
            _fake_main_request(), {"role": "assistant", "content": "ok"}, "synthetic-model", 0,
        ))
        assert reply_recommendations.get_result(backing, uid, cid) is None, label
        hist = reply_recommendations.read_history(backing, uid, cid, rid)
        assert len(hist["records"]) == 1, label
        rec = hist["records"][0]
        assert rec["outcome"] == "invalid_output", label
        assert rec["option_count"] == 0, label
        assert rec["call"].get("finish_reason") == expected_reason, label

    # 2. Real Chat Completions adapter: normal terminals (including trailing usage-only chunk) succeed.
    ok_chat_cases: list[tuple[str, list[dict[str, Any]], str]] = [
        (
            "tool_calls_then_usage_only",
            [
                _tool_frame(),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
            ],
            "tool_calls",
        ),
        (
            "tool_calls_upper",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "TOOL_CALLS"}]}],
            "tool_calls",
        ),
        (
            "stop",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}],
            "stop",
        ),
        (
            "end_turn",
            [_tool_frame(), {"choices": [{"index": 0, "delta": {}, "finish_reason": "end_turn"}]}],
            "end_turn",
        ),
    ]
    for label, frames, expected_reason in ok_chat_cases:
        cid = f"synthetic-c-chat-ok-{label}"
        rid, mid = f"run-chat-ok-{label}", f"msg-chat-ok-{label}"
        _seed_conv(backing, uid, cid, encrypted=False)
        _seed_tail_turn(uid, cid, rid, mid, encrypted=False)
        asyncio.run(reply_recommendations._generate(
            _ChatAdapterModel(frames),
            backing, uid, cid, rid, mid, False, None,
            _fake_main_request(), {"role": "assistant", "content": "ok"}, "synthetic-model", 0,
        ))
        live = reply_recommendations.get_result(backing, uid, cid)
        assert live is not None and live["options"] == ["继续方案A", "改为方案B"], label
        hist = reply_recommendations.read_history(backing, uid, cid, rid)
        assert hist["records"][0]["call"]["finish_reason"] == expected_reason, label

    # 3. Real Responses adapter (responses_backend.iter_chat_chunks -> adapt_litellm_stream):
    #    refusal delta / refusal message part must reject even when response.completed follows,
    #    while a clean function_call + response.completed publishes normally.
    resp_cfg = responses_backend.ResponsesBackendConfig(
        name="test-responses",
        base_url="https://responses.test.invalid/v1",
        legacy_stream_errors=False,
    )

    class _ResponsesAdapterModel:
        def __init__(self, events: list[dict[str, Any]]) -> None:
            self.events = events

        async def acompletion(self, **_request: Any) -> Any:
            events = self.events

            async def _fake_iter(_payload: Any, _token: Any, _cfg: Any) -> Any:
                for ev in events:
                    yield ev

            monkeypatch.setattr(responses_backend, "iter_responses_events", _fake_iter)
            chat_chunks = responses_backend.iter_chat_chunks(
                {"model": "synthetic-model", "messages": [{"role": "user", "content": "hi"}]},
                "tok",
                resp_cfg,
            )
            return adapt_litellm_stream(chat_chunks)

    fn_item = {"id": "fc_1", "call_id": "call_1", "type": "function_call", "name": reply_recommendations.TOOL_NAME, "arguments": valid_args}
    fn_added = {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": {"id": "fc_1", "call_id": "call_1", "type": "function_call", "name": reply_recommendations.TOOL_NAME, "arguments": ""},
    }
    fn_args = {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 0, "delta": valid_args}
    completed = {"type": "response.completed", "response": {"status": "completed", "output": [fn_item], "usage": {"input_tokens": 10, "output_tokens": 5}}}

    # 3a. Clean Responses completion publishes.
    cid_ok, rid_ok, mid_ok = "synthetic-c-resp-ok", "run-resp-ok", "msg-resp-ok"
    _seed_conv(backing, uid, cid_ok, encrypted=False)
    _seed_tail_turn(uid, cid_ok, rid_ok, mid_ok, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _ResponsesAdapterModel([fn_added, fn_args, completed]),
        backing, uid, cid_ok, rid_ok, mid_ok, False, None,
        _fake_main_request(), {"role": "assistant", "content": "ok"}, "synthetic-model", 0,
    ))
    live_resp = reply_recommendations.get_result(backing, uid, cid_ok)
    assert live_resp is not None and live_resp["options"] == ["继续方案A", "改为方案B"]

    # 3b. Responses refusal delta + completed rejects with finish_reason="refusal".
    cid_r1, rid_r1, mid_r1 = "synthetic-c-resp-refusal-delta", "run-resp-refusal-delta", "msg-resp-refusal-delta"
    _seed_conv(backing, uid, cid_r1, encrypted=False)
    _seed_tail_turn(uid, cid_r1, rid_r1, mid_r1, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _ResponsesAdapterModel([
            fn_added,
            fn_args,
            {"type": "response.refusal.delta", "output_index": 1, "content_index": 0, "delta": "Cannot help"},
            completed,
        ]),
        backing, uid, cid_r1, rid_r1, mid_r1, False, None,
        _fake_main_request(), {"role": "assistant", "content": "ok"}, "synthetic-model", 0,
    ))
    assert reply_recommendations.get_result(backing, uid, cid_r1) is None
    rec_r1 = reply_recommendations.read_history(backing, uid, cid_r1, rid_r1)["records"][0]
    assert rec_r1["outcome"] == "invalid_output"
    assert rec_r1["call"]["finish_reason"] == "refusal"

    # 3c. Responses completed message refusal part (without prior delta) rejects with finish_reason="refusal".
    cid_r2, rid_r2, mid_r2 = "synthetic-c-resp-refusal-part", "run-resp-refusal-part", "msg-resp-refusal-part"
    _seed_conv(backing, uid, cid_r2, encrypted=False)
    _seed_tail_turn(uid, cid_r2, rid_r2, mid_r2, encrypted=False)
    asyncio.run(reply_recommendations._generate(
        _ResponsesAdapterModel([
            fn_added,
            fn_args,
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        fn_item,
                        {"type": "message", "id": "m_1", "content": [{"type": "refusal", "refusal": "Policy refusal"}]},
                    ],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            },
        ]),
        backing, uid, cid_r2, rid_r2, mid_r2, False, None,
        _fake_main_request(), {"role": "assistant", "content": "ok"}, "synthetic-model", 0,
    ))
    assert reply_recommendations.get_result(backing, uid, cid_r2) is None
    rec_r2 = reply_recommendations.read_history(backing, uid, cid_r2, rid_r2)["records"][0]
    assert rec_r2["outcome"] == "invalid_output"
    assert rec_r2["call"]["finish_reason"] == "refusal"

    # 3d. Responses premature EOF and response.incomplete(max_output_tokens) never publish.
    for label, evs in [
        ("eof", [fn_added, fn_args]),
        ("incomplete_length", [
            fn_added,
            fn_args,
            {"type": "response.incomplete", "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}},
        ]),
    ]:
        cid_e, rid_e, mid_e = f"synthetic-c-resp-{label}", f"run-resp-{label}", f"msg-resp-{label}"
        _seed_conv(backing, uid, cid_e, encrypted=False)
        _seed_tail_turn(uid, cid_e, rid_e, mid_e, encrypted=False)
        asyncio.run(reply_recommendations._generate(
            _ResponsesAdapterModel(evs),
            backing, uid, cid_e, rid_e, mid_e, False, None,
            _fake_main_request(), {"role": "assistant", "content": "ok"}, "synthetic-model", 0,
        ))
        assert reply_recommendations.get_result(backing, uid, cid_e) is None, label
        rec_e = reply_recommendations.read_history(backing, uid, cid_e, rid_e)["records"][0]
        assert rec_e["outcome"] in {"invalid_output", "request_failed"}, label


def test_real_litellm_mock_transport_blocks_synthetic_eof_and_dropped_refusal_on_recommendation_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real httpx.MockTransport -> AsyncOpenAI / AsyncHTTPHandler -> LiteLLM -> _FlopsLLMStreamClient -> _generate."""
    import httpx
    import server

    backing = redis.Redis(db=7)
    uid = "synthetic-u-litellm-e2e"
    valid_args = json.dumps({"common_ids": [], "custom_replies": ["继续方案A", "改为方案B"]}, ensure_ascii=False)
    tool_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{
            "index": 0,
            "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": reply_recommendations.TOOL_NAME, "arguments": valid_args},
                }],
            },
            "finish_reason": None,
        }],
    }, ensure_ascii=False)
    refusal_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {"refusal": "I cannot assist with that."}, "finish_reason": None}],
    })
    stop_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    })
    tc_done_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
    })
    anth_ok = (
        'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","content":[],"model":"claude","stop_reason":null,"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu_1","name":"recommend_replies","input":{}}}\n\n'
        f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": valid_args}}, ensure_ascii=False)}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":5}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    anth_eof = (
        'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","content":[],"model":"claude","stop_reason":null,"usage":{"input_tokens":10,"output_tokens":1}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tu_1","name":"recommend_replies","input":{}}}\n\n'
        f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": valid_args}}, ensure_ascii=False)}\n\n'
    )

    class _ChunkedSseStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes, step: int = 19) -> None:
            self._data = data
            self._step = step

        async def __aiter__(self) -> Any:
            for i in range(0, len(self._data), self._step):
                yield self._data[i:i + self._step]

        async def aclose(self) -> None:
            return None

    real_async_client = httpx.AsyncClient
    client_seam = server._FlopsLLMStreamClient()

    def _run_scenario(
        label: str,
        model: str,
        sse_body: str,
        *,
        streaming_body: bool = True,
        encoding: str | None = None,
        chunk_step: int = 19,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        import gzip
        import zlib

        raw_bytes = sse_body.encode("utf-8")
        headers: dict[str, str] = {"content-type": "text/event-stream"}
        if encoding == "gzip":
            payload = gzip.compress(raw_bytes)
            headers["content-encoding"] = "gzip"
        elif encoding == "deflate":
            payload = zlib.compress(raw_bytes)
            headers["content-encoding"] = "deflate"
        else:
            payload = raw_bytes

        def _transport_handler(_request: httpx.Request) -> httpx.Response:
            if streaming_body:
                return httpx.Response(
                    200,
                    headers=headers,
                    stream=_ChunkedSseStream(payload, step=chunk_step),
                )
            return httpx.Response(
                200,
                headers=headers,
                content=payload,
            )

        mock_transport = httpx.MockTransport(_transport_handler)

        class _MockAsyncClient(real_async_client):  # type: ignore[misc]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                kwargs.pop("proxy", None)
                kwargs["transport"] = mock_transport
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _MockAsyncClient)
        cid = f"synthetic-c-litellm-{label}"
        rid, mid = f"run-litellm-{label}", f"msg-litellm-{label}"
        _seed_conv(backing, uid, cid, encrypted=False)
        _seed_tail_turn(uid, cid, rid, mid, encrypted=False)
        main_req = {
            "model": model,
            "api_key": "sk-synthetic-mock",
            "api_base": "https://mock.test.invalid/v1",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [reply_recommendations.TOOL_SCHEMA],
            "stream": True,
        }
        asyncio.run(reply_recommendations._generate(
            client_seam,
            backing, uid, cid, rid, mid, False, None,
            main_req, {"role": "assistant", "content": "ok"}, model, 0,
        ))
        live = reply_recommendations.get_result(backing, uid, cid)
        hist = reply_recommendations.read_history(backing, uid, cid, rid)["records"][0]
        return live, hist

    # OpenAI (AsyncOpenAI path): synthetic EOF (no finish_reason / [DONE]) & dropped delta.refusal rejected.
    for label, body, streaming_body, expected_reason in [
        ("openai_eof_no_done", f"data: {tool_chunk}\n\n", True, None),
        ("openai_eof_done_only", f"data: {tool_chunk}\n\ndata: [DONE]\n\n", True, None),
        ("openai_refusal_stream", f"data: {tool_chunk}\n\ndata: {refusal_chunk}\n\ndata: {stop_chunk}\n\ndata: [DONE]\n\n", True, "refusal"),
        ("openai_refusal_materialized", f"data: {tool_chunk}\n\ndata: {refusal_chunk}\n\ndata: {stop_chunk}\n\ndata: [DONE]\n\n", False, "refusal"),
    ]:
        live, hist = _run_scenario(label, "openai/gpt-4o-mini", body, streaming_body=streaming_body)
        assert live is None, label
        assert hist["outcome"] == "invalid_output", label
        assert hist["call"].get("finish_reason") == expected_reason, label

    live_oa_ok, hist_oa_ok = _run_scenario(
        "openai_valid_tc", "openai/gpt-4o-mini", f"data: {tool_chunk}\n\ndata: {tc_done_chunk}\n\ndata: [DONE]\n\n",
    )
    assert live_oa_ok is not None and live_oa_ok["options"] == ["继续方案A", "改为方案B"]
    assert hist_oa_ok["call"]["finish_reason"] == "tool_calls"

    # Compressed HTTP responses (stdlib gzip, deflate — always tested in CI):
    # refusal rejected & valid tool_calls published on both AsyncOpenAI and AsyncHTTPHandler paths.
    sse_refusal = f"data: {tool_chunk}\n\ndata: {refusal_chunk}\n\ndata: {stop_chunk}\n\ndata: [DONE]\n\n"
    sse_valid = f"data: {tool_chunk}\n\ndata: {tc_done_chunk}\n\ndata: [DONE]\n\n"
    for enc in ("gzip", "deflate"):
        for prefix, model in (("oa", "openai/gpt-4o-mini"), ("ds", "deepseek/deepseek-chat")):
            live_bad, hist_bad = _run_scenario(f"{prefix}_{enc}_refusal", model, sse_refusal, encoding=enc, chunk_step=13)
            assert live_bad is None, (prefix, enc)
            assert hist_bad["outcome"] == "invalid_output", (prefix, enc)
            assert hist_bad["call"].get("finish_reason") == "refusal", (prefix, enc)

            live_ok, hist_ok = _run_scenario(f"{prefix}_{enc}_ok", model, sse_valid, encoding=enc, chunk_step=13)
            assert live_ok is not None and live_ok["options"] == ["继续方案A", "改为方案B"], (prefix, enc)
            assert hist_ok["call"]["finish_reason"] == "tool_calls", (prefix, enc)

    # Oversized SSE line (>64 KiB) or oversized multi-line event (>256 KiB) must fail closed,
    # never skipping inspection and publishing as valid.
    padded_refusal = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {"refusal": "x" * 70000}, "finish_reason": None}],
    })
    oversized_line_sse = f"data: {tool_chunk}\n\ndata: {padded_refusal}\n\ndata: {tc_done_chunk}\n\ndata: [DONE]\n\n"
    live_ov_line, hist_ov_line = _run_scenario(
        "oversized_line_fail_closed", "openai/gpt-4o-mini", oversized_line_sse, chunk_step=4096,
    )
    assert live_ov_line is None
    assert hist_ov_line["outcome"] == "invalid_output"
    assert hist_ov_line["call"].get("finish_reason") is None

    big_multiline_event = (
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o-mini",\n'
        + "".join(f'data: {" " * 40000}\n' for _ in range(7))
        + 'data: "choices":[{"index":0,"delta":{"refusal":"hidden"},"finish_reason":null}]}\n\n'
    )
    oversized_event_sse = f"data: {tool_chunk}\n\n{big_multiline_event}data: {tc_done_chunk}\n\ndata: [DONE]\n\n"
    live_ov_ev, hist_ov_ev = _run_scenario(
        "oversized_event_fail_closed", "openai/gpt-4o-mini", oversized_event_sse, chunk_step=4096,
    )
    assert live_ov_ev is None
    assert hist_ov_ev["outcome"] == "invalid_output"
    assert hist_ov_ev["call"].get("finish_reason") is None

    # SSE line endings (pure CR, CRLF split byte-by-byte across \r|\n & UTF-8) and multi-line data: events.
    multiline_refusal = (
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o-mini",\n'
        'data: "choices":[{"index":0,"delta":{"refusal":"Cannot comply."},\n'
        'data: "finish_reason":null}]}\n\n'
    )
    multiline_tool = (
        'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o-mini",\n'
        f'data: "choices":[{{"index":0,"delta":{{"role":"assistant","tool_calls":[{{"index":0,"id":"call_1","type":"function","function":{{"name":"{reply_recommendations.TOOL_NAME}","arguments":{json.dumps(valid_args, ensure_ascii=False)}}}}}]}},\n'
        'data: "finish_reason":null}]}\n\n'
    )
    cr_refusal = f"data: {tool_chunk}\r\rdata: {refusal_chunk}\r\rdata: {stop_chunk}\r\rdata: [DONE]\r\r"
    cr_valid = f"data: {tool_chunk}\r\rdata: {tc_done_chunk}\r\rdata: [DONE]\r\r"
    crlf_refusal = f"data: {tool_chunk}\r\n\r\ndata: {refusal_chunk}\r\n\r\ndata: {stop_chunk}\r\n\r\ndata: [DONE]\r\n\r\n"
    crlf_valid = f"data: {tool_chunk}\r\n\r\ndata: {tc_done_chunk}\r\n\r\ndata: [DONE]\r\n\r\n"
    multiline_cr_gz_refusal = (
        f"data: {tool_chunk}\r\r"
        + multiline_refusal.replace("\n", "\r")
        + f"data: {stop_chunk}\r\rdata: [DONE]\r\r"
    )

    for label, body, enc, step in [
        ("cr_refusal", cr_refusal, None, 7),
        ("crlf_refusal_1b", crlf_refusal, None, 1),
        ("multiline_lf_refusal", f"data: {tool_chunk}\n\n{multiline_refusal}data: {stop_chunk}\n\ndata: [DONE]\n\n", None, 11),
        ("multiline_cr_gz_refusal", multiline_cr_gz_refusal, "gzip", 9),
    ]:
        live_b, hist_b = _run_scenario(label, "openai/gpt-4o-mini", body, encoding=enc, chunk_step=step)
        assert live_b is None, label
        assert hist_b["outcome"] == "invalid_output", label
        assert hist_b["call"].get("finish_reason") == "refusal", label

    for label, body, step in [
        ("cr_valid", cr_valid, 7),
        ("crlf_valid_1b", crlf_valid, 1),
        ("multiline_valid", f"{multiline_tool}data: {tc_done_chunk}\n\ndata: [DONE]\n\n", 11),
    ]:
        live_g, hist_g = _run_scenario(label, "openai/gpt-4o-mini", body, chunk_step=step)
        assert live_g is not None and live_g["options"] == ["继续方案A", "改为方案B"], label
        assert hist_g["call"]["finish_reason"] == "tool_calls", label

    # DeepSeek (AsyncHTTPHandler path): synthetic EOF & dropped delta.refusal rejected; valid tool_calls passes.
    for label, body, expected_reason in [
        ("deepseek_eof", f"data: {tool_chunk}\n\n", None),
        ("deepseek_refusal", sse_refusal, "refusal"),
    ]:
        live, hist = _run_scenario(label, "deepseek/deepseek-chat", body)
        assert live is None, label
        assert hist["outcome"] == "invalid_output", label
        assert hist["call"].get("finish_reason") == expected_reason, label

    live_ds_ok, hist_ds_ok = _run_scenario(
        "deepseek_valid_tc", "deepseek/deepseek-chat", sse_valid,
    )
    assert live_ds_ok is not None and live_ds_ok["options"] == ["继续方案A", "改为方案B"]
    assert hist_ds_ok["call"]["finish_reason"] == "tool_calls"

    # Anthropic (AsyncHTTPHandler path): EOF without message_delta.stop_reason rejected; valid tool_use passes.
    live_anth_eof, hist_anth_eof = _run_scenario("anthropic_eof", "anthropic/claude-3-5-sonnet-20241022", anth_eof)
    assert live_anth_eof is None
    assert hist_anth_eof["outcome"] == "invalid_output"
    assert hist_anth_eof["call"].get("finish_reason") is None

    live_anth_ok, hist_anth_ok = _run_scenario("anthropic_ok", "anthropic/claude-3-5-sonnet-20241022", anth_ok)
    assert live_anth_ok is not None and live_anth_ok["options"] == ["继续方案A", "改为方案B"]
    assert hist_anth_ok["call"]["finish_reason"] == "tool_calls"

    # Real local HTTP proxy end-to-end (gzip refusal & gzip valid) + shared timeout preserved +
    # general chat path never attaches RecommendationSseObserver or recommendation wrapper.
    monkeypatch.setattr(httpx, "AsyncClient", real_async_client)
    import gzip as _gzip
    from agent.llm_system import proxy_config

    proxy_hits: list[str] = []
    oversized_prefix = f"data: {tool_chunk}\n\ndata: {'x' * 70000}".encode()
    proxy_responses = [
        (_gzip.compress(sse_refusal.encode()), False),
        (_gzip.compress(sse_valid.encode()), False),
        (_gzip.compress(oversized_prefix), True),
        (_gzip.compress(oversized_prefix), True),
    ]

    async def _run_proxy_and_isolation() -> None:
        overflow_disconnects: asyncio.Queue[bytes] = asyncio.Queue()
        async def _handle_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                first_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
                proxy_hits.append(first_line)
                content_len = 0
                for hdr in head.split(b"\r\n")[1:]:
                    if hdr.lower().startswith(b"content-length:"):
                        content_len = int(hdr.split(b":", 1)[1].strip())
                if content_len:
                    await reader.readexactly(content_len)
                body, hold_open = proxy_responses.pop(0)
                framing = b"Transfer-Encoding: chunked\r\n" if hold_open else (
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n".encode("ascii")
                )
                wire_body = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n" if hold_open else body
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Content-Encoding: gzip\r\n"
                    + framing + b"\r\n" + wire_body
                )
                writer.write(resp)
                await writer.drain()
                if hold_open:
                    # An incomplete SSE event and HTTP response force the client to close first.
                    overflow_disconnects.put_nowait(await reader.read())
            finally:
                writer.close()
                await writer.wait_closed()

        srv = await asyncio.start_server(_handle_proxy, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        monkeypatch.setattr(proxy_config, "llm_model_needs_proxy", lambda _m: True)
        monkeypatch.setattr(server, "get_llm_proxy_url", lambda: f"http://127.0.0.1:{port}")
        try:
            for label, model, expected_reason in (
                ("proxy_gz_refusal", "openai/gpt-4o-mini", "refusal"),
                ("proxy_gz_valid", "openai/gpt-4o-mini", "tool_calls"),
                ("proxy_gz_overflow_openai", "openai/gpt-4o-mini", None),
                ("proxy_gz_overflow_deepseek", "deepseek/deepseek-chat", None),
            ):
                cid = f"synthetic-c-litellm-{label}"
                rid, mid = f"run-litellm-{label}", f"msg-litellm-{label}"
                _seed_conv(backing, uid, cid, encrypted=False)
                _seed_tail_turn(uid, cid, rid, mid, encrypted=False)
                main_req = {
                    "model": model,
                    "api_key": "sk-synthetic-mock",
                    "api_base": "http://upstream.test.invalid/v1",
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [reply_recommendations.TOOL_SCHEMA],
                    "stream": True,
                    "timeout": 90,
                }
                built = reply_recommendations.build_request(
                    main_req, {"role": "assistant", "content": "ok"}, model, 0,
                )
                assert built["timeout"] == 90  # shared timeout preserved, no recommendation-specific timeout
                await asyncio.wait_for(
                    reply_recommendations._generate(
                        client_seam,
                        backing, uid, cid, rid, mid, False, None,
                        main_req, {"role": "assistant", "content": "ok"}, model, 0,
                    ),
                    timeout=5,
                )
                if expected_reason is None:
                    assert await asyncio.wait_for(overflow_disconnects.get(), timeout=2) == b""
                live = reply_recommendations.get_result(backing, uid, cid)
                hist = reply_recommendations.read_history(backing, uid, cid, rid)["records"][0]
                if expected_reason == "tool_calls":
                    assert live is not None and live["options"] == ["继续方案A", "改为方案B"]
                    assert hist["call"]["finish_reason"] == "tool_calls"
                else:
                    assert live is None
                    assert hist["outcome"] == "invalid_output"
                    assert hist["call"].get("finish_reason") == expected_reason
        finally:
            srv.close()
            await srv.wait_closed()

        # General chat path (without RECOMMENDATION_MODEL_KWARG) must NOT invoke _recommendation_chat_stream.
        rec_called = False

        async def _forbid_rec(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal rec_called
            rec_called = True
            yield  # pragma: no cover

        async def _fake_general_litellm(**_kwargs: Any) -> Any:
            async def _gen() -> Any:
                yield {"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}]}
                yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}

            return _gen()

        monkeypatch.setattr(server._FlopsLLMStreamClient, "_recommendation_chat_stream", staticmethod(_forbid_rec))
        monkeypatch.setattr(server._FlopsLLMStreamClient, "_litellm_stream", staticmethod(_fake_general_litellm))
        gen_stream = await client_seam.acompletion(
            model="openai/gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            _flops_retry_managed=True,
        )
        gen_chunks = [c async for c in gen_stream]
        assert not rec_called
        assert any(isinstance(c, TextStreamChunk) and c.text == "hello" for c in gen_chunks)

    asyncio.run(_run_proxy_and_isolation())
    assert len(proxy_hits) == 4 and all("http://upstream.test.invalid/v1/chat/completions" in h for h in proxy_hits)


def test_real_litellm_brotli_compressed_recommendation_stream_when_brotli_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Brotli-specific test: skipped cleanly in CI environments without optional brotli installed."""
    brotli = pytest.importorskip("brotli")
    import httpx
    import server

    backing = redis.Redis(db=7)
    uid = "synthetic-u-litellm-br"
    valid_args = json.dumps({"common_ids": [], "custom_replies": ["继续方案A", "改为方案B"]}, ensure_ascii=False)
    tool_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{
            "index": 0,
            "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": reply_recommendations.TOOL_NAME, "arguments": valid_args},
                }],
            },
            "finish_reason": None,
        }],
    }, ensure_ascii=False)
    refusal_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {"refusal": "Blocked."}, "finish_reason": None}],
    })
    stop_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    })
    tc_done_chunk = json.dumps({
        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
    })
    sse_refusal = f"data: {tool_chunk}\n\ndata: {refusal_chunk}\n\ndata: {stop_chunk}\n\ndata: [DONE]\n\n"
    sse_valid = f"data: {tool_chunk}\n\ndata: {tc_done_chunk}\n\ndata: [DONE]\n\n"

    class _ChunkedBrStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes, step: int = 13) -> None:
            self._data = data
            self._step = step

        async def __aiter__(self) -> Any:
            for i in range(0, len(self._data), self._step):
                yield self._data[i:i + self._step]

        async def aclose(self) -> None:
            return None

    real_async_client = httpx.AsyncClient
    client_seam = server._FlopsLLMStreamClient()

    for prefix, model in (("oa", "openai/gpt-4o-mini"), ("ds", "deepseek/deepseek-chat")):
        for label, sse_body, expect_ok in ((f"{prefix}_br_refusal", sse_refusal, False), (f"{prefix}_br_ok", sse_valid, True)):
            payload = brotli.compress(sse_body.encode("utf-8"))

            def _handler(_request: httpx.Request, body: bytes = payload) -> httpx.Response:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream", "content-encoding": "br"},
                    stream=_ChunkedBrStream(body),
                )

            transport = httpx.MockTransport(_handler)

            class _MockClient(real_async_client):  # type: ignore[misc]
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    kwargs.pop("proxy", None)
                    kwargs["transport"] = transport
                    super().__init__(*args, **kwargs)

            monkeypatch.setattr(httpx, "AsyncClient", _MockClient)
            cid = f"synthetic-c-litellm-{label}"
            rid, mid = f"run-litellm-{label}", f"msg-litellm-{label}"
            _seed_conv(backing, uid, cid, encrypted=False)
            _seed_tail_turn(uid, cid, rid, mid, encrypted=False)
            main_req = {
                "model": model,
                "api_key": "sk-synthetic-mock",
                "api_base": "https://mock.test.invalid/v1",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [reply_recommendations.TOOL_SCHEMA],
                "stream": True,
            }
            asyncio.run(reply_recommendations._generate(
                client_seam,
                backing, uid, cid, rid, mid, False, None,
                main_req, {"role": "assistant", "content": "ok"}, model, 0,
            ))
            live = reply_recommendations.get_result(backing, uid, cid)
            hist = reply_recommendations.read_history(backing, uid, cid, rid)["records"][0]
            if expect_ok:
                assert live is not None and live["options"] == ["继续方案A", "改为方案B"], label
                assert hist["call"]["finish_reason"] == "tool_calls", label
            else:
                assert live is None, label
                assert hist["outcome"] == "invalid_output", label
                assert hist["call"].get("finish_reason") == "refusal", label
