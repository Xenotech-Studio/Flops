"""Integration tests for manual conversation unread, snapshot reconnect, cold recovery, and CAS concurrency."""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, Dict, List
from uuid import uuid4

import pytest
import redis
from fastapi.testclient import TestClient


@pytest.fixture
def unread_api(monkeypatch, pytestconfig):
    import server
    from agent.conversation_system.flops_database import FlopsDatabase
    from infra import redis_clients

    with redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=1) as backing:
        assert backing.ping()
        monkeypatch.setattr(server, "redis_client_user", backing)
        monkeypatch.setattr(redis_clients, "redis_client_user", backing)
        monkeypatch.setattr(server, "_kernel_database", FlopsDatabase(backing))
        monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
        yield server, backing


def _login_user(backing: redis.Redis) -> tuple[str, dict[str, str]]:
    user_id, token = str(uuid4()), uuid4().hex
    backing.setex(f"access_token_lookup:{token}", 120, user_id)
    backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
    return user_id, {"Authorization": f"Bearer {token}"}


def _read_inbox_snapshot(server: Any, user_id: str) -> Dict[str, Any]:
    """Open the real /api/conversations/inbox/stream async generator and parse its first inbox_snapshot frame."""
    async def _once() -> Dict[str, Any]:
        resp = await server.conversations_inbox_stream(user_id=user_id)
        aiter = resp.body_iterator
        try:
            async for chunk in aiter:
                text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                for line in text.splitlines():
                    if line.startswith("data:"):
                        payload = json.loads(line[5:].strip())
                        if payload.get("type") == "inbox_snapshot":
                            return payload
        finally:
            aclose = getattr(aiter, "aclose", None)
            if callable(aclose):
                await aclose()
        raise AssertionError("inbox_snapshot frame not emitted")

    return asyncio.run(_once())


