"""Tests for per-user personal aliases (notes) on shared executor devices.

Covers:
- Grantee editing and clearing personal alias (online & offline shared devices)
- Fallback to owner's device name when unset / cleared / owner renames device
- Strict per-(user, device) isolation across multiple grantees & multiple devices
- UI API (`GET/PATCH /api/local_executor/devices`), agent runtime prompt, routing,
  tool result / conversation augmentation, bg_tasks, and coding_sessions consistency
- Unchanged real device identity (`device_id`, `raw_device_id`, `owner_user_id`),
  capabilities (`executor.browser*` blocked), `grant_version`, and owner's Redis record
- Authorization checks (ungranted 403, self-shared 403, raw owner id 404, re-share 403)
- Share revocation cleanup & re-grant clean state
- Backwards compatibility for owned-device rename rules
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(_BACKEND_DIR)
for _p in (_REPO_ROOT, _BACKEND_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent.llm_system.prompts import format_runtime_context  # noqa: E402
from agent.tools import executor_routing as _xroute  # noqa: E402
from agent.tools import executor_sharing as _xshare  # noqa: E402
from agent.tools.executor_directory import DEVICE_NAME_MAX_LEN, load_owned_device  # noqa: E402
from infra import redis_clients  # noqa: E402


def _register_device(
    owner_uid: str,
    device_id: str,
    device_name: str,
    *,
    online: bool = True,
    workspace_root: str = "/Users/owner/work",
    capabilities: List[str] | None = None,
) -> None:
    r = redis_clients.redis_client_user
    assert r is not None
    caps = capabilities if capabilities is not None else [
        "executor.command.exec",
        "executor.files.read",
        "executor.claude.agent",
        "executor.browser.open",
    ]
    rec: Dict[str, Any] = {
        "user_id": owner_uid,
        "device_id": device_id,
        "device_name": device_name,
        "workspace_root": workspace_root,
        "capabilities": caps,
        "status": "online" if online else "offline",
        "ws_connected": online,
        "online": online,
        "last_heartbeat_at": "2026-12-16T02:00:00Z",
        "updated_at": "2026-12-16T02:00:00Z",
        "registered_at": "2026-12-16T02:00:00Z",
    }
    r.sadd(f"local_executors:{owner_uid}", device_id)
    r.set(f"local_executor:{owner_uid}:{device_id}", json.dumps(rec, ensure_ascii=False))


@pytest.fixture()
def alias_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    import redis as _redis
    import server
    from subsystems.user_system import user_apis as _uapis

    r_bytes = _redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server.app.state.redis_user = r_bytes
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _r: None)
    server.startup_event()

    r = redis_clients.redis_client_user
    assert r is not None

    suffix = uuid.uuid4().hex[:8]
    uid_owner = f"u_alias_owner_{suffix}"
    uid_a = f"u_alias_a_{suffix}"
    uid_b = f"u_alias_b_{suffix}"
    uid_outsider = f"u_alias_outsider_{suffix}"
    for uid in (uid_owner, uid_a, uid_b, uid_outsider):
        r.set(f"user:{uid}", json.dumps({"user_id": uid}))

    active_uid = [uid_owner]

    async def _override_user() -> str:
        return active_uid[0]

    prev_override = server.app.dependency_overrides.get(server.get_current_user_id)
    server.app.dependency_overrides[server.get_current_user_id] = _override_user

    ws_rename_calls: List[Dict[str, Any]] = []

    async def _spy_ws_rename(uid: str, did: str, new_name: str) -> Dict[str, Any]:
        ws_rename_calls.append({"user_id": uid, "device_id": did, "device_name": new_name})
        return {"ok": True, "device_name": new_name}

    monkeypatch.setattr(server, "_executor_ws_send_set_device_name_and_wait_ack", _spy_ws_rename)

    yield SimpleNamespace(
        server=server,
        redis=r,
        uid_owner=uid_owner,
        uid_a=uid_a,
        uid_b=uid_b,
        uid_outsider=uid_outsider,
        active_uid=active_uid,
        ws_rename_calls=ws_rename_calls,
    )

    if prev_override is None:
        server.app.dependency_overrides.pop(server.get_current_user_id, None)
    else:
        server.app.dependency_overrides[server.get_current_user_id] = prev_override


def test_shared_alias_edit_clear_fallback_and_isolation(alias_env: Any) -> None:
    async def _run() -> None:
        server = alias_env.server
        r = alias_env.redis
        owner = alias_env.uid_owner
        user_a = alias_env.uid_a
        user_b = alias_env.uid_b

        dev1 = f"dev_gpu_{uuid.uuid4().hex[:6]}"
        dev2 = f"dev_offline_{uuid.uuid4().hex[:6]}"
        _register_device(owner, dev1, "Owner-Mac-Studio", online=True)
        _register_device(owner, dev2, "Owner-Linux-Box", online=False)

        _xshare.grant(r, owner, dev1, user_a)
        _xshare.grant(r, owner, dev2, user_a)
        _xshare.grant(r, owner, dev1, user_b)
        _xshare.grant(r, owner, dev2, user_b)

        pub1 = _xshare.compose_shared_id(owner, dev1)
        pub2 = _xshare.compose_shared_id(owner, dev2)
        gv_a_before = _xshare.grant_version(r, owner, dev1, user_a)
        assert gv_a_before is not None

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) Before any alias is set, Grantee A falls back to owner's device name
            alias_env.active_uid[0] = user_a
            res = await client.get("/api/local_executor/devices")
            assert res.status_code == 200
            by_id = {d["device_id"]: d for d in res.json()["devices"]}
            assert by_id[pub1]["device_name"] == "Owner-Mac-Studio"
            assert by_id[pub1]["owner_device_name"] == "Owner-Mac-Studio"
            assert by_id[pub1]["personal_device_name"] == ""
            assert by_id[pub1]["raw_device_id"] == dev1
            assert by_id[pub1]["owner_user_id"] == owner
            assert "executor.browser.open" not in by_id[pub1]["capabilities"]

            # 2) Grantee A edits personal alias on BOTH online dev1 and offline dev2
            patch1 = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": "  我的GPU主卡  "},
            )
            assert patch1.status_code == 200, patch1.text
            assert patch1.json() == {
                "ok": True,
                "device_id": pub1,
                "device_name": "我的GPU主卡",
                "personal_device_name": "我的GPU主卡",
                "owner_device_name": "Owner-Mac-Studio",
                "shared": True,
            }

            patch2 = await client.patch(
                f"/api/local_executor/devices/{pub2}",
                json={"device_name": "离线备份机"},
            )
            assert patch2.status_code == 200, patch2.text
            assert patch2.json()["device_name"] == "离线备份机"
            assert patch2.json()["personal_device_name"] == "离线备份机"
            assert patch2.json()["owner_device_name"] == "Owner-Linux-Box"

            # Must NEVER invoke executor WS rename or touch owner's Redis record or grant_version
            assert alias_env.ws_rename_calls == []
            owner_rec1 = load_owned_device(r, owner, dev1)
            assert owner_rec1 is not None and owner_rec1["device_name"] == "Owner-Mac-Studio"
            assert _xshare.grant_version(r, owner, dev1, user_a) == gv_a_before

            # 3) Multi-user isolation: Grantee B sets a different alias on dev1 and leaves dev2 unset
            alias_env.active_uid[0] = user_b
            b_list_before = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert b_list_before[pub1]["device_name"] == "Owner-Mac-Studio"
            assert b_list_before[pub2]["device_name"] == "Owner-Linux-Box"

            patch_b = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": "B的构建机"},
            )
            assert patch_b.status_code == 200
            assert patch_b.json()["device_name"] == "B的构建机"

            # Owner still sees original names
            alias_env.active_uid[0] = owner
            owner_list = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert owner_list[dev1]["device_name"] == "Owner-Mac-Studio"
            assert owner_list[dev2]["device_name"] == "Owner-Linux-Box"

            # Owner renames dev1 (real owned rename via WS ack)
            owner_rename = await client.patch(
                f"/api/local_executor/devices/{dev1}",
                json={"device_name": "Owner-Studio-M4"},
            )
            assert owner_rename.status_code == 200
            assert len(alias_env.ws_rename_calls) == 1

            # Grantee A still sees their personal alias while owner_device_name reflects owner's new name
            alias_env.active_uid[0] = user_a
            a_list = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert a_list[pub1]["device_name"] == "我的GPU主卡"
            assert a_list[pub1]["personal_device_name"] == "我的GPU主卡"
            assert a_list[pub1]["owner_device_name"] == "Owner-Studio-M4"
            assert a_list[pub2]["device_name"] == "离线备份机"

            # 4) Grantee A clears alias with empty string -> falls back to owner's updated name
            clear1 = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": ""},
            )
            assert clear1.status_code == 200, clear1.text
            assert clear1.json() == {
                "ok": True,
                "device_id": pub1,
                "device_name": "Owner-Studio-M4",
                "personal_device_name": "",
                "owner_device_name": "Owner-Studio-M4",
                "shared": True,
            }

            # Grantee A clears dev2 with whitespace / None -> falls back to Owner-Linux-Box
            clear2 = await client.patch(
                f"/api/local_executor/devices/{pub2}",
                json={"device_name": "   "},
            )
            assert clear2.status_code == 200
            assert clear2.json()["device_name"] == "Owner-Linux-Box"
            assert clear2.json()["personal_device_name"] == ""

            # Grantee B's alias on dev1 is completely unaffected by Grantee A clearing!
            alias_env.active_uid[0] = user_b
            b_list_after = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert b_list_after[pub1]["device_name"] == "B的构建机"
            assert b_list_after[pub1]["owner_device_name"] == "Owner-Studio-M4"

            # Validation: > 128 chars rejected with 400
            too_long = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": "x" * (DEVICE_NAME_MAX_LEN + 1)},
            )
            assert too_long.status_code == 400

            # Owned device backwards compatibility: empty name -> 400, offline -> 409
            alias_env.active_uid[0] = owner
            owned_empty = await client.patch(
                f"/api/local_executor/devices/{dev1}",
                json={"device_name": "   "},
            )
            assert owned_empty.status_code == 400
            owned_offline = await client.patch(
                f"/api/local_executor/devices/{dev2}",
                json={"device_name": "TryOffline"},
            )
            assert owned_offline.status_code == 409

    asyncio.run(_run())


def test_shared_alias_ui_and_agent_consistency(alias_env: Any) -> None:
    async def _run() -> None:
        server = alias_env.server
        r = alias_env.redis
        owner = alias_env.uid_owner
        user_a = alias_env.uid_a
        user_b = alias_env.uid_b

        dev1 = f"dev_agent_{uuid.uuid4().hex[:6]}"
        _register_device(owner, dev1, "Owner-Original", online=True)
        _xshare.grant(r, owner, dev1, user_a)
        _xshare.grant(r, owner, dev1, user_b)
        pub1 = _xshare.compose_shared_id(owner, dev1)

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            alias_env.active_uid[0] = user_a
            res = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": "A的训练机"},
            )
            assert res.status_code == 200

            # 1) UI list API
            ui_devs = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert ui_devs[pub1]["device_name"] == "A的训练机"

            # 2) Agent runtime prompt sees the exact same alias
            online_a = _xroute._list_online_local_executors(user_a)
            prompt_a = format_runtime_context(
                {
                    "opened_tool_packages": ["/tools"],
                    "online_executors": online_a,
                    "session_default_device_id": pub1,
                }
            )
            assert f"A的训练机（{pub1}）" in prompt_a
            assert "Owner-Original" not in prompt_a

            # User B's agent prompt still sees Owner-Original (isolation)
            online_b = _xroute._list_online_local_executors(user_b)
            prompt_b = format_runtime_context(
                {
                    "opened_tool_packages": ["/tools"],
                    "online_executors": online_b,
                    "session_default_device_id": pub1,
                }
            )
            assert f"Owner-Original（{pub1}）" in prompt_b
            assert "A的训练机" not in prompt_b

            # 3) Executor routing resolves User A's personal alias to pub1, and NOT for User B
            resolved_a = _xroute._resolve_executor_id(user_a, "A的训练机")
            assert resolved_a["ok"] is True
            assert resolved_a["device_id"] == pub1
            resolved_b = _xroute._resolve_executor_id(user_b, "A的训练机")
            assert resolved_b["ok"] is False

            # 4) Display name helpers, conversation augmentation, and tool result augmentation
            assert server._executor_display_name(user_a, pub1) == "A的训练机"
            assert server._executor_display_name(user_b, pub1) == "Owner-Original"
            assert server._executor_display_names(user_a, [pub1]) == {pub1: "A的训练机"}
            assert server._executor_display_names(user_b, [pub1]) == {pub1: "Owner-Original"}

            conv_payload: Dict[str, Any] = {
                "session_default_device_id": pub1,
                "mentioned_devices": [{"device_id": pub1}],
            }
            server._augment_conversation_executor_names(conv_payload, user_a)
            assert conv_payload["executor_device_names"][pub1] == "A的训练机"
            assert conv_payload["mentioned_devices"][0]["device_name"] == "A的训练机"

            tool_res: Dict[str, Any] = {"success": True}
            server._augment_local_result_with_executor(tool_res, "local_exec_command", user_a, pub1)
            assert tool_res["device_id"] == pub1
            assert tool_res["device_name"] == "A的训练机"
            assert tool_res["executor_shared"] is True
            assert tool_res["executor_owner_user_id"] == owner

            # 5) coding_sessions & bg_tasks endpoints reflect the same alias
            cs_res = await client.get(
                f"/api/local_executor/{pub1}/coding_sessions",
                params={"agent_type": "claude"},
            )
            assert cs_res.status_code == 200
            assert cs_res.json()["device_name"] == "A的训练机"

            # Offline bg_tasks path returns device_name without requiring WS RPC
            _register_device(owner, dev1, "Owner-Original", online=False)
            bg_res = await client.get(f"/api/local_executor/{pub1}/bg_tasks")
            assert bg_res.status_code == 200
            assert bg_res.json()["device_name"] == "A的训练机"

            # 6) Clearing alias reverts both UI and agent prompt back to Owner-Original
            _register_device(owner, dev1, "Owner-Original", online=True)
            clr = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": None},
            )
            assert clr.status_code == 200
            assert clr.json()["device_name"] == "Owner-Original"
            prompt_a_after = format_runtime_context(
                {
                    "opened_tool_packages": ["/tools"],
                    "online_executors": _xroute._list_online_local_executors(user_a),
                    "session_default_device_id": pub1,
                }
            )
            assert f"Owner-Original（{pub1}）" in prompt_a_after
            assert "A的训练机" not in prompt_a_after

    asyncio.run(_run())


def test_shared_alias_authorization_and_revocation(alias_env: Any) -> None:
    async def _run() -> None:
        server = alias_env.server
        r = alias_env.redis
        owner = alias_env.uid_owner
        user_a = alias_env.uid_a
        user_b = alias_env.uid_b
        outsider = alias_env.uid_outsider

        dev1 = f"dev_auth_{uuid.uuid4().hex[:6]}"
        _register_device(owner, dev1, "Secure-Mac", online=True)
        _xshare.grant(r, owner, dev1, user_a)
        _xshare.grant(r, owner, dev1, user_b)
        pub1 = _xshare.compose_shared_id(owner, dev1)

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) Outsider without grant -> 403
            alias_env.active_uid[0] = outsider
            r_out = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": "偷改备注"},
            )
            assert r_out.status_code == 403

            # 2) Owner using composite shared ID on their own device -> 403
            alias_env.active_uid[0] = owner
            r_self = await client.patch(
                f"/api/local_executor/devices/{pub1}",
                json={"device_name": "主人误用组合ID"},
            )
            assert r_self.status_code == 403

            # 3) Grantee A using owner's raw device_id -> 404 (cannot rename owner's real device)
            alias_env.active_uid[0] = user_a
            r_raw = await client.patch(
                f"/api/local_executor/devices/{dev1}",
                json={"device_name": "尝试改主人真名"},
            )
            assert r_raw.status_code == 404

            # Grantee A sets personal alias, still cannot re-share -> 403
            assert (
                await client.patch(f"/api/local_executor/devices/{pub1}", json={"device_name": "A专属名"})
            ).status_code == 200
            r_reshare = await client.post(
                f"/api/local_executor/devices/{pub1}/shares",
                json={"user_id": outsider},
            )
            assert r_reshare.status_code == 403

            # Grantee B also sets personal alias
            alias_env.active_uid[0] = user_b
            assert (
                await client.patch(f"/api/local_executor/devices/{pub1}", json={"device_name": "B专属名"})
            ).status_code == 200

            # 4) Owner revokes Grantee A's share via HTTP endpoint
            alias_env.active_uid[0] = owner
            rev = await client.delete(f"/api/local_executor/devices/{dev1}/shares/{user_a}")
            assert rev.status_code == 200
            assert rev.json()["revoked"] is True

            # Grantee A's alias is cleaned up; Grantee A can no longer view, edit, or clear
            assert _xshare.get_shared_device_alias(r, user_a, owner, dev1) == ""
            alias_env.active_uid[0] = user_a
            assert pub1 not in {
                d["device_id"] for d in (await client.get("/api/local_executor/devices")).json()["devices"]
            }
            assert _xroute._list_online_local_executors(user_a) == []
            assert server._executor_display_name(user_a, pub1) == ""
            assert (
                await client.patch(f"/api/local_executor/devices/{pub1}", json={"device_name": "撤权后编辑"})
            ).status_code == 403
            assert (
                await client.patch(f"/api/local_executor/devices/{pub1}", json={"device_name": ""})
            ).status_code == 403

            # Grantee B's share and alias remain completely intact
            alias_env.active_uid[0] = user_b
            b_devs = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert b_devs[pub1]["device_name"] == "B专属名"

            # 5) Re-granting Grantee A starts cleanly with owner's device name (no stale alias)
            alias_env.active_uid[0] = owner
            regrant = await client.post(
                f"/api/local_executor/devices/{dev1}/shares",
                json={"user_id": user_a},
            )
            assert regrant.status_code == 200
            alias_env.active_uid[0] = user_a
            a_re = {d["device_id"]: d for d in (await client.get("/api/local_executor/devices")).json()["devices"]}
            assert a_re[pub1]["device_name"] == "Secure-Mac"
            assert a_re[pub1]["personal_device_name"] == ""
            assert a_re[pub1]["owner_device_name"] == "Secure-Mac"

    asyncio.run(_run())
