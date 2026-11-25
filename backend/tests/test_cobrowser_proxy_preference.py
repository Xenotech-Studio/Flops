"""Tests for cobrowser_proxy_preference persistence, API, sharing, revocation, and security invariants."""
from __future__ import annotations

import hashlib
import sqlite3
import threading
import pytest
from typing import Any, Dict, List, Tuple

from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra import sqlite as infra_sqlite
from infra.device_attribution import DeviceAttributionMiddleware
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.cobrowser_proxy_system import data, router
from subsystems.inbox_system import emitters


@pytest.fixture(autouse=True)
def isolated_connection_state(monkeypatch):
    # These tests switch SQLite files. Do not close or replace the suite's
    # original thread-local connection: later DAO schema guards refer to it.
    monkeypatch.setattr(infra_sqlite, "DB_PATH", infra_sqlite.DB_PATH)
    monkeypatch.setattr(infra_sqlite, "_local", threading.local())
    monkeypatch.setattr(emitters, "cobrowser_proxy_preference_emitter",
                        emitters.cobrowser_proxy_preference_emitter)
    yield
    connection = getattr(infra_sqlite._local, "conn", None)
    if connection is not None:
        connection.close()


def _make_client(tmp_path: Any) -> Tuple[TestClient, List[Tuple[str, Dict[str, Any]]], Dict[str, str]]:
    infra_sqlite.DB_PATH = tmp_path / "cobrowser_proxy_pref.sqlite"
    if hasattr(infra_sqlite._local, "conn"):  # type: ignore[attr-defined]
        try:
            infra_sqlite._local.conn.close()  # type: ignore[attr-defined]
        except Exception:
            pass
        delattr(infra_sqlite._local, "conn")

    data.init_schema()

    events: List[Tuple[str, Dict[str, Any]]] = []

    async def _capture(user_id: str, payload: Dict[str, Any]) -> None:
        events.append((user_id, dict(payload)))

    emitters.cobrowser_proxy_preference_emitter = _capture

    app = FastAPI()
    app.add_middleware(DeviceAttributionMiddleware, audit_path=str(tmp_path / "device-audit.jsonl"))
    app.include_router(router)

    current = {"user_id": "owner_u1"}
    app.dependency_overrides[get_current_user_id] = lambda: current["user_id"]
    return TestClient(app), events, current


def test_template_defaults_and_owner_immutable(tmp_path: Any) -> None:
    client, events, current = _make_client(tmp_path)

    # Create with default template
    resp = client.post(
        "/api/cobrowser/proxy-preferences",
        json={"name": "默认模板"},
        headers={"X-Flops-Device-Id": "dev-mac-1"},
    )
    assert resp.status_code == 200, resp.text
    pref = resp.json()["preference"]
    assert pref["owner_user_id"] == "owner_u1"
    assert pref["name"] == "默认模板"
    assert len(pref["sources"]) == 1
    src = pref["sources"][0]
    assert src["name"] == "proxy"
    assert src["address"] == "http://127.0.0.1:7890"
    assert src["protocol"] == "http"
    assert src["host"] == "127.0.0.1"
    assert src["port"] == 7890
    assert pref["default_route"] == src["id"]
    assert pref["rules"] == []
    assert pref["updated_by_device"] == "dev-mac-1"
    assert "mode" not in pref
    assert events[-1][0] == "owner_u1"
    assert events[-1][1]["reason"] == "preference_created"

    # Reject runtime mode in create/update
    bad_mode = client.post("/api/cobrowser/proxy-preferences", json={"name": "bad", "mode": "auto"})
    assert bad_mode.status_code == 422

    # Reject owner_user_id spoofing on create/update
    spoof_create = client.post(
        "/api/cobrowser/proxy-preferences",
        json={"name": "spoof", "owner_user_id": "other_user"},
    )
    assert spoof_create.status_code == 403

    spoof_update = client.put(
        f"/api/cobrowser/proxy-preferences/{pref['id']}",
        json={
            "name": "renamed",
            "owner_user_id": "other_user",
            "sources": pref["sources"],
            "default_route": pref["default_route"],
            "rules": [],
        },
    )
    assert spoof_update.status_code == 403

    # Enforce owner_user_id immutability at SQLite trigger level too
    conn = infra_sqlite.get_conn()
    try:
        conn.execute(
            "UPDATE cobrowser_proxy_preference SET owner_user_id = 'attacker' WHERE id = ?",
            (pref["id"],),
        )
        assert False, "SQLite trigger should reject owner_user_id mutation"
    except sqlite3.IntegrityError as exc:
        assert "owner_user_id is immutable" in str(exc)

    # Confirm owner_user_id unchanged
    assert current["user_id"] == "owner_u1"
    got = client.get(f"/api/cobrowser/proxy-preferences/{pref['id']}").json()["preference"]
    assert got["owner_user_id"] == "owner_u1"