def test_manual_unread_roundtrip_sse_snapshot_and_reenter_clear(unread_api, monkeypatch):
    server, backing = unread_api
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.store import save_merged_conversation

    user_a, auth_a = _login_user(backing)
    user_b, auth_b = _login_user(backing)
    cid = f"conv_manual_unread_{uuid4().hex[:8]}"
    orig_updated_at = "2026-12-01T10:00:00Z"
    save_merged_conversation(
        backing,
        f"conversation:{user_a}:{cid}",
        {
            "id": cid,
            "user_id": user_a,
            "title": "Manual Unread Fixture",
            "created_at": orig_updated_at,
            "updated_at": orig_updated_at,
            "messages": [{"role": "user", "content": "hello", "timestamp": orig_updated_at}],
        },
    )
    backing.sadd(f"conversations:{user_a}", cid)

    emitted: List[Dict[str, Any]] = []
    orig_broadcast = server._inbox_sse_broadcast_line

    async def _capture_broadcast(uid: str, line: str) -> None:
        if line.startswith("data:"):
            emitted.append({"uid": uid, "payload": json.loads(line[5:].strip())})
        await orig_broadcast(uid, line)

    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", _capture_broadcast)

    client = TestClient(server.app)

    # 1. Invalid payload -> 422; Cross-user -> 404
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": "true"}).status_code == 422
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_b, json={"unread": True}).status_code == 404

    # 2. Mark unread -> persists chat_v2_unread + chat_v2_unread_manual to Redis + SQLite, keeps updated_at
    emitted.clear()
    r_mark = client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True})
    assert r_mark.status_code == 200
    assert r_mark.json() == {"ok": True, "conversation_id": cid, "unread": True}

    raw_redis = backing.get(f"conversation:{user_a}:{cid}")
    assert raw_redis is not None
    redis_obj = json.loads(raw_redis.decode("utf-8") if isinstance(raw_redis, bytes) else raw_redis)
    assert redis_obj.get("chat_v2_unread") is True
    assert redis_obj.get("chat_v2_unread_manual") is True
    assert redis_obj.get("updated_at") == orig_updated_at

    sql_row = conv_dao.get_conversation(cid)
    assert sql_row is not None
    assert (sql_row.get("meta") or {}).get("chat_v2_unread") is True
    assert (sql_row.get("meta") or {}).get("chat_v2_unread_manual") is True

    assert any(
        e["uid"] == user_a
        and e["payload"] == {
            "type": "conversation_unread",
            "conversation_id": cid,
            "unread": True,
            "reason": "manual",
        }
        for e in emitted
    )
    assert not any(e["uid"] == user_b for e in emitted)

    # 3. Real inbox_snapshot (used on SSE reconnect) carries BOTH unread and manual_unread
    snap = _read_inbox_snapshot(server, user_a)
    assert snap["unread"].get(cid) is True
    assert snap["manual_unread"].get(cid) is True

    # 4. List API reflects chat_v2_unread=True AND chat_v2_unread_manual=True
    row_a = {c["id"]: c for c in client.get("/api/conversations", headers=auth_a).json()}[cid]
    assert row_a["chat_v2_unread"] is True
    assert row_a["chat_v2_unread_manual"] is True

    # 5. GET with mark_read=false preserves BOTH flags without broadcasting
    emitted.clear()
    assert client.get(f"/api/conversations/{cid}?messages_limit=1&mark_read=false", headers=auth_a).status_code == 200
    assert not any(e["payload"].get("type") == "conversation_unread" for e in emitted)
    snap_after_keep = _read_inbox_snapshot(server, user_a)
    assert snap_after_keep["unread"].get(cid) is True
    assert snap_after_keep["manual_unread"].get(cid) is True

    # 6. Re-entering conversation via default GET (mark_read=true) clears BOTH Redis and SQLite
    emitted.clear()
    assert client.get(f"/api/conversations/{cid}?messages_limit=1", headers=auth_a).status_code == 200
    assert any(
        e["uid"] == user_a
        and e["payload"] == {"type": "conversation_unread", "conversation_id": cid, "unread": False}
        for e in emitted
    )
    sql_after_read = conv_dao.get_conversation(cid)
    assert sql_after_read is not None
    assert not (sql_after_read.get("meta") or {}).get("chat_v2_unread")
    assert not (sql_after_read.get("meta") or {}).get("chat_v2_unread_manual")
    snap_after_read = _read_inbox_snapshot(server, user_a)
    assert cid not in snap_after_read["unread"]
    assert cid not in snap_after_read["manual_unread"]

    # 7. Evicting Redis after read must NOT resurrect unread from SQLite
    backing.delete(f"conversation:{user_a}:{cid}")
    backing.delete(f"conversations:{user_a}")
    row_after_evict = {c["id"]: c for c in client.get("/api/conversations", headers=auth_a).json()}[cid]
    assert row_after_evict["chat_v2_unread"] is False
    assert row_after_evict["chat_v2_unread_manual"] is False
    snap_after_evict = _read_inbox_snapshot(server, user_a)
    assert cid not in snap_after_evict["unread"]
    assert cid not in snap_after_evict["manual_unread"]

    # 8. Mark unread again, then automatic run start clears BOTH flags, and run finish sets auto-unread only (not manual)
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True}).status_code == 200

    class _FakeSession:
        owner_id = user_a
        session_id = cid

    async def _trigger_run_cycle() -> None:
        server._on_session_run_marked(_FakeSession(), "run_concurrent_1")
        await asyncio.sleep(0.05)

    emitted.clear()
    asyncio.run(_trigger_run_cycle())
    assert any(
        e["uid"] == user_a
        and e["payload"] == {"type": "conversation_unread", "conversation_id": cid, "unread": False}
        for e in emitted
    )
    snap_mid = _read_inbox_snapshot(server, user_a)
    assert cid not in snap_mid["unread"]
    assert cid not in snap_mid["manual_unread"]

    async def _trigger_run_cleared() -> None:
        server._on_session_run_cleared(_FakeSession(), "run_concurrent_1", "done")
        await asyncio.sleep(0.05)

    asyncio.run(_trigger_run_cleared())
    snap_done = _read_inbox_snapshot(server, user_a)
    assert snap_done["unread"].get(cid) is True
    assert cid not in snap_done["manual_unread"]


