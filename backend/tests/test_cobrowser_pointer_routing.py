"""CoBrowser pointer tools use the authenticated executor route."""
import asyncio
from functools import partial
from unittest.mock import AsyncMock
from uuid import uuid4

import redis
from starlette.testclient import TestClient

import server
from agent.tools import executor_routing, get_tools_for_domain
from agent.tools.tool_routing import _subagent_required_caps
from flops_agent.tools import DEFAULT_REGISTRY
from infra import redis_clients


def test_pointer_tools_require_matching_executor_capabilities(monkeypatch, pytestconfig):
    domain = "/tools/on_executor/cobrowser"
    browser = "executor.browser"
    pointer = "executor.browser.pointer.v1"
    scroll = "local_browser_scroll"
    drag = "local_browser_drag"
    definitions = {item["function"]["name"]: item["function"] for item in get_tools_for_domain(domain)}
    assert definitions[drag]["parameters"]["properties"]["path"]["maxItems"] == 200
    assert {"direction", "mode", "delta_y"} <= definitions[scroll]["parameters"]["properties"].keys()
    for tool, default_ms in ((scroll, 500), (drag, 1000)):
        duration = definitions[tool]["parameters"]["properties"]["duration_ms"]
        assert {key: duration[key] for key in ("type", "minimum", "maximum", "default")} == {
            "type": "integer", "minimum": 0, "maximum": 5000, "default": default_ms,
        }
    legacy_scroll = definitions[scroll]["parameters"]["oneOf"][0]
    assert {"required": ["duration_ms"]} in legacy_scroll["not"]["anyOf"]
    assert server.BROWSER_TOOL_NAMES >= {scroll, drag}
    assert _subagent_required_caps(scroll, {"x": 12}) == [browser, pointer]
    legacy_visible = DEFAULT_REGISTRY.visible_tools([domain], {"executor:online", browser})
    pointer_visible = DEFAULT_REGISTRY.visible_tools([domain], {"executor:online", browser, pointer})
    assert scroll in {item["function"]["name"] for item in legacy_visible}
    assert drag not in {item["function"]["name"] for item in legacy_visible}
    assert drag in {item["function"]["name"] for item in pointer_visible}

    uid, old, new, token, cid = (f"pointer-test-{uuid4().hex}" for _ in range(5))
    backing = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=29)
    monkeypatch.setattr(server, "redis_client_user", backing)
    monkeypatch.setattr(executor_routing, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    backing.setex(f"access_token_lookup:{token}", 120, uid)
    backing.setex(f"access_token:{uid}:{token}", 120, "synthetic")
    backing.setex(f"conversation:{uid}:{cid}", 120, "{}")

    receipt = {"ok": True, "dispatch_status": "completed", "business_effect_confirmed": False}
    send_tool = AsyncMock(return_value=receipt)
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", send_tool)

    # A real ASGI WebSocket with Redis auth, without starting product lifespan.
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await server.app(scope, receive, send)

    async def wait_online(device):
        for _ in range(100):
            if backing.exists(server._executor_record_key(uid, device)):
                return
            await asyncio.sleep(0.01)
        raise AssertionError("executor record did not appear after auth_ok")

    with (
        TestClient(app) as client,
        client.websocket_connect("/api/ws/executor") as old_ws,
        client.websocket_connect("/api/ws/executor") as new_ws,
    ):
        catalog = client.get("/api/tools/catalog", headers={"Authorization": f"Bearer {token}"})
        assert catalog.status_code == 200
        assert all(f'"{name}"' in catalog.text for name in (domain, scroll, drag))

        for ws, device, caps in ((old_ws, old, [browser]), (new_ws, new, [browser, pointer])):
            ws.send_json({
                "type": "auth", "access_token": token, "device_id": device,
                "core_version": "9.9.9", "capabilities": caps,
            })
            assert ws.receive_json() == {"type": "auth_ok", "device_id": device}
            ws.portal.call(wait_online, device)

        def invoke(tool, args, domains):
            return new_ws.portal.call(partial(
                server._execute_via_executor_inner, None, function_name=tool,
                arguments=args, tool_domains=domains, user_id=uid, conversation_id=cid,
            ))

        wheel = {"mode": "coordinates", "x": 10, "y": 20, "delta_x": 0, "delta_y": 30}
        path = {"path": [{"x": 10, "y": 20}, {"x": 30, "y": 20}]}
        assert invoke(drag, {**path, "device_id": new}, [])["required_package_path"] == domain
        assert invoke(drag, path, [domain])["success"] is False
        for tool, args in ((scroll, wheel), (drag, path)):
            refusal = invoke(tool, {**args, "device_id": old}, [domain])
            assert refusal.get("required_capabilities") == [browser, pointer], refusal
        for tool, args in ((scroll, wheel), (drag, path)):
            for invalid in (-1, 5001, True, 1.5, "500", None):
                result = invoke(tool, {**args, "duration_ms": invalid, "device_id": new}, [domain])
                assert result["error_code"] == "invalid_arguments"
        for args in ({"direction": "down"}, {**wheel, "amount": 30}):
            result = invoke(scroll, {**args, "duration_ms": 500, "device_id": new}, [domain])
            assert result["error_code"] == "invalid_arguments"
        send_tool.assert_not_awaited()

        for tool, args, device in (
            (scroll, {"direction": "down", "amount": 30}, old),
            (scroll, wheel, new),
            (drag, path, new),
            (scroll, {**wheel, "duration_ms": 0}, new),
            (scroll, {**wheel, "duration_ms": 5000}, new),
            (drag, {**path, "duration_ms": 0}, new),
            (drag, {**path, "duration_ms": 5000}, new),
        ):
            arguments = {**args, "device_id": device}
            assert invoke(tool, arguments, [domain]) == receipt
            sent = send_tool.await_args.kwargs
            assert sent["tool_name"] == tool
            assert sent["device_id"] == device
            assert sent["arguments"] == arguments