def test_multiple_sources_rename_preserves_references_and_rejects_unsafe_addresses(tmp_path: Any) -> None:
    client, _events, _current = _make_client(tmp_path)

    # Reject credentials in URL or source fields, unsupported protocols, queries, paths, whitespace
    unsafe_sources = [
        {"name": "cred1", "address": "http://user:pass@127.0.0.1:7890"},
        {"name": "cred2", "protocol": "http", "host": "127.0.0.1", "port": 7890, "auth": {"username": "a", "password": "b"}},
        {"name": "badproto", "address": "https://127.0.0.1:7890"},
        {"name": "socks4", "address": "socks4://127.0.0.1:1080"},
        {"name": "noport", "address": "http://127.0.0.1"},
        {"name": "query", "address": "http://127.0.0.1:7890?a=1"},
        {"name": "path", "address": "http://127.0.0.1:7890/pac"},
        {"name": "inject", "protocol": "http", "host": "127.0.0.1; DIRECT", "port": 7890},
    ]
    for bad in unsafe_sources:
        r = client.post(
            "/api/cobrowser/proxy-preferences",
            json={"name": "unsafe", "sources": [bad], "default_route": "direct", "rules": []},
        )
        assert r.status_code == 422, f"Expected 422 for {bad}, got {r.status_code}: {r.text}"

    # Create valid multi-source scheme
    created = client.post(
        "/api/cobrowser/proxy-preferences",
        json={
            "name": "双线分流",
            "sources": [
                {"id": "src_a", "name": "proxy-a", "address": "http://127.0.0.1:7891"},
                {"id": "src_b", "name": "proxy-b", "address": "socks5://127.0.0.1:7892"},
            ],
            "default_route": "direct",
            "rules": [
                {"type": "host", "pattern": "*.alpha.test", "target": "src_a"},
                {"type": "host", "pattern": "*.beta.test", "target": "src_b"},
                {"type": "host", "pattern": "*.local.test", "target": "direct"},
            ],
        },
    )
    assert created.status_code == 200, created.text
    pref = created.json()["preference"]
    assert pref["default_route"] == "direct"

    # Rename both sources while keeping stable IDs
    renamed = client.put(
        f"/api/cobrowser/proxy-preferences/{pref['id']}",
        json={
            "name": "双线分流-改名后",
            "sources": [
                {"id": "src_a", "name": "线路甲", "address": "http://127.0.0.1:7891"},
                {"id": "src_b", "name": "线路乙", "address": "socks5://127.0.0.1:7892"},
            ],
            "default_route": "src_a",
            "rules": pref["rules"],
        },
    )
    assert renamed.status_code == 200, renamed.text
    updated = renamed.json()["preference"]
    assert updated["revision"] == 2
    assert updated["default_route"] == "src_a"
    assert [s["name"] for s in updated["sources"]] == ["线路甲", "线路乙"]
    assert [r["target"] for r in updated["rules"]] == ["src_a", "src_b", "direct"]

    # Deleting a referenced source fails validation
    dangling = client.put(
        f"/api/cobrowser/proxy-preferences/{pref['id']}",
        json={
            "name": "dangling",
            "sources": [{"id": "src_a", "name": "线路甲", "address": "http://127.0.0.1:7891"}],
            "default_route": "src_a",
            "rules": updated["rules"],
        },
    )
    assert dangling.status_code == 422