def test_cold_redis_recovery_preserves_manual_unread_and_messages(unread_api):
    server, backing = unread_api
    from agent.conversation_system.data import message as msg_dao
    from agent.conversation_system.store import save_merged_conversation

    user_a, auth_a = _login_user(backing)
    cid = f"conv_cold_{uuid4().hex[:8]}"
    orig_ts = "2026-12-01T11:30:00Z"
    save_merged_conversation(
        backing,
        f"conversation:{user_a}:{cid}",
        {
            "id": cid,
            "user_id": user_a,
            "title": "Cold Recovery Conv",
            "created_at": orig_ts,
            "updated_at": orig_ts,
            "messages": [
                {"role": "user", "content": "m1", "timestamp": orig_ts},
                {"role": "assistant", "content": "m2", "timestamp": orig_ts},
                {"role": "user", "content": "m3", "timestamp": orig_ts},
            ],
        },
    )
    backing.sadd(f"conversations:{user_a}", cid)
    client = TestClient(server.app)

    # Mark manually unread, then simulate full Redis eviction (root key + user set gone)
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True}).status_code == 200
    backing.delete(f"conversation:{user_a}:{cid}")
    backing.delete(f"conversations:{user_a}")

    # Both list API and real inbox_snapshot must recover unread + manual_unread from SQLite
    row_cold = {c["id"]: c for c in client.get("/api/conversations", headers=auth_a).json()}[cid]
    assert row_cold["chat_v2_unread"] is True
    assert row_cold["chat_v2_unread_manual"] is True

    snap_cold = _read_inbox_snapshot(server, user_a)
    assert snap_cold["unread"].get(cid) is True
    assert snap_cold["manual_unread"].get(cid) is True

    # Opening with messages_limit=1 while Redis is still cold must clear unread in SQLite
    # WITHOUT truncating the 3 persisted messages
    r_open = client.get(f"/api/conversations/{cid}?messages_limit=1", headers=auth_a)
    assert r_open.status_code == 200
    r_full = client.get(f"/api/conversations/{cid}?mark_read=false", headers=auth_a)
    assert r_full.status_code == 200
    assert len(r_full.json()["messages"]) == 3
    snap_after_open = _read_inbox_snapshot(server, user_a)
    assert cid not in snap_after_open["unread"]
    assert cid not in snap_after_open["manual_unread"]

    # Cold POST /unread when Redis root key and conversations:{uid} set are missing:
    # restores ISO timestamp, adds cid to conversations:{uid}, and inbox_snapshot sees it immediately
    backing.delete(f"conversation:{user_a}:{cid}")
    backing.delete(f"conversations:{user_a}")
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True}).status_code == 200
    assert backing.sismember(f"conversations:{user_a}", cid)
    raw_restored = backing.get(f"conversation:{user_a}:{cid}")
    assert raw_restored is not None
    restored_obj = json.loads(raw_restored.decode("utf-8") if isinstance(raw_restored, bytes) else raw_restored)
    assert isinstance(restored_obj.get("updated_at"), str)
    assert restored_obj["updated_at"].endswith("Z")
    snap_restored = _read_inbox_snapshot(server, user_a)
    assert snap_restored["unread"].get(cid) is True
    assert snap_restored["manual_unread"].get(cid) is True


