"""Isolated production-store + real-HTTP-route tests for CoBrowser restore-authority and strict reads.

Exercises real ``cobrowser_store`` functions and real FastAPI routes in ``server.app``
against the sandboxed unix-socket Redis started by root ``conftest.py`` (no real Redis,
no real user IDs, no mocks replacing core store/route logic).
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from uuid import uuid4

import pytest
import redis
from starlette.testclient import TestClient

import server
from agent.tools import cobrowser_store
from infra import redis_clients


class _SpyFaultRedis:
    """Wrap a real sandboxed Redis client to record all writes and inject targeted read faults."""

    def __init__(
        self,
        inner: redis.Redis,
        *,
        fail_get: Optional[Dict[str, Exception]] = None,
        fail_smembers: Optional[Dict[str, Exception]] = None,
        override_smembers: Optional[Dict[str, Any]] = None,
        override_get: Optional[Dict[str, Any]] = None,
        on_get: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._inner = inner
        self.fail_get: Dict[str, Exception] = dict(fail_get or {})
        self.fail_smembers: Dict[str, Exception] = dict(fail_smembers or {})
        self.override_smembers: Dict[str, Any] = dict(override_smembers or {})
        self.override_get: Dict[str, Any] = dict(override_get or {})
        self.on_get = on_get
        self.writes: List[Tuple[str, Any]] = []

    def get(self, key: str) -> Any:
        if self.on_get is not None:
            self.on_get(key)
        if key in self.fail_get:
            raise self.fail_get[key]
        if key in self.override_get:
            return self.override_get[key]
        return self._inner.get(key)

    def smembers(self, key: str) -> Any:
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


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch, pytestconfig: Any):
    backing = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=27)
    monkeypatch.setattr(server, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    uid, token, headers = _seed_auth_user(backing)
    cid = f"cb-restore-conv-{uuid4().hex}"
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


def test_restore_authority_empty_and_populated_has_zero_side_effects(isolated_env: Dict[str, Any]) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    # 1. Legitimate empty conversation -> 200 with storage_verified=True and zero writes.
    spy = _SpyFaultRedis(backing)
    monkeypatch.setattr(server, "redis_client_user", spy)
    empty_resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert empty_resp.status_code == 200
    assert empty_resp.json() == {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": [],
        "windows": [],
    }
    assert spy.writes == []

    # 2. Seed real shared tabs (reordered), real v1 windows (regular + newtab + unmigrated legacy newtab),
    #    plus confirmed-nil dangling index entries in both sharedconv and conv.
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

    # Genuine nil dangling index entries (e.g. TTL expired or deleted concurrently).
    dangling_tab = "stab-dangling-nil"
    dangling_win = "dev-a:win-dangling-nil"
    backing.sadd(cobrowser_store._shared_conv_key(uid, cid), dangling_tab)
    backing.sadd(cobrowser_store._conv_key(uid, cid), dangling_win)

    spy2 = _SpyFaultRedis(backing)
    monkeypatch.setattr(server, "redis_client_user", spy2)
    resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["storage_verified"] is True
    assert [row["shared_tab_id"] for row in body["shared_tabs"]] == [t2["shared_tab_id"], t1["shared_tab_id"]]
    returned_wids = [row["window_id"] for row in body["windows"]]
    assert returned_wids[0] == legacy_wid
    assert set(returned_wids) == {legacy_wid, w1["window_id"], w_nt["window_id"]}

    # Strictly zero writes: no SREM, no migration, no EXPIRE, no pipeline.
    assert spy2.writes == []
    # Dangling index members and unmigrated legacy newtab remain untouched.
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), dangling_tab)
    assert backing.sismember(cobrowser_store._conv_key(uid, cid), dangling_win)
    assert backing.get(cobrowser_store._win_key(uid, legacy_wid)) is not None
    assert backing.get(cobrowser_store._migration_key(uid, legacy_wid)) is None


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
    # Put BOTH old_wid and new_wid in conv set to simulate a racing reader / stale index.
    backing.sadd(cobrowser_store._conv_key(uid, cid), old_wid, new_wid)

    spy = _SpyFaultRedis(backing)
    monkeypatch.setattr(server, "redis_client_user", spy)
    resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["storage_verified"] is True
    assert [w["window_id"] for w in body["windows"]] == [new_wid]
    assert spy.writes == []

    # Fault while reading alias -> 503 and zero writes.
    spy_alias_err = _SpyFaultRedis(
        backing,
        fail_get={cobrowser_store._migration_key(uid, old_wid): redis.exceptions.TimeoutError("alias timeout")},
    )
    monkeypatch.setattr(server, "redis_client_user", spy_alias_err)
    r_err = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert r_err.status_code == 503
    assert spy_alias_err.writes == []

    # Corrupt empty alias -> 503 and zero writes.
    backing.set(cobrowser_store._migration_key(uid, old_wid), b"")
    spy_empty_alias = _SpyFaultRedis(backing)
    monkeypatch.setattr(server, "redis_client_user", spy_empty_alias)
    r_corrupt = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert r_corrupt.status_code == 503
    assert spy_empty_alias.writes == []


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

    # Confirm both exist cleanly first.
    initial = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert initial.status_code == 200
    assert {r["shared_tab_id"] for r in initial.json()["shared_tabs"]} == {t1_id, t2_id}

    # Inject transient timeout ONLY on the second tab GET.
    fault_key = cobrowser_store._shared_tab_key(uid, t2_id)
    faulty = _SpyFaultRedis(backing, fail_get={fault_key: redis.exceptions.TimeoutError("transient GET timeout")})
    monkeypatch.setattr(server, "redis_client_user", faulty)

    # 1) New restore-authority endpoint -> 503, zero writes.
    ra_resp = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert ra_resp.status_code == 503
    assert faulty.writes == []

    # 2) Legacy GET /api/cobrowser/shared_tabs -> 503, zero writes (never SREM!).
    st_resp = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert st_resp.status_code == 503
    assert faulty.writes == []

    # 3) Direct non-strict list_shared_tabs(strict=False) -> MUST NOT SREM t2!
    non_strict_rows = cobrowser_store.list_shared_tabs(faulty, uid, cid, strict=False)
    assert [r["shared_tab_id"] for r in non_strict_rows] == [t1_id]
    assert faulty.writes == []

    # 4) Once transient Redis fault clears, BOTH live tabs are still intact in index and readable!
    monkeypatch.setattr(server, "redis_client_user", backing)
    after_ra = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert after_ra.status_code == 200
    assert {r["shared_tab_id"] for r in after_ra.json()["shared_tabs"]} == {t1_id, t2_id}

    after_st = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert after_st.status_code == 200
    assert {r["shared_tab_id"] for r in after_st.json()["shared_tabs"]} == {t1_id, t2_id}
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), t2_id)


def test_storage_outages_none_client_smembers_and_order_selection_return_503(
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
    sel = cobrowser_store.select_shared_tab(backing, uid, cid, t1["shared_tab_id"], 0)
    assert sel["ok"] is True

    # 1. None redis_client_user (auth still resolves via app.state.redis_user).
    monkeypatch.setattr(server, "redis_client_user", None)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get("/api/cobrowser/executor_windows?executor_id=dev-a", headers=headers).status_code == 503

    # 2. SMEMBERS failure on sharedconv -> 503 on both restore-authority and shared_tabs.
    f_shared_sm = _SpyFaultRedis(
        backing,
        fail_smembers={cobrowser_store._shared_conv_key(uid, cid): redis.exceptions.ConnectionError("down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_shared_sm)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert f_shared_sm.writes == []

    # 3. SMEMBERS failure on conv -> 503 on both restore-authority and windows.
    f_win_sm = _SpyFaultRedis(
        backing,
        fail_smembers={cobrowser_store._conv_key(uid, cid): redis.exceptions.ConnectionError("down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_win_sm)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers).status_code == 503
    assert f_win_sm.writes == []

    # 4. SMEMBERS failure on exec -> 503 on executor_windows.
    f_exec_sm = _SpyFaultRedis(
        backing,
        fail_smembers={cobrowser_store._exec_key(uid, "dev-a"): redis.exceptions.ConnectionError("down")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_exec_sm)
    assert client.get("/api/cobrowser/executor_windows?executor_id=dev-a", headers=headers).status_code == 503

    # 5. Single window GET timeout -> 503 on restore-authority & windows, NEVER SREM.
    f_win_get = _SpyFaultRedis(
        backing,
        fail_get={cobrowser_store._win_key(uid, w1["window_id"]): redis.exceptions.TimeoutError("win timeout")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_win_get)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert f_win_get.writes == []
    # Also test non-strict list_conversation_windows preserves index on GET error.
    assert cobrowser_store.list_conversation_windows(f_win_get, uid, cid, strict=False, read_only=True) == []
    assert backing.sismember(cobrowser_store._conv_key(uid, cid), w1["window_id"])

    # 6. shared_order GET timeout -> 503 on restore-authority & shared_tabs.
    f_order = _SpyFaultRedis(
        backing,
        fail_get={cobrowser_store._shared_order_key(uid, cid): redis.exceptions.TimeoutError("order timeout")},
    )
    monkeypatch.setattr(server, "redis_client_user", f_order)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503

    # 7. shared_selection GET timeout -> 503 on shared_tabs (restore-authority does not need selection).
    f_sel = _SpyFaultRedis(
        backing,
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

    spy = _SpyFaultRedis(backing)
    monkeypatch.setattr(server, "redis_client_user", spy)
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
    assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    assert cobrowser_store.list_shared_tabs(spy, uid, cid, strict=False) == []
    assert spy.writes == []
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), tab_id)


def test_corrupt_window_order_selection_and_invalid_smembers_return_503_without_srem(
    isolated_env: Dict[str, Any],
) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers: Dict[str, str] = isolated_env["headers"]
    monkeypatch: pytest.MonkeyPatch = isolated_env["monkeypatch"]

    # 1. Corrupt window JSON / invalid fields -> 503 on restore-authority, windows, executor_windows; never SREM.
    wid = f"dev-a:win-corrupt-{uuid4().hex[:8]}"
    backing.sadd(cobrowser_store._conv_key(uid, cid), wid)
    backing.sadd(cobrowser_store._exec_key(uid, "dev-a"), wid)
    for payload in (
        b"{bad",
        b"",
        b"[]",
        b'{"foo":"bar"}',
        json.dumps({"window_id": wid, "owner_conversation_id": cid, "sort_key": "not-an-int"}).encode(),
    ):
        backing.set(cobrowser_store._win_key(uid, wid), payload)
        spy = _SpyFaultRedis(backing)
        monkeypatch.setattr(server, "redis_client_user", spy)
        assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
        assert client.get(f"/api/cobrowser/windows?conversation_id={cid}", headers=headers).status_code == 503
        assert client.get("/api/cobrowser/executor_windows?executor_id=dev-a", headers=headers).status_code == 503
        assert cobrowser_store.list_conversation_windows(spy, uid, cid, strict=False, read_only=False) == []
        # Note: non-read-only list_conversation_windows uses pipeline WATCH/GET, but must NOT SREM!
        assert not any(op == "srem" for op, _ in spy.writes)
        assert backing.sismember(cobrowser_store._conv_key(uid, cid), wid)
        assert backing.sismember(cobrowser_store._exec_key(uid, "dev-a"), wid)

    # Clean up corrupt window key to a valid window so we can test order/selection/smembers independently.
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

    # 2. Corrupt shared_order JSON -> 503 on restore-authority & shared_tabs.
    for bad_order in (b"{bad", b'{"order":"not-a-list"}', b'{"order":[],"revision":"nan"}'):
        backing.set(cobrowser_store._shared_order_key(uid, cid), bad_order)
        monkeypatch.setattr(server, "redis_client_user", backing)
        assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503
        assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503
    backing.set(cobrowser_store._shared_order_key(uid, cid), json.dumps({"order": [], "revision": 0}))

    # 3. Corrupt shared_selection JSON -> 503 on shared_tabs.
    for bad_sel in (b"{bad", b'{"shared_tab_id":123,"revision":1}', b'{"shared_tab_id":"","revision":"bad"}'):
        backing.set(cobrowser_store._shared_active_key(uid, cid), bad_sel)
        monkeypatch.setattr(server, "redis_client_user", backing)
        assert client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers).status_code == 503

    # 4. Invalid SMEMBERS response shapes / undecodable member -> 503 on restore-authority.
    for bad_members in (None, 42, {b"\xff\xfe"}, {b""}):
        spy_sm = _SpyFaultRedis(
            backing,
            override_smembers={cobrowser_store._shared_conv_key(uid, cid): bad_members},
        )
        monkeypatch.setattr(server, "redis_client_user", spy_sm)
        assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers).status_code == 503


def test_restore_authority_auth_validation_and_cross_user_isolation(isolated_env: Dict[str, Any]) -> None:
    backing: redis.Redis = isolated_env["redis"]
    client: TestClient = isolated_env["client"]
    uid_a: str = isolated_env["uid"]
    cid: str = isolated_env["cid"]
    headers_a: Dict[str, str] = isolated_env["headers"]

    t1, _ = cobrowser_store.create_shared_tab(backing, uid_a, cid, "dev-a", "https://example.invalid/secret", "m-sec")
    w1 = cobrowser_store.open_window(backing, uid_a, "dev-a", cid, "https://example.invalid/v1-sec")
    assert t1 and w1

    # Missing / malformed / invalid auth.
    assert client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}").status_code == 401
    assert client.get(
        f"/api/cobrowser/restore-authority?conversation_id={cid}",
        headers={"Authorization": "Basic abc"},
    ).status_code == 401
    assert client.get(
        f"/api/cobrowser/restore-authority?conversation_id={cid}",
        headers={"Authorization": "Bearer non-existent-token"},
    ).status_code == 403

    # Missing/blank conversation_id -> 400.
    assert client.get("/api/cobrowser/restore-authority", headers=headers_a).status_code == 400
    assert client.get("/api/cobrowser/restore-authority?conversation_id=%20%20", headers=headers_a).status_code == 400

    # Different authenticated user querying the same conversation_id cannot see User A's tabs/windows.
    _uid_b, _tok_b, headers_b = _seed_auth_user(backing)
    resp_b = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers_b)
    assert resp_b.status_code == 200
    assert resp_b.json() == {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": [],
        "windows": [],
    }

    # User A still sees their own tabs/windows.
    resp_a = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers_a)
    assert resp_a.status_code == 200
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

    # 1. Create shared tab + v1 window and verify legacy endpoints keep exact response shapes.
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

    # 2. close_window must NOT SREM when GET times out!
    spy_close = _SpyFaultRedis(
        backing,
        fail_get={cobrowser_store._win_key(uid, wid): redis.exceptions.TimeoutError("close GET timeout")},
    )
    close_res = cobrowser_store.close_window(spy_close, uid, cid, wid)
    assert close_res["ok"] is False
    assert spy_close.writes == []
    assert backing.sismember(cobrowser_store._conv_key(uid, cid), wid)

    # 3. Genuine close on another device -> restore-authority reflects verified empty state.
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

    # 4. Concurrent delete between SMEMBERS and GET (genuine nil during restore-authority):
    #    returns 200 without 503 and without SREM.
    t_race, _ = cobrowser_store.create_shared_tab(backing, uid, cid, "dev-a", "https://example.invalid/race", "m-race")
    assert t_race
    race_tab_key = cobrowser_store._shared_tab_key(uid, t_race["shared_tab_id"])
    deleted_once = {"done": False}

    def _delete_during_read(key: str) -> None:
        if key == race_tab_key and not deleted_once["done"]:
            deleted_once["done"] = True
            backing.delete(race_tab_key)

    spy_race = _SpyFaultRedis(backing, on_get=_delete_during_read)
    monkeypatch.setattr(server, "redis_client_user", spy_race)
    ra_race = client.get(f"/api/cobrowser/restore-authority?conversation_id={cid}", headers=headers)
    assert ra_race.status_code == 200
    assert ra_race.json() == {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": [],
        "windows": [],
    }
    assert spy_race.writes == []
    # Index member still untouched by read-only restore-authority.
    assert backing.sismember(cobrowser_store._shared_conv_key(uid, cid), t_race["shared_tab_id"])

    # Legacy GET /api/cobrowser/shared_tabs cleans up the confirmed-nil dangling member cleanly.
    monkeypatch.setattr(server, "redis_client_user", backing)
    st_clean = client.get(f"/api/cobrowser/shared_tabs?conversation_id={cid}", headers=headers)
    assert st_clean.status_code == 200
    assert st_clean.json()["shared_tabs"] == []
    assert not backing.sismember(cobrowser_store._shared_conv_key(uid, cid), t_race["shared_tab_id"])