def test_sharing_multiple_tokens_independent_revocation_and_permissions(tmp_path: Any) -> None:
    client, events, current = _make_client(tmp_path)

    # Owner creates scheme & activates it WITHOUT a share token
    pref = client.post("/api/cobrowser/proxy-preferences", json={"name": "团队方案"}).json()["preference"]
    pid = pref["id"]
    act_owner = client.put("/api/cobrowser/proxy-preferences/active", json={"preference_id": pid})
    assert act_owner.status_code == 200
    assert act_owner.json()["active"]["status"] == "active"
    assert act_owner.json()["active"]["is_owner"] is True
    assert act_owner.json()["active"]["share_token_id"] is None

    # Owner issues two independent high-entropy share tokens
    t1_resp = client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens", json={"label": "给用户B"}).json()
    t2_resp = client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens", json={"label": "给用户C"}).json()
    t1_id, t1_raw = t1_resp["token"]["id"], t1_resp["share_token"]
    t2_id, t2_raw = t2_resp["token"]["id"], t2_resp["share_token"]
    assert len(t1_raw) >= 40 and t1_raw != t2_raw

    # DB stores ONLY SHA-256 hash, never plaintext token
    conn = infra_sqlite.get_conn()
    rows = conn.execute("SELECT id, token_hash FROM cobrowser_proxy_preference_token WHERE preference_id = ?", (pid,)).fetchall()
    hashes = {str(r["id"]): str(r["token_hash"]) for r in rows}
    assert hashes[t1_id] == hashlib.sha256(t1_raw.encode("utf-8")).hexdigest()
    assert hashes[t2_id] == hashlib.sha256(t2_raw.encode("utf-8")).hexdigest()
    assert t1_raw not in str(list(hashes.values()))

    # Token listing never echoes raw token or hash
    listed = client.get(f"/api/cobrowser/proxy-preferences/{pid}/tokens").json()["tokens"]
    assert len(listed) == 2
    for item in listed:
        assert "token_hash" not in item
        assert "share_token" not in item

    # User B without token cannot read/preview/activate
    current["user_id"] = "user_b"
    assert client.get(f"/api/cobrowser/proxy-preferences/{pid}").status_code == 403
    assert client.post("/api/cobrowser/proxy-preferences/share/preview", json={"preference_id": pid, "share_token": "wrong"}).status_code == 403
    assert client.put("/api/cobrowser/proxy-preferences/active", json={"preference_id": pid}).status_code == 403

    # User B previews & activates using T1
    prev_b = client.post("/api/cobrowser/proxy-preferences/share/preview", json={"preference_id": pid, "share_token": t1_raw})
    assert prev_b.status_code == 200
    assert prev_b.json()["preference"]["readonly"] is True
    assert "后续更新" in prev_b.json()["notice"]

    act_b = client.put("/api/cobrowser/proxy-preferences/active", json={"preference_id": pid, "share_token": t1_raw})
    assert act_b.status_code == 200
    assert act_b.json()["active"]["status"] == "active"
    assert act_b.json()["active"]["share_token_id"] == t1_id
    assert act_b.json()["active"]["readonly"] is True

    # User B CANNOT modify, delete, re-share, list tokens, or revoke tokens!
    assert client.put(
        f"/api/cobrowser/proxy-preferences/{pid}",
        json={"name": "hacked", "sources": pref["sources"], "default_route": "direct", "rules": []},
    ).status_code == 403
    assert client.delete(f"/api/cobrowser/proxy-preferences/{pid}").status_code == 403
    assert client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens", json={"label": "reshare"}).status_code == 403
    assert client.get(f"/api/cobrowser/proxy-preferences/{pid}/tokens").status_code == 403
    assert client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens/{t1_id}/revoke").status_code == 403

    # User C activates using T2
    current["user_id"] = "user_c"
    act_c = client.put("/api/cobrowser/proxy-preferences/active", json={"preference_id": pid, "share_token": t2_raw})
    assert act_c.status_code == 200
    assert act_c.json()["active"]["share_token_id"] == t2_id

    # Owner updates scheme -> notifies owner, user_b, user_c; live read reflects update
    events.clear()
    current["user_id"] = "owner_u1"
    upd = client.put(
        f"/api/cobrowser/proxy-preferences/{pid}",
        json={
            "name": "团队方案 v2",
            "sources": pref["sources"],
            "default_route": "direct",
            "rules": [{"type": "host", "pattern": "*.corp.test", "target": pref["sources"][0]["id"]}],
        },
    )
    assert upd.status_code == 200
    notified_users = {uid for uid, _ in events}
    assert notified_users == {"owner_u1", "user_b", "user_c"}

    current["user_id"] = "user_b"
    state_b = client.get("/api/cobrowser/proxy-preferences").json()
    assert state_b["owned"] == []
    assert state_b["active"]["preference"]["name"] == "团队方案 v2"
    assert state_b["active"]["preference"]["revision"] == 2

    # Owner revokes ONLY T1 -> user_b loses authorization immediately (preference=None, status=revoked), user_c unaffected!
    events.clear()
    current["user_id"] = "owner_u1"
    rev = client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens/{t1_id}/revoke")
    assert rev.status_code == 200
    assert {uid for uid, _ in events} == {"owner_u1", "user_b"}

    current["user_id"] = "user_b"
    revoked_b = client.get("/api/cobrowser/proxy-preferences").json()["active"]
    assert revoked_b["status"] == "revoked"
    assert revoked_b["reason"] == "token_revoked"
    assert revoked_b["preference"] is None
    assert revoked_b["share_token_id"] == t1_id
    # Re-previewing with revoked T1 fails
    assert client.post("/api/cobrowser/proxy-preferences/share/preview", json={"preference_id": pid, "share_token": t1_raw}).status_code == 403

    # User C (on T2) STILL works normally!
    current["user_id"] = "user_c"
    state_c = client.get("/api/cobrowser/proxy-preferences").json()["active"]
    assert state_c["status"] == "active"
    assert state_c["preference"]["name"] == "团队方案 v2"

    # Subsequent owner updates do NOT notify revoked user_b!
    events.clear()
    current["user_id"] = "owner_u1"
    upd2 = client.put(
        f"/api/cobrowser/proxy-preferences/{pid}",
        json={
            "name": "团队方案 v3",
            "sources": pref["sources"],
            "default_route": "direct",
            "rules": [],
        },
    )
    assert upd2.status_code == 200
    assert {uid for uid, _ in events} == {"owner_u1", "user_c"}

    # Revoking T2 revokes user_c as well
    rev2 = client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens/{t2_id}/revoke")
    assert rev2.status_code == 200
    current["user_id"] = "user_c"
    assert client.get("/api/cobrowser/proxy-preferences").json()["active"]["status"] == "revoked"
    assert client.get("/api/cobrowser/proxy-preferences").json()["active"]["preference"] is None

    # Audit log never contains raw share tokens
    audit_text = (tmp_path / "device-audit.jsonl").read_text(encoding="utf-8")
    assert t1_raw not in audit_text
    assert t2_raw not in audit_text