def test_concurrent_root_meta_patches_do_not_clobber_fields(unread_api):
    _, backing = unread_api
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.store import patch_conversation_root_meta, save_merged_conversation

    user_a, _ = _login_user(backing)
    cid = f"conv_cas_{uuid4().hex[:8]}"
    conv_key = f"conversation:{user_a}:{cid}"
    orig_ts = "2026-12-01T12:00:00Z"
    save_merged_conversation(
        backing,
        conv_key,
        {
            "id": cid,
            "user_id": user_a,
            "title": "CAS Race Test",
            "created_at": orig_ts,
            "updated_at": orig_ts,
            "messages": [{"role": "user", "content": "hi", "timestamp": orig_ts}],
        },
    )

    barrier = threading.Barrier(4)
    errors: List[BaseException] = []

    def _worker(patch_dict: Dict[str, Any]) -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(5):
                patch_conversation_root_meta(backing, conv_key, patch=patch_dict)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=({"chat_v2_unread": True, "chat_v2_unread_manual": True},)),
        threading.Thread(target=_worker, args=({"cowriter_layout": {"mode": "split"}, "cowriter_layout_seq": 3},)),
        threading.Thread(target=_worker, args=({"opened_tool_packages": ["pkg_a", "pkg_b"]},)),
        threading.Thread(target=_worker, args=({"skill_catalog": ["sk_1"]},)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"Concurrent patch errors: {errors}"

    raw_redis = backing.get(conv_key)
    assert raw_redis is not None
    r_meta = json.loads(raw_redis.decode("utf-8") if isinstance(raw_redis, bytes) else raw_redis)
    assert r_meta.get("chat_v2_unread") is True
    assert r_meta.get("chat_v2_unread_manual") is True
    assert r_meta.get("cowriter_layout") == {"mode": "split"}
    assert r_meta.get("opened_tool_packages") == ["pkg_a", "pkg_b"]
    assert r_meta.get("skill_catalog") == ["sk_1"]
    assert r_meta.get("updated_at") == orig_ts

    s_row = conv_dao.get_conversation(cid)
    assert s_row is not None
    s_meta = s_row.get("meta") or {}
    assert s_meta.get("chat_v2_unread") is True
    assert s_meta.get("chat_v2_unread_manual") is True
    assert s_meta.get("cowriter_layout") == {"mode": "split"}
    assert s_meta.get("opened_tool_packages") == ["pkg_a", "pkg_b"]
    assert s_meta.get("skill_catalog") == ["sk_1"]


def test_encrypted_conversation_patch_meta_never_degrades_to_full_upsert(unread_api, monkeypatch):
    """Encrypted conversation unread patches must stay surgical (never trigger full-row UPSERT or clobber title)."""
    server, backing = unread_api
    from agent.conversation_system import store as conv_store
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.flops_database import FlopsDatabase
    from agent.conversation_system.store import save_merged_conversation
    from infra.sqlite import get_conn

    user_a, auth_a = _login_user(backing)
    cid = f"conv_enc_{uuid4().hex[:8]}"
    conv_key = f"conversation:{user_a}:{cid}"
    orig_ts = "2026-12-01T13:00:00Z"
    orig_kconv = "enc_v1_kconv_blob"
    import os
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv

    kconv_token = set_active_kconv(os.urandom(32))
    try:
        save_merged_conversation(
            backing,
            conv_key,
            {
                "id": cid,
                "user_id": user_a,
                "encrypted": True,
                "title": "Secret Encrypted Title",
                "k_conv_blob": orig_kconv,
                "created_at": orig_ts,
                "updated_at": orig_ts,
                "messages": [{"role": "user", "content": "secret message body", "timestamp": orig_ts}],
            },
        )
    finally:
        clear_active_kconv(kconv_token)
    backing.sadd(f"conversations:{user_a}", cid)
    raw_seeded = backing.get(conv_key)
    assert raw_seeded is not None
    orig_ct = json.loads(raw_seeded.decode("utf-8") if isinstance(raw_seeded, bytes) else raw_seeded)["title_ciphertext"]
    assert isinstance(orig_ct, str) and len(orig_ct) > 0

    def _read_title_rev() -> int:
        row = get_conn().execute("SELECT title_rev FROM conversations WHERE id = ?", (cid,)).fetchone()
        assert row is not None
        return int(row["title_rev"])

    rev_before = _read_title_rev()
    full_upsert_calls: List[str] = []
    orig_double_write = conv_store._hs_double_write_conv

    def _spy_double_write(uid: str, conv_id: str, meta_flat: Dict[str, Any]) -> None:
        full_upsert_calls.append(conv_id)
        orig_double_write(uid, conv_id, meta_flat)

    monkeypatch.setattr(conv_store, "_hs_double_write_conv", _spy_double_write)

    # 1. FlopsDatabase.patch_meta (which passes encrypt_fields=_META_ENCRYPT_FIELDS)
    db = FlopsDatabase(backing)
    db.patch_meta(cid, {"chat_v2_unread": True, "chat_v2_unread_manual": True}, owner_id=user_a)
    assert full_upsert_calls == [], f"Encrypted unread patch_meta degraded to full UPSERT: {full_upsert_calls}"
    assert _read_title_rev() == rev_before

    # 2. HTTP POST /unread and GET mark_read=true on the encrypted conversation
    client = TestClient(server.app)
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True}).status_code == 200
    assert full_upsert_calls == []
    assert _read_title_rev() == rev_before

    # Simulate another writer updating title_ciphertext directly in SQLite concurrently;
    # subsequent unread clear via GET must NOT overwrite SQLite's newer title_ciphertext!
    new_ct = "enc_v1_newer_concurrent_title_ciphertext"
    get_conn().execute("UPDATE conversations SET title_ciphertext = ? WHERE id = ?", (new_ct, cid))
    get_conn().commit()

    assert client.get(f"/api/conversations/{cid}?messages_limit=1", headers=auth_a).status_code == 200
    assert full_upsert_calls == []
    sql_row = conv_dao.get_conversation(cid)
    assert sql_row is not None
    assert sql_row["title_ciphertext"] == new_ct
    assert sql_row["k_conv_blob"] == orig_kconv
    assert not (sql_row.get("meta") or {}).get("chat_v2_unread")
    assert not (sql_row.get("meta") or {}).get("chat_v2_unread_manual")

    raw_redis = backing.get(conv_key)
    assert raw_redis is not None
    r_obj = json.loads(raw_redis.decode("utf-8") if isinstance(raw_redis, bytes) else raw_redis)
    assert r_obj.get("title_ciphertext") == orig_ct
    assert r_obj.get("k_conv_blob") == orig_kconv
    assert "chat_v2_unread" not in r_obj
    assert "chat_v2_unread_manual" not in r_obj


