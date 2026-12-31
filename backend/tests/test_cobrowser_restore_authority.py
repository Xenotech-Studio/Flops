"""Isolated production-store + real-HTTP-route tests for CoBrowser restore-authority and strict reads.

Exercises real ``cobrowser_store`` functions (atomic Lua snapshot on real Redis,
fail-closed behavior when ``eval`` is absent, explicit opt-in non-Lua fallback),
real SQLite conversation ownership verification, real Redis ACL enforcement,
entry-count cap protection, and real FastAPI routes in ``server.app`` without
touching production databases or deleting any files/directories.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

import pytest
import redis
from starlette.testclient import TestClient

import server
from agent.conversation_system.data import conversation as conversation_data
from agent.conversation_system.data import hybrid_store
from agent.tools import cobrowser_store
from infra import redis_clients


class _SpyFaultRedis:
    """Wrap a real sandboxed Redis client to record writes/reads and inject targeted faults."""

    def __init__(
        self,
        inner: redis.Redis,
        *,
        allow_eval: bool = True,
        fail_eval: Optional[Exception] = None,
        override_eval: Any = None,
        has_override_eval: bool = False,
        fail_get: Optional[Dict[str, Exception]] = None,
        fail_smembers: Optional[Dict[str, Exception]] = None,
        fail_exists: Optional[Dict[str, Exception]] = None,
        override_smembers: Optional[Dict[str, Any]] = None,
        override_get: Optional[Dict[str, Any]] = None,
        on_get: Optional[Callable[[str], None]] = None,
        on_smembers: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._inner = inner
        self._allow_eval = allow_eval
        self._fail_eval = fail_eval
        self._override_eval = override_eval
        self._has_override_eval = has_override_eval
        self.fail_get: Dict[str, Exception] = dict(fail_get or {})
        self.fail_smembers: Dict[str, Exception] = dict(fail_smembers or {})
        self.fail_exists: Dict[str, Exception] = dict(fail_exists or {})
        self.override_smembers: Dict[str, Any] = dict(override_smembers or {})
        self.override_get: Dict[str, Any] = dict(override_get or {})
        self.on_get = on_get
        self.on_smembers = on_smembers
        self.writes: List[Tuple[str, Any]] = []
        self.get_keys: List[str] = []
        self.eval_calls: int = 0

    def _run_eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        self.eval_calls += 1
        if self._fail_eval is not None:
            raise self._fail_eval
        if self._has_override_eval:
            return self._override_eval
        return self._inner.eval(script, numkeys, *keys_and_args)

    def get(self, key: str) -> Any:
        self.get_keys.append(key)
        if self.on_get is not None:
            self.on_get(key)
        if key in self.fail_get:
            raise self.fail_get[key]
        if key in self.override_get:
            return self.override_get[key]
        return self._inner.get(key)

    def exists(self, *keys: str) -> Any:
        for k in keys:
            if k in self.fail_exists:
                raise self.fail_exists[k]
        return self._inner.exists(*keys)

    def smembers(self, key: str) -> Any:
        if self.on_smembers is not None:
            self.on_smembers(key)
        if key in self.fail_smembers:
            raise self.fail_smembers[key]
        if key in self.override_smembers:
            return self.override_smembers[key]
        return self._inner.smembers(key)

    def srem(self, key: str, *values: Any) -> Any:
        self.writes.append(("srem", (key, values)))
        return self._inner.srem(key, *values)

    def sadd(self, key: str, *values: Any) -> Any:
        self.writes.append(("sadd", (key, values)))
        return self._inner.sadd(key, *values)

    def set(self, key: str, *args: Any, **kwargs: Any) -> Any:
        self.writes.append(("set", key))
        return self._inner.set(key, *args, **kwargs)

    def setex(self, key: str, *args: Any, **kwargs: Any) -> Any:
        self.writes.append(("setex", key))
        return self._inner.setex(key, *args, **kwargs)

    def delete(self, *keys: str) -> Any:
        self.writes.append(("delete", keys))
        return self._inner.delete(*keys)

    def expire(self, key: str, ttl: Any) -> Any:
        self.writes.append(("expire", (key, ttl)))
        return self._inner.expire(key, ttl)

    def pexpire(self, key: str, ttl: Any) -> Any:
        self.writes.append(("pexpire", (key, ttl)))
        return self._inner.pexpire(key, ttl)

    def pipeline(self, *args: Any, **kwargs: Any) -> Any:
        self.writes.append(("pipeline", None))
        return self._inner.pipeline(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        if name == "eval":
            if not self._allow_eval:
                raise AttributeError("eval disabled in non-Lua test wrapper")
            return self._run_eval
        return getattr(self._inner, name)


def _make_no_lifespan_app():
    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await server.app(scope, receive, send)

    return app


def _seed_auth_user(backing: redis.Redis) -> Tuple[str, str, Dict[str, str]]:
    uid = f"cb-restore-user-{uuid4().hex}"
    token = f"cb-restore-tok-{uuid4().hex}"
    backing.setex(f"access_token_lookup:{token}", 300, uid)
    backing.setex(f"access_token:{uid}:{token}", 300, "synthetic")
    return uid, token, {"Authorization": f"Bearer {token}"}


def _seed_owned_conversation(uid: str, cid: str) -> None:
    conversation_data.init_schema()
    conversation_data.save_conversation({
        "id": cid,
        "user_id": uid,
        "title": "Test Conv",
        "created_at": "2026-12-31T00:00:00Z",
        "updated_at": "2026-12-31T00:00:00Z",
    })


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, pytestconfig: Any):
    backing = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=27)
    monkeypatch.setattr(server, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    uid, token, headers = _seed_auth_user(backing)
    cid = f"cb-restore-conv-{uuid4().hex}"
    _seed_owned_conversation(uid, cid)
    with TestClient(_make_no_lifespan_app()) as client:
        yield {
            "redis": backing,
            "client": client,
            "uid": uid,
            "token": token,
            "headers": headers,
            "cid": cid,
            "monkeypatch": monkeypatch,
        }


def test_restore_authority_lua_atomic_empty_and_populated_zero_writes_no_store(
    isolated_env: Dict[str, Any],
) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    # 1. Legitimate empty owned conversation via real Redis Lua snapshot.
    spy = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy)
    empty_resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert empty_resp.status_code == 200
    assert empty_resp.headers.get("cache-control") == "no-store"
    assert empty_resp.json() == {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": [],
        "windows": [],
    }
    assert spy.eval_calls == 1
    assert spy.writes == []
    # Confirm ownership check did NOT trigger hybrid_store Redis cache backfill.
    assert backing.get(f"conv:{cid}") is None

    # 2. Seed shared tabs (reordered), v1 regular + newtab + unmigrated legacy newtab,
    #    plus a legitimately tombstoned shared tab still lingering in sharedconv.
    t1, c1 = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/one", "m-1")
    t2, c2 = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-b", "https://example.invalid/two", "m-2")
    assert c1 and c2 and t1 and t2
    reordered = cobrowser_store.reorder_shared_tabs(
        backing, uid, cid, [t2["shared_tab_id"], t1["shared_tab_id"]], 0
    )
    assert reordered["ok"] is True

    w1 = cobrowser_store.open_window(backing, uid, "dev-a", cid, "https://example.invalid/v1")
    w_nt = cobrowser_store.open_window(backing, uid, "dev-a", cid, cobrowser_store.NEW_TAB_URL)
    assert w1 and w_nt

    legacy_wid = "dev-a:win-legacy-newtab"
    backing.set(
        cobrowser_store._win_key(uid, legacy_wid),
        json.dumps({
            "window_id": legacy_wid,
            "executor_id": "dev-a",
            "owner_conversation_id": cid,
            "shared_with": [],
            "url": cobrowser_store.NEW_TAB_URL,
            "title": "Legacy New Tab",
            "passive": False,
            "created_at": 100,
            "updated_at": 100,
            "sort_key": 0,
        }),
    )
    backing.sadd(cobrowser_store._conv_key(uid, cid), legacy_wid)

    tomb_tab = "stab-deleted-with-tomb"
    backing.sadd(cobrowser_store._shared_conv_key(uid, cid), tomb_tab)
    backing.set(
        cobrowser_store._shared_tombstone_key(uid, tomb_tab),
        json.dumps({"shared_tab_id": tomb_tab, "generation": 1, "deleted_at": 12345}),
    )

    spy2 = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy2)
    resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["ok"] is True
    assert body["storage_verified"] is True
    assert [row["shared_tab_id"] for row in body["shared_tabs"]] == [t2["shared_tab_id"], t1["shared_tab_id"]]
    returned_wids = [row["window_id"] for row in body["windows"]]
    assert returned_wids[0] == legacy_wid
    assert set(returned_wids) == {legacy_wid, w1["window_id"], w_nt["window_id"]}
    assert spy2.writes == []
    assert spy2.eval_calls == 1

    # Direct explicit opt-in fallback matches the exact same result with zero writes.
    spy_fb = _SpyFaultRedis(backing, allow_eval=False)
    fb_body = cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)
    assert fb_body == body
    assert spy_fb.writes == []

    # Tombstoned member and unmigrated legacy newtab remain untouched by read-only endpoint.
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), tomb_tab)
    assert backing.get(cobrowser_store._win_key(uid, legacy_wid)) is not None
    assert backing.get(cobrowser_store._migration_key(uid, legacy_wid)) is None


def test_missing_eval_fails_closed_in_production_and_entry_cap_blocks_lua_stall(
    isolated_env: Dict[str, Any],
) -> None:
    """Production refuses silent non-atomic fallback when eval is missing; Lua enforces entry cap in O(1)."""
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    # 1. Client without callable eval -> HTTP 503 (never silently downgrades to non-atomic fallback).
    no_eval = _SpyFaultRedis(backing, allow_eval=False)
    monkeypatch.setattr(server, "redis_client_user", no_eval)
    r_no_eval = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert r_no_eval.status_code == 503
    assert r_no_eval.headers.get("cache-control") == "no-store"
    assert no_eval.writes == []

    # 2. Entry ceiling enforced inside real Redis Lua before looping -> HTTP 503.
    monkeypatch.setattr(server, "redis_client_user", backing)
    for i in range(4):
        tab, ok = cobrowser_store.create_shared_tab(
            backing, uid, cid, "dev-a", f"https://example.invalid/cap/{i}", f"m-cap-{i}"
        )
        assert ok and tab
    monkeypatch.setattr(cobrowser_store, "MAX_RESTORE_AUTHORITY_ENTRIES", 3)
    r_cap = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert r_cap.status_code == 503
    assert r_cap.headers.get("cache-control") == "no-store"
    monkeypatch.setattr(cobrowser_store, "MAX_RESTORE_AUTHORITY_ENTRIES", 10)
    r_ok = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert r_ok.status_code == 200
    assert len(r_ok.json()["shared_tabs"]) == 4


def test_probe_5a_and_5b_concurrent_v1_to_v2_migration_never_returns_false_empty(
    isolated_env: Dict[str, Any],
) -> None:
    """Blocker 1 (Probe 5A & 5B): concurrent v1->v2 migration must NEVER produce storage_verified empty."""
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    # --- Probe 5A: migration happens right between windows read and shared_tabs read (fallback) ---
    w_5a = cobrowser_store.open_window(backing, uid, "dev-a", cid, "https://example.invalid/5a")
    assert w_5a
    wid_5a = w_5a["window_id"]
    migrated_5a = {"done": False}

    def _migrate_on_shared_smembers(key: str) -> None:
        if key == cobrowser_store._shared_conv_key(uid, cid) and not migrated_5a["done"]:
            migrated_5a["done"] = True
            res = cobrowser_store.migrate_legacy_window_to_shared(backing, uid, cid, wid_5a, "dev-a")
            assert res["ok"] is True

    spy_5a = _SpyFaultRedis(backing, allow_eval=False, on_smembers=_migrate_on_shared_smembers)
    body_5a = cobrowser_store.read_restore_authority(spy_5a, uid, cid, allow_non_atomic_fallback=True)
    assert migrated_5a["done"] is True
    assert len(body_5a["shared_tabs"]) + len(body_5a["windows"]) >= 1
    assert len(body_5a["shared_tabs"]) == 1
    assert spy_5a.writes == []

    # --- Probe 5B: migration happens AFTER SMEMBERS conv and BEFORE GET win:{wid} (fallback) ---
    cid_5b = f"cb-restore-5b-{uuid4().hex}"
    _seed_owned_conversation(uid, cid_5b)
    w_5b = cobrowser_store.open_window(backing, uid, "dev-a", cid_5b, "https://example.invalid/5b")
    assert w_5b
    wid_5b = w_5b["window_id"]
    migrated_5b = {"done": False}

    def _migrate_before_win_get(key: str) -> None:
        if key == cobrowser_store._win_key(uid, wid_5b) and not migrated_5b["done"]:
            migrated_5b["done"] = True
            res = cobrowser_store.migrate_legacy_window_to_shared(backing, uid, cid_5b, wid_5b, "dev-a")
            assert res["ok"] is True

    spy_5b = _SpyFaultRedis(backing, allow_eval=False, on_get=_migrate_before_win_get)
    body_5b = cobrowser_store.read_restore_authority(spy_5b, uid, cid_5b, allow_non_atomic_fallback=True)
    assert migrated_5b["done"] is True
    assert len(body_5b["shared_tabs"]) == 1
    assert body_5b["shared_tabs"][0]["canonical_url"] == "https://example.invalid/5b"
    assert spy_5b.writes == []

    # --- Lua snapshot also resolves stale conv member pointing via sharedlegacy alias ---
    cid_5b_lua = f"cb-restore-5b-lua-{uuid4().hex}"
    _seed_owned_conversation(uid, cid_5b_lua)
    w_lua = cobrowser_store.open_window(backing, uid, "dev-a", cid_5b_lua, "https://example.invalid/5b-lua")
    assert w_lua
    res_lua = cobrowser_store.migrate_legacy_window_to_shared(backing, uid, cid_5b_lua, w_lua["window_id"], "dev-a")
    assert res_lua["ok"] is True
    backing.sadd(cobrowser_store._conv_key(uid, cid_5b_lua), w_lua["window_id"])
    spy_lua = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy_lua)
    r_lua = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid_5b_lua}", headers=headers)
    assert r_lua.status_code == 200
    body_lua = r_lua.json()
    assert len(body_lua["shared_tabs"]) == 1
    assert body_lua["windows"] == []
    assert spy_lua.eval_calls == 1
    assert spy_lua.writes == []


def test_probe_5c_missing_entry_without_tombstone_returns_503_in_lua_and_fallback(
    isolated_env: Dict[str, Any],
) -> None:
    """Blocker 3 (Probe 5C): index hit + entry nil + no tombstone must return 503, never verified empty."""
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    # 1. v2 sharedconv contains tab_id, sharedtab deleted out-of-band, NO sharedtomb -> 503.
    t1, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/evicted", "m-evict")
    assert t1
    tid = t1["shared_tab_id"]
    backing.delete(cobrowser_store._shared_tab_key(uid, tid))
    assert backing.get(cobrowser_store._shared_tombstone_key(uid, tid)) is None

    spy_lua = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy_lua)
    resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp.status_code == 503
    assert resp.headers.get("cache-control") == "no-store"
    assert spy_lua.writes == []
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), tid)

    spy_fb = _SpyFaultRedis(backing, allow_eval=False)
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)
    assert spy_fb.writes == []

    # Corrupt tombstone -> also 503.
    backing.set(cobrowser_store._shared_tombstone_key(uid, tid), b"{corrupt-tomb")
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)

    # Valid tombstone present -> now confirmed deleted, returns 200 empty without SREM.
    backing.set(
        cobrowser_store._shared_tombstone_key(uid, tid),
        json.dumps({"shared_tab_id": tid, "generation": 1, "deleted_at": 1}),
    )
    resp_ok = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp_ok.status_code == 200
    assert resp_ok.json() == {"ok": True, "storage_verified": True, "shared_tabs": [], "windows": []}
    assert cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True) == resp_ok.json()

    # 2. v1 conv contains wid, win key deleted out-of-band (no alias) -> 503.
    cid_v1 = f"cb-restore-v1-evict-{uuid4().hex}"
    _seed_owned_conversation(uid, cid_v1)
    w1 = cobrowser_store.open_window(backing, uid, "dev-a", cid_v1, "https://example.invalid/v1-evict")
    assert w1
    backing.delete(cobrowser_store._win_key(uid, w1["window_id"]))
    resp_v1 = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid_v1}", headers=headers)
    assert resp_v1.status_code == 503
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_fb, uid, cid_v1, allow_non_atomic_fallback=True)
    assert backing.sismember(cobrowser_store._conv_key(uid, cid_v1), w1["window_id"])


def test_restore_authority_follows_existing_legacy_newtab_alias_readonly_and_dedups(
    isolated_env: Dict[str, Any],
) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    old_wid = "dev-a:win-old-nt"
    new_wid = "newtab-1122334455667788"
    backing.set(cobrowser_store._migration_key(uid, old_wid), new_wid)
    backing.set(
        cobrowser_store._win_key(uid, new_wid),
        json.dumps({
            "window_id": new_wid,
            "executor_id": "",
            "special": "newtab",
            "owner_conversation_id": cid,
            "shared_with": [],
            "url": cobrowser_store.NEW_TAB_URL,
            "title": "新标签页",
            "passive": False,
            "created_at": 1000,
            "updated_at": 1000,
            "sort_key": 0,
        }),
    )
    backing.sadd(cobrowser_store._conv_key(uid, cid), old_wid, new_wid)

    spy = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy)
    resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["storage_verified"] is True
    assert [w["window_id"] for w in body["windows"]] == [new_wid]
    assert spy.writes == []

    spy_fb = _SpyFaultRedis(backing, allow_eval=False)
    fb_body = cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)
    assert [w["window_id"] for w in fb_body["windows"]] == [new_wid]
    assert spy_fb.writes == []

    # Alias timeout -> error and zero writes.
    spy_alias_err = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_get={cobrowser_store._migration_key(uid, old_wid): redis.exceptions.TimeoutError("alias timeout")},
    )
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_alias_err, uid, cid, allow_non_atomic_fallback=True)
    assert spy_alias_err.writes == []

    # Corrupt empty alias -> 503 in Lua and error in fallback.
    backing.set(cobrowser_store._migration_key(uid, old_wid), b"")
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)


def test_two_live_shared_tabs_second_get_timeout_never_srems(isolated_env: Dict[str, Any]) -> None:
    """Core audit regression: listing 2 live tabs when the 2nd GET times out must NEVER SREM."""
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    t1, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/a", "m-a")
    t2, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/b", "m-b")
    assert t1 and t2
    t1_id, t2_id = t1["shared_tab_id"], t2["shared_tab_id"]

    # Confirm single shared_order GET on GET /api/cobrowser/shared_tabs.
    spy_order_cnt = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy_order_cnt)
    initial = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert initial.status_code == 200
    assert {r["shared_tab_id"] for r in initial.json()["shared_tabs"]} == {t1_id, t2_id}
    assert spy_order_cnt.get_keys.count(cobrowser_store._shared_order_key(uid, cid)) == 1

    # Inject transient timeout ONLY on the second tab GET.
    fault_key = cobrowser_store._shared_tab_key(uid, t2_id)
    faulty = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_get={fault_key: redis.exceptions.TimeoutError("transient GET timeout")},
    )
    monkeypatch.setattr(server, "redis_client_user", faulty)

    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert faulty.writes == []
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert faulty.writes == []
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(faulty, uid, cid, allow_non_atomic_fallback=True)
    assert faulty.writes == []

    # Direct non-strict list_shared_tabs(strict=False) must ALSO never SREM t2.
    non_strict_rows = cobrowser_store.list_shared_tabs(faulty, uid, cid, strict=False)
    assert [r["shared_tab_id"] for r in non_strict_rows] == [t1_id]
    assert faulty.writes == []

    # Once Redis recovers, BOTH live tabs are still intact.
    monkeypatch.setattr(server, "redis_client_user", backing)
    after_ra = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert after_ra.status_code == 200
    assert {r["shared_tab_id"] for r in after_ra.json()["shared_tabs"]} == {t1_id, t2_id}
    after_st = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert after_st.status_code == 200
    assert {r["shared_tab_id"] for r in after_st.json()["shared_tabs"]} == {t1_id, t2_id}
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), t2_id)


def test_storage_outages_lua_errors_none_client_smembers_and_order_selection_return_503(
    isolated_env: Dict[str, Any],
) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    t1, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/1", "m-1")
    w1 = cobrowser_store.open_window(backing, uid, "dev-a", cid, "https://example.invalid/w1")
    assert t1 and w1
    assert cobrowser_store.select_shared_tab(backing, uid, cid, t1["shared_tab_id"], 0)["ok"] is True

    # 1. Lua eval timeout & malformed Lua return -> 503.
    f_eval_err = _SpyFaultRedis(backing, allow_eval=True, fail_eval=redis.exceptions.TimeoutError("lua timeout"))
    monkeypatch.setattr(server, "redis_client_user", f_eval_err)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503

    f_eval_bad = _SpyFaultRedis(backing, allow_eval=True, override_eval=["bad-shape"], has_override_eval=True)
    monkeypatch.setattr(server, "redis_client_user", f_eval_bad)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503

    # 2. None redis_client_user -> 503 across all 4 endpoints.
    monkeypatch.setattr(server, "redis_client_user", None)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get("/api/cobrowser/executor_windows?executor_id=dev-a", headers=headers).status_code == 503

    # 3. SMEMBERS failure on sharedconv -> 503.
    f_shared_sm = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_smembers={cobrowser_store._shared_conv_key(uid, cid): redis.exceptions.ConnectionError("down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_shared_sm)
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(f_shared_sm, uid, cid, allow_non_atomic_fallback=True)
    assert f_shared_sm.writes == []

    # 4. SMEMBERS failure on conv -> 503.
    f_win_sm = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_smembers={cobrowser_store._conv_key(uid, cid): redis.exceptions.ConnectionError("down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_win_sm)
    assert client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers).status_code == 503
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(f_win_sm, uid, cid, allow_non_atomic_fallback=True)
    assert f_win_sm.writes == []

    # 5. SMEMBERS failure on exec -> 503.
    f_exec_sm = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_smembers={cobrowser_store._exec_key(uid, "dev-a"): redis.exceptions.ConnectionError("down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_exec_sm)
    assert client.get("/api/cobrowser/executor_windows?executor_id=dev-a", headers=headers).status_code == 503

    # 6. Single window GET timeout -> error, NEVER SREM.
    f_win_get = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_get={cobrowser_store._win_key(uid, w1["window_id"]): redis.exceptions.TimeoutError("win timeout")},
    )
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(f_win_get, uid, cid, allow_non_atomic_fallback=True)
    assert f_win_get.writes == []
    assert cobrowser_store.list_conversation_windows(f_win_get, uid, cid, strict=False, read_only=True) == []
    assert backing.sismember(cobrowser_store._conv_key(uid, cid), w1["window_id"])

    # 7. shared_order GET timeout -> 503 on shared_tabs & error on fallback.
    f_order = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_get={cobrowser_store._shared_order_key(uid, cid): redis.exceptions.TimeoutError("order timeout")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_order)
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(f_order, uid, cid, allow_non_atomic_fallback=True)

    # 8. shared_selection GET timeout -> 503 on shared_tabs (restore-authority does not depend on selection).
    f_sel = _SpyFaultRedis(
        backing,
        allow_eval=True,
        fail_get={cobrowser_store._shared_active_key(uid, cid): redis.exceptions.TimeoutError("sel timeout")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_sel)
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "bad_payload",
    [
        b"{not-valid-json",
        b"",
        b"[]",
        b"null",
        b"123",
        b'{"shared_tab_id":"wrong-id","conversation_id":"x"}',
        b'{"shared_tab_id":"","conversation_id":"x"}',
    ],
)
def test_corrupt_shared_tab_payload_returns_503_and_never_srems(
    isolated_env: Dict[str, Any],
    bad_payload: bytes,
) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    tab_id = f"stab-corrupt-{uuid4().hex[:8]}"
    backing.sadd(cobrowser_store._shared_conv_key(uid, cid), tab_id)
    backing.set(cobrowser_store._shared_tab_key(uid, tab_id), bad_payload)

    spy = _SpyFaultRedis(backing, allow_eval=True)
    monkeypatch.setattr(server, "redis_client_user", spy)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert cobrowser_store.list_shared_tabs(spy, uid, cid, strict=False) == []
    assert spy.writes == []
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), tab_id)

    spy_fb = _SpyFaultRedis(backing, allow_eval=False)
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)
    assert spy_fb.writes == []


def test_probes_5e_5f_corrupt_window_ownership_order_selection_and_smembers(
    isolated_env: Dict[str, Any],
) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    wid = f"dev-a:win-corrupt-{uuid4().hex[:8]}"
    backing.sadd(cobrowser_store._conv_key(uid, cid), wid)
    backing.sadd(cobrowser_store._exec_key(uid, "dev-a"), wid)
    bad_window_payloads = (
        b"{bad",
        b"",
        b"[]",
        b'{"foo":"bar"}',
        json.dumps({"window_id": wid, "owner_conversation_id": cid, "sort_key": "not-an-int"}).encode(),
        # Probe 5E: key wid != JSON window_id
        json.dumps({"window_id": "dev-a:win-DIFFERENT", "owner_conversation_id": cid, "shared_with": []}).encode(),
        # Probe 5F: window belongs to another conversation, not cid
        json.dumps({"window_id": wid, "owner_conversation_id": "other-conv", "shared_with": ["third-conv"]}).encode(),
    )
    for payload in bad_window_payloads:
        backing.set(cobrowser_store._win_key(uid, wid), payload)
        spy = _SpyFaultRedis(backing, allow_eval=True)
        monkeypatch.setattr(server, "redis_client_user", spy)
        assert client.get(
            f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers
        ).status_code == 503
        assert spy.writes == []
        spy_fb = _SpyFaultRedis(backing, allow_eval=False)
        with pytest.raises(cobrowser_store.CobrowserStorageError):
            cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)
        assert spy_fb.writes == []
        assert client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers).status_code == 503
        assert cobrowser_store.list_conversation_windows(spy_fb, uid, cid, strict=False, read_only=False) == []
        assert not any(op == "srem" for op, _ in spy_fb.writes)
        assert backing.sismember(cobrowser_store._conv_key(uid, cid), wid)

    # Restore valid window so we can test order/selection/smembers independently.
    backing.set(
        cobrowser_store._win_key(uid, wid),
        json.dumps({
            "window_id": wid,
            "executor_id": "dev-a",
            "owner_conversation_id": cid,
            "shared_with": [],
            "url": "https://example.invalid/ok",
            "title": "OK",
            "passive": False,
            "created_at": 10,
            "updated_at": 10,
            "sort_key": 0,
        }),
    )

    # 2. Corrupt shared_order JSON -> 503 in Lua, error in fallback, 503 on /shared_tabs.
    for bad_order in (b"{bad", b'{"order":"not-a-list"}', b'{"order":[],"revision":"nan"}'):
        backing.set(cobrowser_store._shared_order_key(uid, cid), bad_order)
        monkeypatch.setattr(server, "redis_client_user", backing)
        assert client.get(
            f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers
        ).status_code == 503
        assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
        with pytest.raises(cobrowser_store.CobrowserStorageError):
            cobrowser_store.read_restore_authority(
                _SpyFaultRedis(backing, allow_eval=False), uid, cid, allow_non_atomic_fallback=True
            )
    backing.set(cobrowser_store._shared_order_key(uid, cid), json.dumps({"order": [], "revision": 0}))

    # 3. Corrupt shared_selection JSON -> 503 on /shared_tabs.
    for bad_sel in (b"{bad", b'{"shared_tab_id":123,"revision":1}', b'{"shared_tab_id":"","revision":"bad"}'):
        backing.set(cobrowser_store._shared_active_key(uid, cid), bad_sel)
        monkeypatch.setattr(server, "redis_client_user", backing)
        assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503

    # 4. Invalid SMEMBERS response shapes / undecodable member -> error on fallback.
    for bad_members in (None, 42, {b"\xff\xfe"}, {b""}):
        spy_sm = _SpyFaultRedis(
            backing,
            allow_eval=False,
            override_smembers={cobrowser_store._shared_conv_key(uid, cid): bad_members},
        )
        with pytest.raises(cobrowser_store.CobrowserStorageError):
            cobrowser_store.read_restore_authority(spy_sm, uid, cid, allow_non_atomic_fallback=True)


def test_blocker2_auth_conversation_ownership_and_fail_closed_storage(isolated_env: Dict[str, Any]) -> None:
    """Blocker 2: unauthorized / nonexistent conversation must return 404; uncertain auth/DB must return 503."""
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid_a: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers_a: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    t1, _ = cobrowser_store.create_shared_tab(backing, uid_a, cid, "dev-a", "https://example.invalid/secret", "m-sec")
    w1 = cobrowser_store.open_window(backing, uid_a, "dev-a", cid, "https://example.invalid/v1-sec")
    assert t1 and w1

    r_no_auth = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}")
    assert r_no_auth.status_code == 401
    assert r_no_auth.headers.get("cache-control") == "no-store"

    r_bad_scheme = client.get(
        f"/api/cobrowser/restore-authority?conversation_id={cid}",
        headers={"Authorization": "Basic abc"},
    )
    assert r_bad_scheme.status_code == 401
    assert r_bad_scheme.headers.get("cache-control") == "no-store"

    r_bad_tok = client.get(
        f"/api/cobrowser/restore-authority?conversation_id={cid}",
        headers={"Authorization": "Bearer non-existent-token"},
    )
    assert r_bad_tok.status_code == 403
    assert r_bad_tok.headers.get("cache-control") == "no-store"

    r_empty_cid = client.get("/api/cobrowser/restore-authority", headers=headers_a)
    assert r_empty_cid.status_code == 400
    assert r_empty_cid.headers.get("cache-control") == "no-store"
    assert client.get("/api/cobrowser/restore-authority?conversation_id=%20%20", headers=headers_a).status_code == 400

    # Different authenticated user querying User A's conversation_id -> 404 (NEVER 200 verified empty!).
    _uid_b, _tok_b, headers_b = _seed_auth_user(backing)
    resp_b = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers_b)
    assert resp_b.status_code == 404
    assert resp_b.headers.get("cache-control") == "no-store"

    # Colon injection attempt -> 404.
    resp_colon = client.get(
        f"/api/cobrowser/restore-authority?conversation_id={uid_a}:{cid}",
        headers=headers_b,
    )
    assert resp_colon.status_code == 404

    # Non-existent conversation for User A -> 404.
    resp_missing = client.get(
        f"/api/cobrowser/restore-authority?conversation_id=nonexistent-{uuid4().hex}",
        headers=headers_a,
    )
    assert resp_missing.status_code == 404
    assert resp_missing.headers.get("cache-control") == "no-store"

    # Legacy Redis-only conversation (no SQLite row, only conversation:{uid}:{cid}) -> 200.
    legacy_cid = f"cb-legacy-redis-conv-{uuid4().hex}"
    backing.set(f"conversation:{uid_a}:{legacy_cid}", "{}")
    resp_legacy = client.get(f"/api/cobrowser/restore-authority?conversation_id={legacy_cid}", headers=headers_a)
    assert resp_legacy.status_code == 200
    assert resp_legacy.json() == {"ok": True, "storage_verified": True, "shared_tabs": [], "windows": []}

    # SQLite ownership check failure -> fail-closed 503.
    def _broken_sqlite(_cid: str, _uid: str) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(hybrid_store, "conversation_exists", _broken_sqlite)
    resp_sql_err = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers_a)
    assert resp_sql_err.status_code == 503
    assert resp_sql_err.headers.get("cache-control") == "no-store"
    monkeypatch.undo()
    monkeypatch.setattr(server, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)

    # Redis EXISTS failure during legacy ownership fallback -> fail-closed 503.
    missing_cid = f"cb-exists-err-{uuid4().hex}"
    f_exists = _SpyFaultRedis(
        backing,
        allow_eval=True,
        fail_exists={f"conversation:{uid_a}:{missing_cid}": redis.exceptions.ConnectionError("redis down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_exists)
    resp_ex_err = client.get(f"/api/cobrowser/restore-authority?conversation_id={missing_cid}", headers=headers_a)
    assert resp_ex_err.status_code == 503
    assert resp_ex_err.headers.get("cache-control") == "no-store"

    # Auth Redis failure -> fail-closed 503 with no-store.
    monkeypatch.setattr(server, "redis_client_user", backing)
    f_auth_err = _SpyFaultRedis(
        backing,
        allow_eval=True,
        fail_get={f"access_token_lookup:{isolated_env['token']}": redis.exceptions.ConnectionError("auth redis down")},
    )
    monkeypatch.setattr(server.app.state, "redis_user", f_auth_err, raising=False)
    resp_auth_err = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers_a)
    assert resp_auth_err.status_code == 503
    assert resp_auth_err.headers.get("cache-control") == "no-store"

    # Restore healthy auth Redis -> User A still gets 200 with both records.
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    resp_a = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers_a)
    assert resp_a.status_code == 200
    assert resp_a.headers.get("cache-control") == "no-store"
    body_a = resp_a.json()
    assert len(body_a["shared_tabs"]) == 1
    assert len(body_a["windows"]) == 1


def test_close_window_fault_protection_and_other_endpoints_compatibility(isolated_env: Dict[str, Any]) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    t1, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/s1", "m-compat-1")
    assert t1
    open_resp = client.post(
        "/api/cobrowser/windows/open",
        headers=headers,
        json={"conversation_id": cid, "device_id": "dev-a", "url": "https://example.invalid/w-compat"},
    )
    assert open_resp.status_code == 200
    wid = open_resp.json()["window_id"]

    st_resp = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert st_resp.status_code == 200
    st_body = st_resp.json()
    assert st_body["ok"] is True
    assert set(st_body.keys()) == {"ok", "shared_tabs", "shared_selection", "shared_order_revision"}
    assert [r["shared_tab_id"] for r in st_body["shared_tabs"]] == [t1["shared_tab_id"]]

    win_resp = client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers)
    assert win_resp.status_code == 200
    assert win_resp.json()["ok"] is True
    assert [w["window_id"] for w in win_resp.json()["windows"]] == [wid]

    exec_resp = client.get("/api/cobrowser/executor_windows?executor_id=dev-a", headers=headers)
    assert exec_resp.status_code == 200
    assert exec_resp.json() == {"ok": True, "executor_id": "dev-a", "window_ids": [wid]}

    detail_resp = client.get(f"/api/cobrowser/windows/{wid}", headers=headers)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["ok"] is True
    assert detail_resp.json()["window"]["window_id"] == wid

    # close_window must NOT SREM when GET times out!
    spy_close = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_get={cobrowser_store._win_key(uid, wid): redis.exceptions.TimeoutError("close GET timeout")},
    )
    close_res = cobrowser_store.close_window(spy_close, uid, cid, wid)
    assert close_res["ok"] is False
    assert spy_close.writes == []
    assert backing.sismember(cobrowser_store._conv_key(uid, cid), wid)

    # Genuine close on another device -> restore-authority reflects verified empty state.
    del_tab = client.post(
        "/api/cobrowser/shared_tabs/delete",
        headers=headers,
        json={"shared_tab_id": t1["shared_tab_id"], "generation": t1["generation"]},
    )
    assert del_tab.status_code == 200
    assert del_tab.json()["ok"] is True

    close_win = client.post(
        "/api/cobrowser/windows/close",
        headers=headers,
        json={"conversation_id": cid, "window_id": wid},
    )
    assert close_win.status_code == 200
    assert close_win.json()["ok"] is True
    assert close_win.json()["action"] == "removed"

    ra_after = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert ra_after.status_code == 200
    assert ra_after.json() == {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": [],
        "windows": [],
    }

    # Concurrent real delete_shared_tab between SMEMBERS and GET (writes tombstone):
    # explicit fallback sees valid tombstone -> 200-equivalent empty, zero writes.
    t_race, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/race", "m-race")
    assert t_race
    race_tab_key = cobrowser_store._shared_tab_key(uid, t_race["shared_tab_id"])
    deleted_once = {"done": False}

    def _delete_during_read(key: str) -> None:
        if key == race_tab_key and not deleted_once["done"]:
            deleted_once["done"] = True
            res = cobrowser_store.delete_shared_tab(backing, uid, t_race["shared_tab_id"], t_race["generation"])
            assert res["ok"] is True

    spy_race = _SpyFaultRedis(backing, allow_eval=False, on_get=_delete_during_read)
    ra_race = cobrowser_store.read_restore_authority(spy_race, uid, cid, allow_non_atomic_fallback=True)
    assert ra_race == {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": [],
        "windows": [],
    }
    assert spy_race.writes == []


def test_real_redis_large_set_2000_pass_and_2001_scard_pregate_skips_smembers(
    isolated_env: Dict[str, Any],
) -> None:
    """Real Redis 6.0.16 test at actual cap (2000): 2000 -> 200; 2001 -> 503 with SCARD=2, SMEMBERS=0."""
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    assert cobrowser_store.MAX_RESTORE_AUTHORITY_ENTRIES == 2000
    conv_key = cobrowser_store._shared_conv_key(uid, cid)
    pipe = backing.pipeline(transaction=False)
    for idx in range(2000):
        tid = f"stab-big-{idx:04d}"
        tab = {
            "shared_tab_id": tid,
            "conversation_id": cid,
            "canonical_url": f"https://example.invalid/big/{idx}",
            "canonical_revision": 1,
            "generation": 1,
            "title": f"Tab {idx}",
            "created_at": 1000 + idx,
            "updated_at": 1000 + idx,
            "instances": [],
        }
        pipe.set(cobrowser_store._shared_tab_key(uid, tid), json.dumps(tab))
        pipe.sadd(conv_key, tid)
    pipe.execute()

    monkeypatch.setattr(server, "redis_client_user", backing)
    r_2000 = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert r_2000.status_code == 200
    assert r_2000.headers.get("cache-control") == "no-store"
    body_2000 = r_2000.json()
    assert body_2000["storage_verified"] is True
    assert len(body_2000["shared_tabs"]) == 2000

    # Add 2001st tab -> SCARD pre-gate must fail closed 503 BEFORE calling SMEMBERS!
    tid_extra = "stab-big-2000"
    backing.set(
        cobrowser_store._shared_tab_key(uid, tid_extra),
        json.dumps({
            "shared_tab_id": tid_extra,
            "conversation_id": cid,
            "canonical_url": "https://example.invalid/big/2000",
            "canonical_revision": 1,
            "generation": 1,
            "title": "Tab 2000",
            "created_at": 3000,
            "updated_at": 3000,
            "instances": [],
        }),
    )
    backing.sadd(conv_key, tid_extra)

    before_stats = backing.info("commandstats")
    r_2001 = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    after_stats = backing.info("commandstats")
    assert r_2001.status_code == 503
    assert r_2001.headers.get("cache-control") == "no-store"

    def _delta(cmd: str) -> int:
        return int(after_stats.get(f"cmdstat_{cmd}", {}).get("calls", 0)) - int(
            before_stats.get(f"cmdstat_{cmd}", {}).get("calls", 0)
        )

    assert _delta("eval") == 1
    assert _delta("scard") == 2
    assert _delta("smembers") == 0
    for wcmd in ("set", "setex", "del", "srem", "sadd", "expire", "pexpire"):
        assert _delta(wcmd) == 0, f"unexpected write command {wcmd}"
    assert backing.scard(conv_key) == 2001

    # Fallback SCARD pre-gate also aborts before SMEMBERS.
    spy_fb = _SpyFaultRedis(
        backing,
        allow_eval=False,
        fail_smembers={conv_key: AssertionError("SMEMBERS must not be called when SCARD exceeds cap")},
    )
    with pytest.raises(cobrowser_store.CobrowserStorageError):
        cobrowser_store.read_restore_authority(spy_fb, uid, cid, allow_non_atomic_fallback=True)

    # Legacy GET /api/cobrowser/shared_tabs remains compatible and returns all 2001 tabs.
    r_legacy = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert r_legacy.status_code == 200
    assert len(r_legacy.json()["shared_tabs"]) == 2001


def test_real_redis_minimal_acl_commands_exact_enforcement(
    isolated_env: Dict[str, Any],
    pytestconfig: Any,
) -> None:
    """Verify exact minimal Redis ACL command set: +select +get +exists +smembers +scard +eval."""
    sock_path = pytestconfig._flops_test_redis_socket
    admin = redis.Redis(unix_socket_path=sock_path, db=26)
    uid, _tok, headers = _seed_auth_user(admin)
    cid = f"cb-acl-exact-{uuid4().hex}"
    _seed_owned_conversation(uid, cid)
    t1, ok = cobrowser_store.create_shared_tab(admin, uid, cid, "dev-acl", "https://example.invalid/acl", "m-acl")
    assert ok and t1

    client: TestClient = isolated_env["client"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]
    key_patterns = ["cobrowser:*", "conversation:*", "access_token*"]

    # 1. Exact minimal command set (no +@read wildcard, only exact documented commands) -> 200.
    pw_exact = uuid4().hex
    u_exact = f"cb_acl_exact_{uuid4().hex[:8]}"
    admin.acl_setuser(
        u_exact, enabled=True, passwords=["+" + pw_exact], keys=key_patterns,
        commands=["+select", "+get", "+exists", "+smembers", "+scard", "+eval"],
    )
    r_exact = redis.Redis(unix_socket_path=sock_path, db=26, username=u_exact, password=pw_exact)
    monkeypatch.setattr(server.app.state, "redis_user", r_exact, raising=False)
    monkeypatch.setattr(server, "redis_client_user", r_exact)
    resp_ok = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp_ok.status_code == 200
    assert resp_ok.headers.get("cache-control") == "no-store"
    assert len(resp_ok.json()["shared_tabs"]) == 1

    # 2. Missing +eval -> 503.
    pw_no_eval = uuid4().hex
    u_no_eval = f"cb_acl_noeval_{uuid4().hex[:8]}"
    admin.acl_setuser(
        u_no_eval, enabled=True, passwords=["+" + pw_no_eval], keys=key_patterns,
        commands=["+select", "+get", "+exists", "+smembers", "+scard"],
    )
    r_no_eval = redis.Redis(unix_socket_path=sock_path, db=26, username=u_no_eval, password=pw_no_eval)
    monkeypatch.setattr(server.app.state, "redis_user", r_no_eval, raising=False)
    monkeypatch.setattr(server, "redis_client_user", r_no_eval)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503

    # 3. Missing +scard -> 503.
    pw_no_scard = uuid4().hex
    u_no_scard = f"cb_acl_noscard_{uuid4().hex[:8]}"
    admin.acl_setuser(
        u_no_scard, enabled=True, passwords=["+" + pw_no_scard], keys=key_patterns,
        commands=["+select", "+get", "+exists", "+smembers", "+eval"],
    )
    r_no_scard = redis.Redis(unix_socket_path=sock_path, db=26, username=u_no_scard, password=pw_no_scard)
    monkeypatch.setattr(server.app.state, "redis_user", r_no_scard, raising=False)
    monkeypatch.setattr(server, "redis_client_user", r_no_scard)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503