def test_shared_proxy_address_change_requires_recipient_consent(tmp_path: Any) -> None:
    client, events, current = _make_client(tmp_path)

    # Owner creates scheme with proxy A (port 7891)
    pref = client.post(
        "/api/cobrowser/proxy-preferences",
        json={
            "name": "共享分流",
            "sources": [{"id": "src_a", "name": "proxy-a", "address": "http://127.0.0.1:7891"}],
            "default_route": "src_a",
            "rules": [{"type": "host", "pattern": "*.a.test", "target": "src_a"}],
        },
    ).json()["preference"]
    pid = pref["id"]
    tok_raw = client.post(f"/api/cobrowser/proxy-preferences/{pid}/tokens", json={"label": "for B"}).json()["share_token"]

    # User B previews -> gets approved_addresses
    current["user_id"] = "user_b"
    preview = client.post("/api/cobrowser/proxy-preferences/share/preview", json={"preference_id": pid, "share_token": tok_raw}).json()
    assert preview["approved_addresses"] == ["http://127.0.0.1:7891"]

    # TOCTOU check: if owner changes proxy address between preview and activate, activate rejects with 409!
    current["user_id"] = "owner_u1"
    client.put(
        f"/api/cobrowser/proxy-preferences/{pid}",
        json={
            "name": "共享分流",
            "sources": [{"id": "src_a", "name": "proxy-a", "address": "http://127.0.0.1:7899"}],
            "default_route": "src_a",
            "rules": [{"type": "host", "pattern": "*.a.test", "target": "src_a"}],
        },
    )
    current["user_id"] = "user_b"
    stale_act = client.put(
        "/api/cobrowser/proxy-preferences/active",
        json={"preference_id": pid, "share_token": tok_raw, "approved_addresses": preview["approved_addresses"]},
    )
    assert stale_act.status_code == 409

    # User B re-previews and explicitly activates with current address 7899
    preview2 = client.post("/api/cobrowser/proxy-preferences/share/preview", json={"preference_id": pid, "share_token": tok_raw}).json()
    assert preview2["approved_addresses"] == ["http://127.0.0.1:7899"]
    act = client.put(
        "/api/cobrowser/proxy-preferences/active",
        json={"preference_id": pid, "share_token": tok_raw, "approved_addresses": preview2["approved_addresses"]},
    )
    assert act.status_code == 200
    assert act.json()["active"]["status"] == "active"

    # Owner renames source & updates rules while keeping SAME address 7899 -> stays active (no approval block)!
    current["user_id"] = "owner_u1"
    client.put(
        f"/api/cobrowser/proxy-preferences/{pid}",
        json={
            "name": "共享分流",
            "sources": [{"id": "src_a", "name": "已改名", "address": "http://127.0.0.1:7899"}],
            "default_route": "direct",
            "rules": [{"type": "host", "pattern": "*.b.test", "target": "src_a"}],
        },
    )
    current["user_id"] = "user_b"
    st_same_addr = client.get("/api/cobrowser/proxy-preferences").json()["active"]
    assert st_same_addr["status"] == "active"
    assert st_same_addr["preference"]["sources"][0]["name"] == "已改名"

    # Owner changes actual proxy address to 9999 -> User B enters approval_required!
    events.clear()
    current["user_id"] = "owner_u1"
    client.put(
        f"/api/cobrowser/proxy-preferences/{pid}",
        json={
            "name": "共享分流",
            "sources": [{"id": "src_a", "name": "已改名", "address": "http://127.0.0.1:9999"}],
            "default_route": "src_a",
            "rules": [{"type": "host", "pattern": "*.b.test", "target": "src_a"}],
        },
    )
    assert any(uid == "user_b" for uid, _ in events)
    current["user_id"] = "user_b"
    st_changed = client.get("/api/cobrowser/proxy-preferences").json()["active"]
    assert st_changed["status"] == "approval_required"
    assert st_changed["reason"] == "proxy_address_changed"
    assert st_changed["approved_addresses"] == ["http://127.0.0.1:7899"]
    assert st_changed["unapproved_addresses"] == ["http://127.0.0.1:9999"]

    # Approving stale address fails 409; approving current address 9999 restores active!
    assert client.post("/api/cobrowser/proxy-preferences/active/approve", json={"approved_addresses": ["http://127.0.0.1:7899"]}).status_code == 409
    approved_resp = client.post("/api/cobrowser/proxy-preferences/active/approve", json={"approved_addresses": ["http://127.0.0.1:9999"]})
    assert approved_resp.status_code == 200
    assert approved_resp.json()["active"]["status"] == "active"
    assert approved_resp.json()["active"]["approved_addresses"] == ["http://127.0.0.1:9999"]