def test_get_mark_read_persists_before_broadcast_and_skips_broadcast_on_failure(unread_api, monkeypatch):
    """GET mark_read must commit SQLite + Redis strictly BEFORE emitting unread=False SSE, and skip SSE on failure."""
    server, backing = unread_api
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.store import save_merged_conversation

    user_a, auth_a = _login_user(backing)
    cid = f"conv_order_{uuid4().hex[:8]}"
    conv_key = f"conversation:{user_a}:{cid}"
    orig_ts = "2026-12-01T14:00:00Z"
    save_merged_conversation(
        backing,
        conv_key,
        {
            "id": cid,
            "user_id": user_a,
            "title": "Order Test",
            "created_at": orig_ts,
            "updated_at": orig_ts,
            "messages": [{"role": "user", "content": "hi", "timestamp": orig_ts}],
        },
    )
    backing.sadd(f"conversations:{user_a}", cid)
    client = TestClient(server.app)

    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True}).status_code == 200

    observed_at_broadcast: List[Dict[str, Any]] = []
    orig_broadcast = server._inbox_sse_broadcast_line

    async def _inspect_on_broadcast(uid: str, line: str) -> None:
        if line.startswith("data:"):
            payload = json.loads(line[5:].strip())
            if payload.get("type") == "conversation_unread" and payload.get("conversation_id") == cid:
                raw_r = backing.get(conv_key)
                r_obj = json.loads(raw_r.decode("utf-8") if isinstance(raw_r, bytes) else raw_r) if raw_r else {}
                s_row = conv_dao.get_conversation(cid) or {}
                observed_at_broadcast.append({
                    "payload": payload,
                    "redis_unread": bool(r_obj.get("chat_v2_unread")),
                    "redis_manual": bool(r_obj.get("chat_v2_unread_manual")),
                    "sqlite_unread": bool((s_row.get("meta") or {}).get("chat_v2_unread")),
                    "sqlite_manual": bool((s_row.get("meta") or {}).get("chat_v2_unread_manual")),
                })
        await orig_broadcast(uid, line)

    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", _inspect_on_broadcast)

    assert client.get(f"/api/conversations/{cid}?messages_limit=1", headers=auth_a).status_code == 200
    assert len(observed_at_broadcast) == 1
    assert observed_at_broadcast[0] == {
        "payload": {"type": "conversation_unread", "conversation_id": cid, "unread": False},
        "redis_unread": False,
        "redis_manual": False,
        "sqlite_unread": False,
        "sqlite_manual": False,
    }

    # Failure path: mark unread again, fail persistence during GET -> no misleading unread=False broadcast
    assert client.post(f"/api/conversations/{cid}/unread", headers=auth_a, json={"unread": True}).status_code == 200
    observed_at_broadcast.clear()

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("simulated persistence failure")

    monkeypatch.setattr(server, "sync_conversation_unread_flags", _boom)
    assert client.get(f"/api/conversations/{cid}?messages_limit=1", headers=auth_a).status_code == 200
    assert observed_at_broadcast == []


