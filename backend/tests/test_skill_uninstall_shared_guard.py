"""Tests for backend shared-device authorization on skill uninstall endpoints & WS dispatch."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

import server  # noqa: E402
from agent.tools import executor_sharing as _xshare  # noqa: E402


class _FakeRequest:
    def __init__(self, payload: dict):
        self._payload = payload

    async def json(self):
        return self._payload


class _FakeRedis:
    def __init__(self):
        self.kv: dict[str, str] = {}

    def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    def get(self, key: str):
        return self.kv.get(key)

    def set(self, key: str, value: str):
        self.kv[key] = value


def test_uninstall_endpoint_blocks_shared_device_direct_and_fuzzy(monkeypatch):
    fake_r = _FakeRedis()
    monkeypatch.setattr(server, "redis_client_user", fake_r)

    ws_calls = []

    async def _fake_send(**kwargs):
        ws_calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", _fake_send)

    shared_id = _xshare.compose_shared_id("owner_u1", "mac_1")

    # 1) Direct shared ID blocked with 403 before WS dispatch
    with pytest.raises(HTTPException) as exc1:
        asyncio.run(
            server.api_skill_registry_uninstall_from_executor(
                _FakeRequest({
                    "device_id": shared_id,
                    "skill_slug": "mineru",
                    "skill_md_relative": ".flops/skills/mineru/SKILL.md",
                }),
                user_id="grantee_u2",
            )
        )
    assert exc1.value.status_code == 403
    assert "共享执行端" in str(exc1.value.detail)
    assert ws_calls == []

    # 2) Fuzzy name selector resolving to a shared device ALSO blocked with 403
    monkeypatch.setattr(
        server,
        "_resolve_executor_id",
        lambda uid, req: {"ok": True, "device_id": shared_id, "match": "device_name_exact"},
    )
    with pytest.raises(HTTPException) as exc2:
        asyncio.run(
            server.api_skill_registry_uninstall_from_executor(
                _FakeRequest({
                    "device_id": "Owner Mac",
                    "skill_slug": "mineru",
                }),
                user_id="grantee_u2",
            )
        )
    assert exc2.value.status_code == 403
    assert ws_calls == []

    # 3) Legacy wrong field `executor_id` (missing `device_id`) rejected with 400
    with pytest.raises(HTTPException) as exc3:
        asyncio.run(
            server.api_skill_registry_uninstall_from_executor(
                _FakeRequest({"executor_id": "mac_own", "skill_slug": "mineru"}),
                user_id="owner_u1",
            )
        )
    assert exc3.value.status_code == 400
    assert "device_id" in str(exc3.value.detail)
    assert ws_calls == []


def test_uninstall_endpoint_allows_owner_device_and_updates_redis(monkeypatch):
    fake_r = _FakeRedis()
    owner_key = "local_executor:owner_u1:mac_own"
    fake_r.set(
        owner_key,
        json.dumps({
            "device_id": "mac_own",
            "online": True,
            "capabilities": list(server.LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get("install_skill_on_executor") or []),
            "workspace_skills": [
                {"skill_slug": "mineru", "skill_md_relative": ".flops/skills/mineru/SKILL.md"},
                {"skill_slug": "weather", "skill_md_relative": ".flops/skills/weather/SKILL.md"},
            ],
        }),
    )
    monkeypatch.setattr(server, "redis_client_user", fake_r)
    monkeypatch.setattr(
        server,
        "_resolve_executor_id",
        lambda uid, req: {"ok": True, "device_id": "mac_own", "match": "device_id_exact"},
    )
    monkeypatch.setattr(server, "_executor_record_key", lambda uid, did: owner_key)
    monkeypatch.setattr(server, "_executor_online_state", lambda data: {"online": True})

    dispatched = []

    async def _fake_send(**kwargs):
        dispatched.append(kwargs)
        return {"ok": True, "skill_slug": "mineru", "removed_relative": ".flops/skills/mineru"}

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", _fake_send)

    res = asyncio.run(
        server.api_skill_registry_uninstall_from_executor(
            _FakeRequest({
                "device_id": "mac_own",
                "skill_slug": "mineru",
                "skill_md_relative": ".flops/skills/mineru/SKILL.md",
            }),
            user_id="owner_u1",
        )
    )
    assert res["ok"] is True
    assert len(dispatched) == 1
    assert dispatched[0]["tool_name"] == "_flops_uninstall_skill"
    assert dispatched[0]["device_id"] == "mac_own"
    remaining = json.loads(fake_r.get(owner_key))["workspace_skills"]
    assert [x["skill_slug"] for x in remaining] == ["weather"]


def test_ws_dispatch_defense_in_depth_blocks_shared_uninstall(monkeypatch):
    shared_id = _xshare.compose_shared_id("owner_u1", "mac_1")
    monkeypatch.setattr(
        server,
        "_xref",
        lambda uid, did: _xshare.ExecRef(
            actor=uid,
            owner="owner_u1",
            device_id="mac_1",
            public_id=shared_id,
            shared=True,
        ),
    )
    res = asyncio.run(
        server._send_run_tool_and_wait_stream(
            user_id="grantee_u2",
            device_id=shared_id,
            task_id="t1",
            tool_name="_flops_uninstall_skill",
            arguments={"skill_slug": "mineru"},
            stream_sink=None,
            timeout_seconds=5,
        )
    )
    assert res["success"] is False
    assert res["error_code"] == "shared_executor_skill_uninstall_disabled"
