"""Tests for POST /api/cocoder/terminal/open_in_system_app routing, capabilities, and sharing."""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_BACKEND_ROOT = _REPO_ROOT / "backend"
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

import server as srv
from agent.tools import executor_sharing as _xshare
from agent.tools.tool_defs import (
    LOCAL_EXECUTOR_TOOLS,
    LOCAL_EXECUTOR_TOOLS_BY_DOMAIN,
    LOCAL_TOOL_CAPABILITY_REQUIREMENTS,
)
from infra import redis_clients


def _boot_sandbox_redis(monkeypatch: pytest.MonkeyPatch) -> Any:
    import redis as _redis
    from subsystems.user_system import user_apis as _uapis

    r_bytes = _redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    srv.app.state.redis_user = r_bytes
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(srv, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(srv, "_video_preview_recover_pending_on_boot", lambda _r: None)
    srv.startup_event()
    r = redis_clients.redis_client_user
    assert r is not None
    return r


def _register_device(r: Any, owner_uid: str, device_id: str, capabilities: List[str], name: str = "MacBook") -> None:
    r.sadd(f"local_executors:{owner_uid}", device_id)
    r.set(
        f"local_executor:{owner_uid}:{device_id}",
        json.dumps(
            {
                "user_id": owner_uid,
                "device_id": device_id,
                "device_name": name,
                "workspace_root": "/Users/owner/work",
                "status": "online",
                "ws_connected": True,
                "online": True,
                "capabilities": capabilities,
                "last_heartbeat_at": "2099-01-01T00:00:00Z",
                "updated_at": "2099-01-01T00:00:00Z",
                "registered_at": "2099-01-01T00:00:00Z",
            }
        ),
    )


def test_capability_registered_as_ui_only_and_not_blocked_on_shared_devices():
    assert LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get("local_terminal_open_in_system_app") == [
        "executor.terminal.system_app.v1"
    ]
    llm_tool_names = {
        str((t.get("function") or {}).get("name") or "")
        for t in LOCAL_EXECUTOR_TOOLS
        if isinstance(t, dict)
    }
    assert "local_terminal_open_in_system_app" not in llm_tool_names
    for domain_tools in LOCAL_EXECUTOR_TOOLS_BY_DOMAIN.values():
        assert "local_terminal_open_in_system_app" not in domain_tools

    # Existing shared-device authorization remains owner-equivalent (do not strip system_app capability).
    assert "executor.terminal.system_app" not in _xshare.SHARED_BLOCKED_CAPABILITY_PREFIXES
    filtered = _xshare.filter_shared_capabilities(
        ["executor.terminal", "executor.terminal.system_app.v1", "executor.browser", "executor.computer_use"]
    )
    assert "executor.terminal" in filtered
    assert "executor.terminal.system_app.v1" in filtered
    assert "executor.browser" not in filtered
    assert "executor.computer_use" not in filtered


def test_endpoint_routes_to_target_device_gates_old_core_and_honors_shared_revocation(monkeypatch: pytest.MonkeyPatch):
    r = _boot_sandbox_redis(monkeypatch)
    tag = uuid.uuid4().hex[:8]
    owner_uid = f"test-owner-sys-term-{tag}"
    grantee_uid = f"test-grantee-sys-term-{tag}"
    new_dev = f"mac-new-core-{tag}"
    old_dev = f"linux-or-old-core-{tag}"

    for uid in (owner_uid, grantee_uid):
        r.set(f"user:{uid}", json.dumps({"user_id": uid}))
    _register_device(r, owner_uid, new_dev, ["executor.terminal", "executor.terminal.system_app.v1"], name="Studio Mac")
    _register_device(r, owner_uid, old_dev, ["executor.terminal"], name="Old Box")

    # Grant shared access from owner to grantee for new_dev.
    assert _xshare.grant(r, owner_uid, new_dev, grantee_uid)
    shared_public_id = _xshare.compose_shared_id(owner_uid, new_dev)

    dispatched: List[Dict[str, Any]] = []

    async def fake_send_run_tool(**kwargs: Any) -> Dict[str, Any]:
        dispatched.append(dict(kwargs))
        args = kwargs.get("arguments") or {}
        if args.get("term_id") == "deadterm1234":
            return {
                "ok": False,
                "code": "cwd_confirm_required",
                "alive": False,
                "cwd_status": "valid",
                "last_cwd": "/Users/owner/project",
                "reason": "session_exited",
                "error": "终端已结束，请确认历史目录",
            }
        return {
            "ok": True,
            "launched": True,
            "cwd": args.get("cwd") or "/Users/owner/project",
            "launcher": "macos_terminal",
            "new_terminal": True,
        }

    monkeypatch.setattr(srv, "_send_run_tool_and_wait_stream", fake_send_run_tool)

    current_user = {"uid": owner_uid}
    prev_override = srv.app.dependency_overrides.get(srv.get_current_user_id)
    srv.app.dependency_overrides[srv.get_current_user_id] = lambda: current_user["uid"]
    try:
        client = TestClient(srv.app)

        # 1) Invalid term_id -> 400
        resp_bad_tid = client.post(
            "/api/cocoder/terminal/open_in_system_app",
            json={"device_id": new_dev, "term_id": "bad"},
        )
        assert resp_bad_tid.status_code == 400

        # 2) Old / headless / Linux Core without capability -> 400 missing capabilities
        resp_old = client.post(
            "/api/cocoder/terminal/open_in_system_app",
            json={"device_id": old_dev, "term_id": "abcd1234efgh"},
        )
        assert resp_old.status_code == 400
        assert "executor.terminal.system_app.v1" in resp_old.text

        # 3) Owner device -> routes to exact target device, strips caller-supplied private keys
        resp_ok = client.post(
            "/api/cocoder/terminal/open_in_system_app",
            json={
                "device_id": new_dev,
                "term_id": "abcd1234efgh",
                "_shared_dispatch": True,
                "_actor_user_id": "spoof",
            },
        )
        assert resp_ok.status_code == 200
        data_ok = resp_ok.json()
        assert data_ok["ok"] is True
        assert data_ok["launched"] is True
        assert dispatched[-1]["device_id"] == new_dev
        assert dispatched[-1]["tool_name"] == "local_terminal_open_in_system_app"
        assert "_shared_dispatch" not in dispatched[-1]["arguments"]
        assert "_actor_user_id" not in dispatched[-1]["arguments"]

        # 4) Structured cwd_confirm_required preserved on HTTP 200 { ok: false, code: ... }
        resp_confirm = client.post(
            "/api/cocoder/terminal/open_in_system_app",
            json={"device_id": new_dev, "term_id": "deadterm1234"},
        )
        assert resp_confirm.status_code == 200
        dc = resp_confirm.json()
        assert dc["ok"] is False
        assert dc["code"] == "cwd_confirm_required"
        assert dc["last_cwd"] == "/Users/owner/project"

        # 5) Existing shared authorization remains owner-equivalent (hiding remote UI is client localDeviceId-gated)
        current_user["uid"] = grantee_uid
        resp_shared = client.post(
            "/api/cocoder/terminal/open_in_system_app",
            json={"device_id": shared_public_id, "term_id": "sharedterm1234"},
        )
        assert resp_shared.status_code == 200, resp_shared.text
        assert resp_shared.json()["ok"] is True
        assert dispatched[-1]["user_id"] == grantee_uid
        assert dispatched[-1]["device_id"] == shared_public_id

        # 6) Once owner revokes share -> grantee immediately rejected (no dispatch)
        assert _xshare.revoke(r, owner_uid, new_dev, grantee_uid) is True
        before_count = len(dispatched)
        resp_revoked = client.post(
            "/api/cocoder/terminal/open_in_system_app",
            json={"device_id": shared_public_id, "term_id": "sharedterm1234"},
        )
        assert resp_revoked.status_code == 400
        assert len(dispatched) == before_count
    finally:
        if prev_override is None:
            srv.app.dependency_overrides.pop(srv.get_current_user_id, None)
        else:
            srv.app.dependency_overrides[srv.get_current_user_id] = prev_override


@pytest.mark.asyncio
async def test_ws_dispatch_sets_owner_dispatched_and_actor_user_id_for_owner_and_shared(monkeypatch: pytest.MonkeyPatch):
    r = _boot_sandbox_redis(monkeypatch)
    tag = uuid.uuid4().hex[:8]
    owner_uid = f"test-owner-ws-sys-{tag}"
    grantee_uid = f"test-grantee-ws-sys-{tag}"
    raw_dev = f"win-workstation-{tag}"
    for uid in (owner_uid, grantee_uid):
        r.set(f"user:{uid}", json.dumps({"user_id": uid}))
    _register_device(r, owner_uid, raw_dev, ["executor.terminal", "executor.terminal.system_app.v1"])
    assert _xshare.grant(r, owner_uid, raw_dev, grantee_uid)
    shared_public_id = _xshare.compose_shared_id(owner_uid, raw_dev)

    sent_frames: List[Dict[str, Any]] = []

    class _FakeWs:
        async def send_json(self, payload: Dict[str, Any]) -> None:
            sent_frames.append(payload)
            tid = payload.get("task_id")
            if tid:
                srv._executor_link.receive(
                    {"type": "result", "task_id": tid, "result": {"ok": True, "launched": True, "cwd": r"C:\work"}}
                )

        async def send_text(self, text: str) -> None:
            await self.send_json(json.loads(text))

    monkeypatch.setitem(srv._executor_ws_connections, (owner_uid, raw_dev), _FakeWs())

    # Owner dispatch -> owner_dispatched=True, actor_user_id=owner_uid
    res_owner = await srv._send_run_tool_and_wait_stream(
        user_id=owner_uid,
        device_id=raw_dev,
        task_id=f"task-owner-{tag}",
        tool_name="local_terminal_open_in_system_app",
        arguments={"device_id": raw_dev, "term_id": "term12345678"},
        stream_sink=None,
        timeout_seconds=5.0,
    )
    assert res_owner["ok"] is True
    assert sent_frames[-1]["owner_dispatched"] is True
    assert sent_frames[-1]["actor_user_id"] == owner_uid
    assert sent_frames[-1]["arguments"]["device_id"] == raw_dev

    # Shared dispatch -> owner_dispatched=False, actor_user_id=grantee_uid, raw device_id unwrapped
    res_shared = await srv._send_run_tool_and_wait_stream(
        user_id=grantee_uid,
        device_id=shared_public_id,
        task_id=f"task-shared-{tag}",
        tool_name="local_terminal_open_in_system_app",
        arguments={"device_id": shared_public_id, "term_id": "term87654321"},
        stream_sink=None,
        timeout_seconds=5.0,
    )
    assert res_shared["ok"] is True
    assert sent_frames[-1]["owner_dispatched"] is False
    assert sent_frames[-1]["actor_user_id"] == grantee_uid
    assert sent_frames[-1]["arguments"]["device_id"] == raw_dev

    # Revoked share -> rejected before touching WS
    assert _xshare.revoke(r, owner_uid, raw_dev, grantee_uid) is True
    before = len(sent_frames)
    res_revoked = await srv._send_run_tool_and_wait_stream(
        user_id=grantee_uid,
        device_id=shared_public_id,
        task_id=f"task-revoked-{tag}",
        tool_name="local_terminal_open_in_system_app",
        arguments={"device_id": shared_public_id, "term_id": "term87654321"},
        stream_sink=None,
        timeout_seconds=5.0,
    )
    assert res_revoked["success"] is False
    assert res_revoked["error_code"] == "executor_not_registered"
    assert len(sent_frames) == before