def test_post_unread_concurrent_with_delete_never_resurrects_or_returns_false_200(unread_api, monkeypatch):
    """POST /unread racing with DELETE (sqlite_first) must return 404, leave no ghost Redis/SQLite data, and emit no SSE."""
    server, backing = unread_api
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.store import delete_conversation_completely, save_merged_conversation

    user_a, auth_a = _login_user(backing)
    client = TestClient(server.app)

    emitted: List[Dict[str, Any]] = []
    orig_broadcast = server._inbox_sse_broadcast_line

    async def _capture(uid: str, line: str) -> None:
        if line.startswith("data:"):
            emitted.append(json.loads(line[5:].strip()))
        await orig_broadcast(uid, line)

    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", _capture)

    def _seed(tag: str) -> tuple[str, str]:
        cid = f"conv_del_{tag}_{uuid4().hex[:6]}"
        ckey = f"conversation:{user_a}:{cid}"
        ts = "2026-12-01T15:00:00Z"
        save_merged_conversation(
            backing,
            ckey,
            {"id": cid, "user_id": user_a, "title": tag, "created_at": ts, "updated_at": ts, "messages": []},
        )
        backing.sadd(f"conversations:{user_a}", cid)
        return cid, ckey

    def _delete_like_endpoint(cid_del: str, key_del: str) -> None:
        delete_conversation_completely(backing, key_del, sqlite_first=True)
        backing.srem(f"conversations:{user_a}", cid_del)

    # Case A: DELETE already removed SQLite + Redis before POST /unread
    cid_a, key_a = _seed("before")
    assert client.delete(f"/api/conversations/{cid_a}", headers=auth_a).status_code == 200
    emitted.clear()
    assert client.post(f"/api/conversations/{cid_a}/unread", headers=auth_a, json={"unread": True}).status_code == 404
    assert backing.get(key_a) is None
    assert not backing.sismember(f"conversations:{user_a}", cid_a)
    assert conv_dao.get_conversation(cid_a) is None
    assert emitted == []

    # Case B: DELETE fires mid-flight right between SQLite commit and Redis CAS mirror (hot key)
    cid_b, key_b = _seed("midflight_hot")
    orig_get_conv = conv_dao.get_conversation
    fired_b = {"done": False}

    def _delete_before_mirror_b(conv_id: str) -> Any:
        if conv_id == cid_b and not fired_b["done"]:
            fired_b["done"] = True
            _delete_like_endpoint(cid_b, key_b)
        return orig_get_conv(conv_id)

    monkeypatch.setattr(conv_dao, "get_conversation", _delete_before_mirror_b)
    emitted.clear()
    assert client.post(f"/api/conversations/{cid_b}/unread", headers=auth_a, json={"unread": True}).status_code == 404
    assert backing.get(key_b) is None
    assert not backing.sismember(f"conversations:{user_a}", cid_b)
    assert orig_get_conv(cid_b) is None
    assert emitted == []

    # Case C: Cold Redis (root key evicted) + DELETE fires after Redis restore before verify_row
    cid_c, key_c = _seed("midflight_cold")
    backing.delete(key_c)
    backing.delete(f"conversations:{user_a}")
    calls_c = {"n": 0}

    def _delete_during_cold_restore_c(conv_id: str) -> Any:
        if conv_id == cid_c:
            calls_c["n"] += 1
            if calls_c["n"] == 2:
                # 2nd call is verify_row right after cold restore EXEC
                _delete_like_endpoint(cid_c, key_c)
        return orig_get_conv(conv_id)

    monkeypatch.setattr(conv_dao, "get_conversation", _delete_during_cold_restore_c)
    emitted.clear()
    assert client.post(f"/api/conversations/{cid_c}/unread", headers=auth_a, json={"unread": True}).status_code == 404
    assert backing.get(key_c) is None
    assert not backing.sismember(f"conversations:{user_a}", cid_c)
    assert orig_get_conv(cid_c) is None
    assert emitted == []


