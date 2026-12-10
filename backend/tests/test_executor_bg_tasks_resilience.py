"""Tests for server-side executor bg_tasks resilience, ephemeral dispatch semantics,
old Core defensive stripping, auth/shared isolation, and executor WS logging.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from queue import Queue
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import redis
from fastapi import HTTPException
from starlette.websockets import WebSocketDisconnect

import server
from agent.tools import browser_visual_lifecycle
from agent.tools.executor_link import (
    RedisDispatchLedger,
    is_ephemeral,
    link as executor_link,
    mark_ephemeral,
)
from infra import redis_clients


@pytest.fixture
def isolated_redis(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    sock = getattr(request.config, "_flops_test_redis_socket")
    r = redis.Redis(unix_socket_path=sock, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server, "redis_client_user", r)
    return r


def _seed_online_device(redis_cli: Any, user_id: str, device_id: str, caps: List[str] | None = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    rec = {
        "user_id": user_id,
        "device_id": device_id,
        "device_name": f"Dev-{device_id}",
        "workspace_root": "/tmp",
        "capabilities": caps if caps is not None else ["executor.task.detail"],
        "core_version": "0.2.60",
        "status": "online",
        "ws_connected": True,
        "last_heartbeat_at": now,
        "updated_at": now,
        "registered_at": now,
    }
    redis_cli.sadd(f"local_executors:{user_id}", device_id)
    redis_cli.set(f"local_executor:{user_id}:{device_id}", json.dumps(rec))


def test_ledger_skips_parking_ephemeral_but_link_still_acks_old_core(isolated_redis: Any):
    ledger = RedisDispatchLedger()
    assert isolated_redis is not None

    # Durable orphaned result IS parked and returns tool_result_ack.
    durable_tid = "durable_test_park_001"
    ack_dur = executor_link.receive({"type": "result", "task_id": durable_tid, "result": {"ok": True}})
    assert ack_dur == {"type": "tool_result_ack", "task_id": durable_tid}
    parked = ledger.take_parked(durable_tid)
    assert parked is not None
    assert parked["type"] == "result" and parked["result"] == {"ok": True}

    # Ephemeral prefix orphaned result (old Core replaying late web_bg_tasks_*)
    # STILL receives tool_result_ack so old Core clears its outbox, but is NOT parked in Redis!
    eph_tid = "web_bg_tasks_deadbeef0001"
    assert is_ephemeral(eph_tid) is True
    ack_eph = executor_link.receive({"type": "result", "task_id": eph_tid, "result": {"ok": True, "tasks": []}})
    assert ack_eph == {"type": "tool_result_ack", "task_id": eph_tid}
    assert ledger.take_parked(eph_tid) is None

    # Explicitly marked ephemeral task_id also skips parking.
    custom_eph = "custom_ephemeral_query_002"
    mark_ephemeral(custom_eph)
    assert is_ephemeral(custom_eph) is True
    ack_custom = executor_link.receive({"type": "result", "task_id": custom_eph, "result": {"ok": True}})
    assert ack_custom == {"type": "tool_result_ack", "task_id": custom_eph}
    assert ledger.take_parked(custom_eph) is None


@pytest.mark.asyncio
async def test_list_bg_tasks_ephemeral_pagination_and_old_core_strip(isolated_redis: Any, monkeypatch: pytest.MonkeyPatch):
    r = isolated_redis
    uid = "test_user_bg_resilience_1"
    did = "dev_test_bg_1"
    _seed_online_device(r, uid, did)
    monkeypatch.setattr(server, "_executor_online_state", lambda _p: {"online": True, "last_heartbeat_at": "2026-12-05T00:00:00+00:00"})

    captured: List[Dict[str, Any]] = []

    async def fake_dispatch(**kwargs: Any) -> Dict[str, Any]:
        captured.append(dict(kwargs))
        # Simulate an old Core 0.2.60 response carrying heavy agent_blocks/stdout/response!
        return {
            "ok": True,
            "tasks": [
                {
                    "task_id": "t1",
                    "status": "completed",
                    "tool_name": "local_codex_agent",
                    "agent_blocks": [{"huge": "X" * 1000}],
                    "stdout": "S" * 1000,
                    "response": "R" * 1000,
                }
            ],
            "count": 1,
            "total_count": 5,
            "offset": 0,
            "limit": 50,
            "has_more": True,
            "truncated": False,
        }

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_dispatch)

    # running_only=False passes ephemeral=True and bounded limit/offset, and strips heavy fields.
    res = await server.list_local_executor_bg_tasks(device_id=did, running_only=False, limit=50, offset=0, user_id=uid)
    assert res["ok"] is True
    assert res["count"] == 1
    assert res["total_count"] == 5
    assert res["has_more"] is True
    row = res["tasks"][0]
    for heavy in ("agent_blocks", "stdout", "response"):
        assert heavy not in row
    assert captured[0]["ephemeral"] is True
    assert captured[0]["arguments"] == {"running_only": False, "limit": 50, "offset": 0}

    # running_only=True keeps full running snapshot (no limit/offset) and ephemeral=True.
    captured.clear()
    res_run = await server.list_local_executor_bg_tasks(device_id=did, running_only=True, user_id=uid)
    assert res_run["ok"] is True
    assert captured[0]["ephemeral"] is True
    assert captured[0]["arguments"] == {"running_only": True}


@pytest.mark.asyncio
async def test_list_bg_tasks_surfaces_payload_too_large_and_enforces_auth(isolated_redis: Any, monkeypatch: pytest.MonkeyPatch):
    r = isolated_redis
    uid = "test_user_bg_resilience_2"
    other_uid = "test_user_bg_resilience_other"
    did = "dev_test_bg_2"
    _seed_online_device(r, uid, did)
    monkeypatch.setattr(server, "_executor_online_state", lambda _p: {"online": True})

    # Unauthorized user gets 404.
    with pytest.raises(HTTPException) as exc_info:
        await server.list_local_executor_bg_tasks(device_id=did, running_only=False, user_id=other_uid)
    assert exc_info.value.status_code == 404

    async def fake_oversized(**kwargs: Any) -> Dict[str, Any]:
        return {
            "ok": False,
            "success": False,
            "error": "Ephemeral query result exceeded limit",
            "error_code": "executor_payload_too_large",
        }

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_oversized)
    res = await server.list_local_executor_bg_tasks(device_id=did, running_only=False, user_id=uid)
    assert res["ok"] is False
    assert res["error_code"] == "executor_payload_too_large"
    assert "exceeded limit" in res["error"]


@pytest.mark.asyncio
async def test_get_bg_task_detail_ephemeral_and_strips_heavy_fields(isolated_redis: Any, monkeypatch: pytest.MonkeyPatch):
    r = isolated_redis
    uid = "test_user_bg_resilience_3"
    did = "dev_test_bg_3"
    _seed_online_device(r, uid, did, caps=[])  # Old Core without executor.task.detail
    monkeypatch.setattr(server, "_executor_online_state", lambda _p: {"online": True})

    calls: List[Dict[str, Any]] = []

    async def fake_dispatch(**kwargs: Any) -> Dict[str, Any]:
        calls.append(dict(kwargs))
        return {
            "ok": True,
            "tasks": [
                {
                    "task_id": "t_detail_1",
                    "status": "completed",
                    "result_text": "kept-result-text",
                    "agent_blocks": [{"huge": 1}],
                    "stdout": "heavy-stdout",
                    "response": "heavy-response",
                }
            ],
        }

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", fake_dispatch)
    res = await server.get_local_executor_bg_task_detail(device_id=did, task_id="t_detail_1", user_id=uid)
    assert res["ok"] is True
    assert calls[0]["ephemeral"] is True
    assert res["task"]["result_text"] == "kept-result-text"
    for heavy in ("agent_blocks", "stdout", "response"):
        assert heavy not in res["task"]


def test_log_executor_ws_records_device_id(monkeypatch: pytest.MonkeyPatch):
    q: Queue[Any] = Queue()
    monkeypatch.setattr(server, "_executor_ws_log_queue", q)
    server._log_executor_ws("auth_ok", "conn123", 0.0, device_id="dev_abc")
    server._log_executor_ws("disconnect", "conn123", 0.0, close_code=1006, device_id="dev_abc")
    e1 = json.loads(q.get_nowait())
    e2 = json.loads(q.get_nowait())
    assert e1["event"] == "auth_ok" and e1["device_id"] == "dev_abc"
    assert e2["event"] == "disconnect" and e2["device_id"] == "dev_abc" and e2["close_code"] == 1006


@pytest.mark.asyncio
async def test_executor_auth_ok_precedes_pending_visual_clear(
    isolated_redis: Any, monkeypatch: pytest.MonkeyPatch,
):
    """A reconnect must authenticate before any queued application frame is flushed."""
    user_id = "test_user_executor_auth_order"
    device_id = "dev_test_executor_auth_order"
    pending_key = f"browser_visual_clear_pending:{user_id}:{device_id}"
    isolated_redis.sadd(
        pending_key,
        json.dumps(
            {
                "clear_id": "clear-auth-order",
                "run_id": "run-auth-order",
                "conversation_id": "conv-auth-order",
                "reason": "run_done",
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    monkeypatch.setattr(server, "get_user_id_from_token", lambda _token, _redis: user_id)
    browser_visual_lifecycle.bind_sender(server._send_browser_visual_control)

    class FakeWebSocket:
        def __init__(self) -> None:
            self.app = SimpleNamespace(state=SimpleNamespace(redis_user=isolated_redis))
            self.sent: List[Dict[str, Any]] = []
            self._received_auth = False

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            if not self._received_auth:
                self._received_auth = True
                return json.dumps(
                    {
                        "type": "auth",
                        "access_token": "test-token",
                        "device_id": device_id,
                        "device_name": "Test Mac",
                        "core_version": "999.0.0",
                        "capabilities": [],
                    }
                )
            raise WebSocketDisconnect(code=1000)

        async def send_json(self, payload: Dict[str, Any]) -> None:
            self.sent.append(dict(payload))

        async def close(self, code: int = 1000) -> None:
            return None

    websocket = FakeWebSocket()
    await server.ws_executor(websocket)  # type: ignore[arg-type]

    assert [frame["type"] for frame in websocket.sent[:2]] == [
        "auth_ok",
        "browser_visual_clear",
    ]
    assert websocket.sent[0]["device_id"] == device_id
    assert websocket.sent[1]["clear_id"] == "clear-auth-order"
    # Delivery alone is not acknowledgement: the queued clear stays durable until Core ACKs it.
    assert isolated_redis.scard(pending_key) == 1