def test_auto_initialize_first_owned_or_empty_and_non_first_guards(tmp_path: Any) -> None:
    import time as _time

    client, events, current = _make_client(tmp_path)

    # 1. Virgin account with 0 schemes -> auto-initialize creates & activates 1 empty direct scheme
    current["user_id"] = "virgin_empty"
    st0 = client.get("/api/cobrowser/proxy-preferences").json()
    assert st0["active"]["status"] == "none"
    assert st0["active"]["has_selection"] is False

    events.clear()
    init1 = client.post("/api/cobrowser/proxy-preferences/auto-initialize", headers={"X-Flops-Device-Id": "dev-1"}).json()
    assert init1["initialized_now"] is True
    assert init1["created"] is True
    assert len(init1["owned"]) == 1
    empty_pref = init1["active"]["preference"]
    assert init1["active"]["status"] == "active"
    assert init1["active"]["has_selection"] is True
    assert empty_pref["sources"] == []
    assert empty_pref["rules"] == []
    assert empty_pref["default_route"] == "direct"
    assert any(uid == "virgin_empty" and ev.get("reason") == "auto_initialized" for uid, ev in events)

    # Calling auto-initialize again is a no-op
    init2 = client.post("/api/cobrowser/proxy-preferences/auto-initialize").json()
    assert init2["initialized_now"] is False
    assert init2["created"] is False
    assert len(init2["owned"]) == 1
    assert init2["active"]["preference_id"] == empty_pref["id"]

    # Manual create STILL uses template (proxy -> http://127.0.0.1:7890)
    manual_tpl = client.post("/api/cobrowser/proxy-preferences", json={"name": "手动模板"}).json()["preference"]
    assert len(manual_tpl["sources"]) == 1
    assert manual_tpl["sources"][0]["name"] == "proxy"
    assert manual_tpl["sources"][0]["address"] == "http://127.0.0.1:7890"
    assert manual_tpl["default_route"] == manual_tpl["sources"][0]["id"]

    # 2. Explicit deactivation is NOT treated as first time
    deact = client.delete("/api/cobrowser/proxy-preferences/active").json()
    assert deact["active"]["status"] == "none"
    assert deact["active"]["has_selection"] is True
    after_deact = client.post("/api/cobrowser/proxy-preferences/auto-initialize").json()
    assert after_deact["initialized_now"] is False
    assert after_deact["active"]["status"] == "none"
    assert after_deact["active"]["has_selection"] is True

    # 3. Virgin account with 2 existing owned schemes -> auto-initialize picks first in owned list (no empty created)
    current["user_id"] = "virgin_with_owned"
    p_old = client.post("/api/cobrowser/proxy-preferences", json={"name": "旧方案"}).json()["preference"]
    _time.sleep(0.01)
    p_first = client.post("/api/cobrowser/proxy-preferences", json={"name": "最新第一套"}).json()["preference"]
    before_list = client.get("/api/cobrowser/proxy-preferences").json()
    assert before_list["owned"][0]["id"] == p_first["id"]
    assert before_list["active"]["has_selection"] is False

    init_owned = client.post("/api/cobrowser/proxy-preferences/auto-initialize").json()
    assert init_owned["initialized_now"] is True
    assert init_owned["created"] is False
    assert len(init_owned["owned"]) == 2
    assert init_owned["active"]["preference_id"] == p_first["id"]

    # 4. Owner deleting own active scheme is NOT treated as first time
    assert client.delete(f"/api/cobrowser/proxy-preferences/{p_first['id']}").status_code == 200
    after_del_state = client.get("/api/cobrowser/proxy-preferences").json()
    assert after_del_state["active"]["status"] == "none"
    assert after_del_state["active"]["has_selection"] is True
    after_del_init = client.post("/api/cobrowser/proxy-preferences/auto-initialize").json()
    assert after_del_init["initialized_now"] is False
    assert after_del_init["active"]["status"] == "none"
    assert len(after_del_init["owned"]) == 1
    assert after_del_init["owned"][0]["id"] == p_old["id"]

    # 5. Revoked / approval_required / deleted shared activations are NOT treated as first time
    tok = client.post(f"/api/cobrowser/proxy-preferences/{p_old['id']}/tokens", json={"label": "share"}).json()
    current["user_id"] = "shared_u"
    client.put("/api/cobrowser/proxy-preferences/active", json={"preference_id": p_old["id"], "share_token": tok["share_token"]})
    current["user_id"] = "virgin_with_owned"
    client.post(f"/api/cobrowser/proxy-preferences/{p_old['id']}/tokens/{tok['token']['id']}/revoke")
    current["user_id"] = "shared_u"
    rev_init = client.post("/api/cobrowser/proxy-preferences/auto-initialize").json()
    assert rev_init["initialized_now"] is False
    assert rev_init["active"]["status"] == "revoked"
    assert rev_init["owned"] == []


def test_auto_initialize_concurrent_threads_no_duplicates(tmp_path: Any) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from subsystems.cobrowser_proxy_system import service as proxy_service

    _make_client(tmp_path)

    def _worker(idx: int) -> Tuple[str | None, bool, str | None, int]:
        st, act_id, created = proxy_service.auto_initialize_preference(
            "acct_concurrent_race", device_id=f"dev-{idx}"
        )
        return act_id, created, st["active"]["preference_id"], len(st["owned"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(8)))

    initialized_hits = [r for r in results if r[0] is not None]
    created_hits = [r for r in results if r[1] is True]
    assert len(initialized_hits) == 1, f"Expected exactly 1 initializer, got {results}"
    assert len(created_hits) == 1, f"Expected exactly 1 created empty scheme, got {results}"
    active_ids = {r[2] for r in results}
    assert len(active_ids) == 1 and None not in active_ids
    final_state = proxy_service.get_user_state("acct_concurrent_race")
    assert len(final_state["owned"]) == 1
    assert final_state["owned"][0]["sources"] == []
    assert final_state["owned"][0]["rules"] == []
    assert final_state["owned"][0]["default_route"] == "direct"
    assert final_state["active"]["preference_id"] == final_state["owned"][0]["id"]