def test_same_key_concurrent_unread_toggles_keep_redis_and_sqlite_consistent(unread_api):
    """Interleaved same-key POST unread=True / unread=False / GET mark_read=True must never invert Redis vs SQLite."""
    server, backing = unread_api
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.store import save_merged_conversation, sync_conversation_unread_flags

    user_a, auth_a = _login_user(backing)
    cid = f"conv_samekey_{uuid4().hex[:8]}"
    conv_key = f"conversation:{user_a}:{cid}"
    orig_ts = "2026-12-01T16:00:00Z"
    save_merged_conversation(
        backing,
        conv_key,
        {
            "id": cid,
            "user_id": user_a,
            "title": "Same-Key Race",
            "created_at": orig_ts,
            "updated_at": orig_ts,
            "messages": [{"role": "user", "content": "race", "timestamp": orig_ts}],
        },
    )
    backing.sadd(f"conversations:{user_a}", cid)

    barrier = threading.Barrier(6)
    errors: List[BaseException] = []

    def _toggle_worker(want_unread: bool, manual: bool) -> None:
        try:
            barrier.wait(timeout=5)
            for _ in range(12):
                ok, _ = sync_conversation_unread_flags(
                    backing,
                    user_a,
                    cid,
                    unread=want_unread,
                    manual=manual,
                    restore_if_missing=want_unread,
                )
                assert ok is True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=_toggle_worker, args=(True, True)),
        threading.Thread(target=_toggle_worker, args=(True, True)),
        threading.Thread(target=_toggle_worker, args=(False, False)),
        threading.Thread(target=_toggle_worker, args=(False, False)),
        threading.Thread(target=_toggle_worker, args=(True, False)),
        threading.Thread(target=_toggle_worker, args=(False, False)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not errors, f"Same-key concurrency errors: {errors}"

    raw_redis = backing.get(conv_key)
    assert raw_redis is not None
    r_meta = json.loads(raw_redis.decode("utf-8") if isinstance(raw_redis, bytes) else raw_redis)
    s_row = conv_dao.get_conversation(cid)
    assert s_row is not None
    s_meta = s_row.get("meta") or {}

    r_unread = bool(r_meta.get("chat_v2_unread"))
    r_manual = r_unread and bool(r_meta.get("chat_v2_unread_manual"))
    s_unread = bool(s_meta.get("chat_v2_unread"))
    s_manual = s_unread and bool(s_meta.get("chat_v2_unread_manual"))

    assert (r_unread, r_manual) == (s_unread, s_manual)
    assert r_meta.get("updated_at") == orig_ts

    client = TestClient(server.app)
    row_api = {c["id"]: c for c in client.get("/api/conversations", headers=auth_a).json()}[cid]
    assert (row_api["chat_v2_unread"], row_api["chat_v2_unread_manual"]) == (s_unread, s_manual)
    snap = _read_inbox_snapshot(server, user_a)
    assert bool(snap["unread"].get(cid)) == s_unread
    assert bool(snap["manual_unread"].get(cid)) == s_manual


def test_deterministic_redis_watch_aba_never_inverts_mirror(unread_api, monkeypatch):
    """Deterministic ABA interleaving:
    1) Initial state: Redis=unread False, SQLite=unread False.
    2) Thread A (unread=True) commits SQLite=True, WATCHes conv_key (raw=False), reads SQLite=True,
       then pauses right before pipe.multi()/pipe.execute().
    3) Thread B (unread=False) commits SQLite=False, WATCHes conv_key (raw still False -> changed=False),
       and completes its mirror. Without unconditional SET on changed=False, Thread A's WATCH would stay valid
       and Thread A would overwrite Redis with stale unread=True while SQLite is False.
    4) Thread A resumes -> WatchError forces retry -> final Redis and SQLite BOTH agree on unread=False.
    Also verifies the cold-Redis ABA variant where Thread A restores via SET NX while Thread B flips SQLite=False.
    """
    _, backing = unread_api
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.store import save_merged_conversation, sync_conversation_unread_flags

    user_a, _ = _login_user(backing)

    # --- Variant 1: Hot-key WATCH ABA (changed=False in Thread B must invalidate Thread A's WATCH) ---
    cid = f"conv_aba_hot_{uuid4().hex[:8]}"
    conv_key = f"conversation:{user_a}:{cid}"
    orig_ts = "2026-12-01T17:00:00Z"
    save_merged_conversation(
        backing,
        conv_key,
        {"id": cid, "user_id": user_a, "title": "ABA Hot", "created_at": orig_ts, "updated_at": orig_ts, "messages": []},
    )
    backing.sadd(f"conversations:{user_a}", cid)

    a_paused_before_exec = threading.Event()
    b_finished = threading.Event()
    a_tid: Dict[str, int] = {}
    a_hit_pause = {"done": False}
    orig_get_conv = conv_dao.get_conversation

    def _hook_get_conv(conv_id: str) -> Any:
        row = orig_get_conv(conv_id)
        if conv_id == cid and threading.get_ident() == a_tid.get("id") and not a_hit_pause["done"]:
            # Pause Thread A right after reading SQLite=True (inside WATCH, before pipe.multi/execute)
            if row and (row.get("meta") or {}).get("chat_v2_unread") is True:
                a_hit_pause["done"] = True
                a_paused_before_exec.set()
                assert b_finished.wait(timeout=5), "Thread B timed out"
        return row

    monkeypatch.setattr(conv_dao, "get_conversation", _hook_get_conv)

    results: Dict[str, Any] = {}
    errors: List[BaseException] = []

    def _run_a() -> None:
        a_tid["id"] = threading.get_ident()
        try:
            results["a"] = sync_conversation_unread_flags(
                backing, user_a, cid, unread=True, manual=True, restore_if_missing=True
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def _run_b() -> None:
        try:
            assert a_paused_before_exec.wait(timeout=5), "Thread A did not pause before EXEC"
            results["b"] = sync_conversation_unread_flags(
                backing, user_a, cid, unread=False, manual=False, restore_if_missing=False
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            b_finished.set()

    ta = threading.Thread(target=_run_a)
    tb = threading.Thread(target=_run_b)
    ta.start()
    tb.start()
    ta.join(timeout=10)
    tb.join(timeout=10)

    assert not errors, f"ABA hot errors: {errors}"
    assert a_hit_pause["done"] is True
    assert results["b"] == (True, False)
    # Thread A retried after WatchError and observed final SQLite committed state (False)
    assert results["a"] == (True, False)

    raw_redis = backing.get(conv_key)
    assert raw_redis is not None
    r_meta = json.loads(raw_redis.decode("utf-8") if isinstance(raw_redis, bytes) else raw_redis)
    s_row = orig_get_conv(cid)
    assert s_row is not None
    assert not r_meta.get("chat_v2_unread")
    assert not r_meta.get("chat_v2_unread_manual")
    assert not (s_row.get("meta") or {}).get("chat_v2_unread")
    assert not (s_row.get("meta") or {}).get("chat_v2_unread_manual")

    # --- Variant 2: Cold-Redis ABA (Thread A restores via SET NX while Thread B flips SQLite=False) ---
    monkeypatch.setattr(conv_dao, "get_conversation", orig_get_conv)
    cid_cold = f"conv_aba_cold_{uuid4().hex[:8]}"
    key_cold = f"conversation:{user_a}:{cid_cold}"
    save_merged_conversation(
        backing,
        key_cold,
        {"id": cid_cold, "user_id": user_a, "title": "ABA Cold", "created_at": orig_ts, "updated_at": orig_ts, "messages": []},
    )
    backing.delete(key_cold)
    backing.delete(f"conversations:{user_a}")

    c_paused = threading.Event()
    d_done = threading.Event()
    c_tid: Dict[str, int] = {}
    c_hit = {"done": False}

    def _hook_cold(conv_id: str) -> Any:
        row = orig_get_conv(conv_id)
        if conv_id == cid_cold and threading.get_ident() == c_tid.get("id") and not c_hit["done"]:
            if row and (row.get("meta") or {}).get("chat_v2_unread") is True:
                c_hit["done"] = True
                c_paused.set()
                assert d_done.wait(timeout=5), "Thread D timed out"
        return row

    monkeypatch.setattr(conv_dao, "get_conversation", _hook_cold)
    cold_res: Dict[str, Any] = {}
    cold_errs: List[BaseException] = []

    def _run_c() -> None:
        c_tid["id"] = threading.get_ident()
        try:
            cold_res["c"] = sync_conversation_unread_flags(
                backing, user_a, cid_cold, unread=True, manual=True, restore_if_missing=True
            )
        except BaseException as exc:  # noqa: BLE001
            cold_errs.append(exc)

    def _run_d() -> None:
        try:
            assert c_paused.wait(timeout=5)
            cold_res["d"] = sync_conversation_unread_flags(
                backing, user_a, cid_cold, unread=False, manual=False, restore_if_missing=False
            )
        except BaseException as exc:  # noqa: BLE001
            cold_errs.append(exc)
        finally:
            d_done.set()

    tc = threading.Thread(target=_run_c)
    td = threading.Thread(target=_run_d)
    tc.start()
    td.start()
    tc.join(timeout=10)
    td.join(timeout=10)

    assert not cold_errs, f"ABA cold errors: {cold_errs}"
    assert c_hit["done"] is True
    assert cold_res["c"] == (True, False)
    assert cold_res["d"] == (True, False)

    raw_cold = backing.get(key_cold)
    assert raw_cold is not None
    r_cold = json.loads(raw_cold.decode("utf-8") if isinstance(raw_cold, bytes) else raw_cold)
    s_cold = orig_get_conv(cid_cold)
    assert s_cold is not None
    assert not r_cold.get("chat_v2_unread")
    assert not r_cold.get("chat_v2_unread_manual")
    assert not (s_cold.get("meta") or {}).get("chat_v2_unread")
    assert not (s_cold.get("meta") or {}).get("chat_v2_unread_manual")
