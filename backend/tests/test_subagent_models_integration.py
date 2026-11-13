"""Exercise product error, persistence and WS wiring in root TestSandbox."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import queue
from pathlib import Path
import sys
import time
from unittest.mock import AsyncMock
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))


@pytest.fixture
def product(monkeypatch):
    import server
    from redis import Redis
    from infra import redis_clients
    from agent.tools import executor_routing
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore

    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(executor_routing, "redis_client_user", r)
    monkeypatch.setattr(server, "_chatv2_store", ChatV2RunStore(r))
    monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock())
    return server, r, "test-models-" + uuid.uuid4().hex


class ProviderModelError(Exception):
    status_code = 400
    body = {"error": {"code": "model_not_found", "message": "The 'invalid-model' model is not supported. " + "detail " * 100}}


@pytest.mark.parametrize("track", ["notify", "none"])
def test_flops_real_error_event_buffer_finalize_and_query(product, monkeypatch, track):
    server, r, user = product
    from agent.tools.subagent import api
    from flops_agent.entities.events import Error
    from agent.conversation_system.store import get_subagent_session, drain_pending_task_events

    monkeypatch.setattr(api, "_flops_models", lambda _: {"models": [{"id": "owner:provider/invalid-model"}, {"id": "owner:provider/valid"}]})
    child, parent, run = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    r.set(f"conversation:{user}:{child}", json.dumps({
        "subagent_kind": "flops", "subagent_track": track,
        "subagent_spawner_conversation_id": parent, "encrypted": True,
        "model": "owner:provider/invalid-model",
    }))
    # Framework Runner.drive emits Error(exc=...), product to_sse serializes it,
    # the run store buffers it, then clearing the active run invokes finalize.
    wire = server.to_sse(Error(message="provider rejected the request", exc=ProviderModelError()))
    assert json.loads(wire.removeprefix("data: "))["terminal_error"]["code"] == "model_not_found"
    server._chatv2_store.create_run(run, user, child)
    server._chatv2_store.append_chunks(run, [wire])
    asyncio.run(server._flops_subagent_finalize(user, child, run, "failed"))
    saved = get_subagent_session(r, user, child)
    assert saved["status"] == "failed"
    assert len(saved["terminal_error"]["message"]) > 400
    assert saved["model_discovery"]["models"] == [{"id": "owner:provider/valid"}]
    events = drain_pending_task_events(r, user, parent)
    assert bool(events) == (track == "notify")
    if events:
        assert events[0]["model_discovery"] == saved["model_discovery"]
        assert events[0]["terminal_error"] == saved["terminal_error"]
    assert server._subagent_saved_failure(user, session_id=child)["terminal_error"] == saved["terminal_error"]


@pytest.mark.parametrize("function_name", ["subagent_start", "subagent_continue"])
@pytest.mark.parametrize("track", ["notify", "none"])
def test_flops_invalid_id_rejected_before_any_start(product, monkeypatch, function_name, track):
    server, _, user = product
    from agent.tools.subagent import api

    monkeypatch.setattr(api, "_flops_models", lambda _: {"models": [{"id": "owner:provider/valid"}]})
    spawn = AsyncMock()
    monkeypatch.setattr(server, "_spawn_flops_subagent", spawn)
    result = asyncio.run(server._execute_flops_subagent(
        function_name=function_name, arguments={"agent_type": "flops", "model": "invalid",
            "track": track, "prompt": "test", "session_id": "test-session",
            **({"title": "Model validation test"} if function_name == "subagent_start" else {})},
        user_id=user, conversation_id="test-parent"))
    assert result["success"] is False
    assert result["model_discovery"]["models"] == [{"id": "owner:provider/valid"}]
    spawn.assert_not_called()


@pytest.mark.parametrize("kind", ["claude", "cursor", "codex"])
@pytest.mark.parametrize("track", ["notify", "none"])
def test_cli_completed_result_survives_real_session_reaper(product, monkeypatch, kind, track):
    server, r, user = product
    from agent.conversation_system.store import (
        set_subagent_task_assoc, track_subagent_session_task, upsert_subagent_session,
        get_subagent_task_assoc, drain_pending_task_events,
    )
    task, session = uuid.uuid4().hex, uuid.uuid4().hex
    assoc = {"kind": kind, "track": track, "session_id": session, "device_id": "test-device",
             "spawner_conversation_id": "test-parent", "requested_model": "invalid-model"}
    set_subagent_task_assoc(r, user, task, assoc)
    upsert_subagent_session(r, user, session, {**assoc, "task_id": task})
    track_subagent_session_task(r, user, session, task)
    query = AsyncMock(return_value={"models": [{"id": "valid"}, {"id": "invalid-model"}]})
    monkeypatch.setattr(server, "_discover_subagent_models_on_device", query)
    asyncio.run(server._subagent_cli_task_finished_with_models(user, task, assoc, {
        "status": "exited", "exit_code": 1, "terminal_error": ProviderModelError.body["error"]}))
    saved = get_subagent_task_assoc(r, user, task)
    assert saved["completed"] is True
    assert saved["model_discovery"]["models"] == [{"id": "valid"}]
    detail = asyncio.run(server._subagent_task_result_with_models(user, task, {"ok": True, "exit_code": 1}))
    assert detail["terminal_error"] == saved["terminal_error"]
    query.assert_awaited_once()
    events = drain_pending_task_events(r, user, "test-parent")
    assert bool(events) == (track == "notify")


@pytest.mark.parametrize("stream", [False, True])
def test_actual_http_ws_catalog_reply_and_background_failure_do_not_deadlock(product, monkeypatch, stream):
    server, r, user = product
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent.tools.subagent.api import DISCOVERY_CAPABILITY
    from agent.conversation_system.store import get_subagent_task_assoc

    app = FastAPI()
    app.state.redis_user = r
    app.add_api_websocket_route("/api/ws/executor", server.ws_executor)
    app.add_api_route("/api/tools/test", server.test_tool, methods=["POST"])
    app.add_api_route("/api/tools/test/stream", server.test_tool_stream, methods=["POST"])
    app.dependency_overrides[server.get_current_user_id] = lambda: user
    monkeypatch.setattr(server, "get_user_id_from_token", lambda token, _: user if token == "synthetic" else None)
    monkeypatch.setattr(server, "_executor_ws_lock", asyncio.Lock())
    device = "test-device-" + uuid.uuid4().hex
    task = uuid.uuid4().hex

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        with client.websocket_connect("/api/ws/executor") as ws:
            def receive():
                # This repository's Starlette session uses a thread-safe queue.
                # Bound the receive so a broken RPC fails rather than hanging CI.
                message = ws._send_queue.get(timeout=4)
                if isinstance(message, BaseException):
                    raise message
                ws._raise_on_close(message)
                return json.loads(message["text"])

            ws.send_json({"type": "auth", "access_token": "synthetic", "device_id": device,
                          "core_version": "999.0.0", "capabilities": [DISCOVERY_CAPABILITY]})
            assert receive()["type"] == "auth_ok"
            future = pool.submit(client.post, "/api/tools/test" + ("/stream" if stream else ""), json={
                "domain_path": "/tools/subagent", "tool_name": "subagent_list_models",
                "arguments": {"agent_type": "codex", "device_id": device, "cwd": "/test-project"}})
            try:
                query = receive()
            except queue.Empty:
                pytest.fail(f"No WS catalog request; HTTP result: {future.result(timeout=15).text}")
            assert query["type"] == "run_tool" and query["tool_name"] == "local_subagent_list_models"
            ws.send_json({"type": "result", "task_id": query["task_id"],
                          "result": {"models": [{"id": "exact-model-id"}], "status": "ok"}})
            reply = future.result(timeout=3)
            assert reply.status_code == 200
            payload = json.loads(reply.text.removeprefix("data: "))["result"] if stream else reply.json()
            assert payload["models"] == [{"id": "exact-model-id"}]
            assert receive()["type"] == "tool_result_ack"
            # A terminal event before launch acknowledgement has no association.
            # The server must continue receiving while it queries this same WS.
            ws.send_json({"type": "task_finished", "task_id": task, "conversation_id": "test-parent",
                          "kind": "subagent", "subagent_kind": "codex", "subagent_track": "none",
                          "status": "exited", "exit_code": 1, "requested_model": "invalid-model",
                          "terminal_error": ProviderModelError.body["error"]})
            assert receive()["type"] == "task_event_ack"
            query = receive()
            assert query["tool_name"] == "local_subagent_list_models"
            ws.send_json({"type": "result", "task_id": query["task_id"],
                          "result": {"models": [{"id": "valid"}, {"id": "invalid-model"}], "status": "ok"}})
            assert receive()["type"] == "tool_result_ack"
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                saved = get_subagent_task_assoc(r, user, task) or {}
                if saved.get("completed"):
                    break
                time.sleep(.01)
            assert saved["model_discovery"]["models"] == [{"id": "valid"}]
