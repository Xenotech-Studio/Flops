import asyncio

from agent.tools.performance_sessions import (
    CreatePerformanceSession,
    DeviceAccess,
    PerformanceSession,
    PerformanceSessions,
    Window,
)


def window(boot_id, *seqs):
    return Window(
        boot_id=boot_id,
        executor_recv_utc_ms=1560,
        executor_send_utc_ms=1570,
        samples=[{"sampled_utc_ms": 1500, "seq": seq, "cpu_percent": 0} for seq in seqs],
    )


def test_sequence_gaps_and_clock_estimate():
    session = PerformanceSession("session", "owner", "device", 30)
    session.ingest(window("first", 1, 2), 1000, 1120, 120)
    session.ingest(window("first", 2, 4), 1000, 1120, 120)
    session.ingest(window("second", 1), 1000, 1120, 120)
    samples = session.snapshot()["samples"]
    assert [sample["seq"] for sample in samples] == [1, 2, 4, 1]
    assert [sample["gap_before"] for sample in samples] == [None, None, "missing_samples", "executor_restarted"]
    assert samples[-1]["cpu_percent"] == 0
    assert samples[-1]["sampled_utc_ms"] == 1500
    assert samples[-1]["clock"] == {"device_offset_ms": 505.0, "uncertainty_ms": 57.0}
    assert session.snapshot(3)["samples"] == samples[-1:]


def test_cpu_info_survives_window_validation_and_old_samples_remain_valid():
    result = window("first", 1)
    assert result.samples[0].cpu_info is None
    payload = result.model_dump()
    payload["samples"][0]["cpu_info"] = {"name": "Test CPU", "physical_cores": 8, "logical_processors": 16}
    session = PerformanceSession("session", "owner", "device", 5)
    # Validate the same payload shape received over the executor boundary.
    validated = Window.model_validate(payload)
    session.ingest(validated, 1000, 1120, 120)
    assert session.snapshot()["samples"][0]["cpu_info"] == {
        "name": "Test CPU", "physical_cores": 8, "logical_processors": 16,
    }


def test_background_session_reuses_views_and_cancels_pending_rpc():
    async def exercise():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def access(*_):
            return DeviceAccess("online")

        async def fetch(_user, _device, arguments):
            assert arguments["to_utc_ms"] - arguments["from_utc_ms"] == 30000
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        sessions = PerformanceSessions(access, fetch)
        first = sessions.create("account", CreatePerformanceSession(device_id="device", view_id="first"))
        second = sessions.create("account", CreatePerformanceSession(device_id="device", view_id="second"))
        assert first is second
        assert sessions.get("other", first.id) is None
        await asyncio.wait_for(started.wait(), timeout=1)
        sessions.release(first, "first")
        assert sessions.get("account", first.id) is first
        assert not cancelled.is_set()
        sessions.release(first, "second")
        await asyncio.wait_for(cancelled.wait(), timeout=1)
        assert sessions.get("account", first.id) is None

    asyncio.run(exercise())


def test_revocation_during_fetch_drops_response():
    async def exercise():
        revoked = False

        async def access(*_):
            return DeviceAccess("unavailable" if revoked else "online")

        async def fetch(*_):
            nonlocal revoked
            revoked = True
            return window("first", 1).model_dump()

        sessions = PerformanceSessions(access, fetch)
        session = sessions.create("account", CreatePerformanceSession(device_id="device", view_id="view"))
        await asyncio.wait_for(session.task, timeout=1)
        assert not session.history
        assert sessions.get("account", session.id) is None

    asyncio.run(exercise())


def test_routes_use_ephemeral_dispatch_and_invalidate_revoked_shared_view(monkeypatch):
    import httpx
    import server

    async def exercise():
        owner_id = "synthetic-owner"
        grantee_id = "synthetic-grantee"
        device_id = f"synthetic-device@shared:{owner_id}"
        revoked = False
        requested = asyncio.Event()

        async def access(user, device):
            assert (user, device) == (grantee_id, device_id)
            return DeviceAccess("unavailable" if revoked else "online")

        async def dispatch(**kwargs):
            assert kwargs["user_id"] == grantee_id
            assert kwargs["device_id"] == device_id
            assert kwargs["tool_name"] == "local_performance_read_window"
            assert kwargs["ephemeral"] is True
            assert not kwargs.get("conversation_id")
            requested.set()
            return window("boot", 1).model_dump()

        monkeypatch.setattr(server, "_performance_access", access)
        monkeypatch.setattr(server._performance_sessions, "_access", access)
        monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", dispatch)
        monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: grantee_id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as client:
            route = "/api/cocoder/performance/sessions"
            response = await client.post(route, json={"device_id": device_id, "view_id": "view", "interval_s": 30})
            assert response.status_code == 200, response.text
            session_id = response.json()["session_id"]
            await asyncio.wait_for(requested.wait(), timeout=2)
            response = await client.get(f"{route}/{session_id}", params={"view_id": "view"})
            assert response.json()["samples"][0]["cpu_percent"] == 0
            revoked = True
            response = await client.get(f"{route}/{session_id}", params={"view_id": "view"})
            assert response.status_code == 404
            assert server._performance_sessions.get(grantee_id, session_id) is None

    asyncio.run(exercise())


def test_transient_send_error_retains_session_and_sequence():
    async def exercise():
        replies = asyncio.Queue()
        for reply in [window("boot", 1), RuntimeError("simulated WS send failure"), window("boot", 2), window("boot", 4)]:
            replies.put_nowait(reply)
        polled = asyncio.Event()
        received = []
        permits = asyncio.Semaphore(1)

        async def access(*_):
            return DeviceAccess("online")

        async def fetch(_user, _device, args):
            await permits.acquire()
            reply = await replies.get()
            received.append(args.get("after", {}).get("seq"))
            polled.set()
            if isinstance(reply, Exception):
                raise reply
            return reply.model_dump()

        sessions = PerformanceSessions(access, fetch)
        session = sessions.create("account", CreatePerformanceSession(device_id="device", view_id="view"))
        try:
            for index in range(4):
                await asyncio.wait_for(polled.wait(), 1)
                polled.clear()
                # Advance the next scheduled pull without sleeping in the test.
                session.interval_s = 0
                session.wake.set()
                if index < 3:
                    permits.release()
                assert sessions.get("account", session.id) is session
            assert received == [None, 1, 1, 2]
            assert [s["gap_before"] for s in session.snapshot()["samples"]] == [None, None, "missing_samples"]
        finally:
            await sessions.shutdown()

    asyncio.run(exercise())


def test_new_grant_cannot_reuse_previous_session_or_retained_device_samples():
    async def exercise():
        async def access(*_):
            return DeviceAccess("online", "new-grant")

        async def fetch(*_):
            return window("boot", 4, 5).model_dump()

        sessions = PerformanceSessions(access, fetch)
        request = CreatePerformanceSession(device_id="device@shared:owner", view_id="view")
        old = sessions.create("grantee", request, "old-grant")
        old.establish_shared_cursor = False
        old.ingest(window("boot", 3), 1000, 1120, 120)
        replacement = sessions.create("grantee", request, "new-grant")
        assert replacement.id != old.id
        assert not old.history
        await asyncio.wait_for(replacement.initial_poll_done.wait(), 1)
        assert replacement.seq == 5
        assert not replacement.history
        replacement.ingest(window("boot", 6), 1000, 1120, 120)
        assert [s["seq"] for s in replacement.snapshot()["samples"]] == [6]
        sessions.revoke("grantee", request.device_id)
        assert not replacement.history
        assert sessions.get("grantee", replacement.id) is None
        await sessions.shutdown()

    asyncio.run(exercise())


def test_authenticated_executor_websocket_reads_real_linux_samples(monkeypatch, pytestconfig):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from uuid import uuid4

    import pytest
    import redis
    from starlette.testclient import TestClient
    import server

    desktop = Path(__file__).resolve().parents[2] / "FlopsDesktop"
    if not (desktop / "python_core/executor/performance.py").is_file():
        pytest.skip("FlopsDesktop submodule is not checked out")
    pytest.importorskip("psutil")
    monkeypatch.syspath_prepend(str(desktop))
    from python_core.executor.performance import PerformanceSampler
    from infra import redis_clients

    user_id, fake_device, token = [f"performance-test-{uuid4().hex}" for _ in range(3)]
    backing = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=29)
    monkeypatch.setattr(server, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    backing.setex(f"access_token_lookup:{token}", 120, user_id)
    backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
    route = "/api/cocoder/performance/sessions"
    headers = {"Authorization": f"Bearer {token}"}
    sampler = PerformanceSampler()
    sampler.start()
    try:
        # The server verifies an isolated Redis token for both real ASGI routes.
        # Keep the lifespan off so the fixture never initializes product services.
        async def app(scope, receive, send):
            if scope["type"] == "lifespan":
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
                await send({"type": "lifespan.shutdown.complete"})
            else:
                await server.app(scope, receive, send)

        with TestClient(app) as client, client.websocket_connect("/api/ws/executor") as executor:
            executor.send_json({
                "type": "auth", "access_token": token, "device_id": fake_device,
                "core_version": "9.9.9", "capabilities": ["executor.performance.window.v1"],
            })
            assert executor.receive_json()["type"] == "auth_ok"
            request = {"device_id": fake_device, "view_id": "view", "interval_s": 3}
            assert client.post(route, json=request).status_code == 401
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(client.post, route, json=request, headers=headers)
                message = executor.receive_json()
                assert message["type"] == "run_tool"
                assert message["tool_name"] == "local_performance_read_window"
                assert message["delivery"] == "ephemeral"
                assert not pending.done()
                result = sampler.read_window(message["arguments"])
                assert result["samples"][0]["memory_total_bytes"] > 0
                executor.send_json({"type": "result", "task_id": message["task_id"], "result": result})
                session = pending.result(timeout=5)
            assert session.status_code == 200, session.text
            assert session.json()["samples"][0]["memory_total_bytes"] > 0
            current = f'{route}/{session.json()["session_id"]}'
            assert client.delete(f"{current}/views/view", headers=headers).status_code == 200
            assert client.get(current, params={"view_id": "view"}, headers=headers).status_code == 404
    finally:
        sampler.stop()
        backing.close()


def test_concurrent_posts_share_initial_rpc_and_anchor_the_next_interval(monkeypatch):
    import time
    import httpx
    import server

    async def exercise():
        requested = asyncio.Event()
        finish = asyncio.Event()
        calls = []

        async def access(*_):
            # Authorization time must not shorten the device interval.
            await asyncio.sleep(0.01)
            return DeviceAccess("online")

        async def fetch(_user, _device, args):
            calls.append((time.monotonic(), args))
            requested.set()
            await finish.wait()
            return window("boot", len(calls) + 1).model_dump()

        sessions = PerformanceSessions(access, fetch)
        monkeypatch.setattr(server, "_performance_sessions", sessions)
        monkeypatch.setattr(server, "_performance_access", access)
        monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "initial-fixture")
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as client:
                route = "/api/cocoder/performance/sessions"
                started = time.monotonic()
                readers = [
                    asyncio.create_task(client.post(route, json={"device_id": "fixture", "view_id": view, "interval_s": 3}))
                    for view in ("first", "second")
                ]
                await asyncio.wait_for(requested.wait(), 1)
                assert len(calls) == 1 and all(not reader.done() for reader in readers)
                requested.clear()
                finish.set()
                initial, joined = [response.json() for response in await asyncio.gather(*readers)]
                assert initial["session_id"] == joined["session_id"]
                assert initial["samples"] == joined["samples"]
                assert initial["samples"][0]["cpu_percent"] == 0
                print(f"Concurrent POSTs returned cached samples in {(time.monotonic()-started)*1000:.1f} ms with one RPC")
                await asyncio.wait_for(requested.wait(), 4)
                assert len(calls) == 2
                interval = calls[1][0] - calls[0][0]
                assert 2.99 <= interval < 3.5
                assert calls[1][1]["after"] == {"boot_id": "boot", "seq": 2}
                assert calls[0][1]["to_utc_ms"] - calls[0][1]["from_utc_ms"] == 30000
                print(f"Next window RPC started {interval:.3f} s after the first")
        finally:
            await sessions.shutdown()

    asyncio.run(exercise())


def test_create_timeout_offline_old_core_and_revoked_shared_access(monkeypatch):
    import httpx
    import server
    from agent.tools import performance_sessions

    async def exercise():
        requested = asyncio.Event()
        state = DeviceAccess("online")

        async def access(*_):
            return state

        async def fetch(_user, device, _args):
            if device == "disconnect":
                raise ConnectionError("Executor WebSocket disconnected")
            if device == "cold":
                return window("cold").model_dump()
            if device == "shared-ready":
                return window("shared", 8, 9).model_dump()
            requested.set()
            await asyncio.Future()
            raise AssertionError("fixture should timeout")

        sessions = PerformanceSessions(access, fetch)
        monkeypatch.setattr(server, "_performance_sessions", sessions)
        monkeypatch.setattr(server, "_performance_access", access)
        monkeypatch.setattr(performance_sessions, "WINDOW_RPC_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "fixture-owner")
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as client:
                route = "/api/cocoder/performance/sessions"
                body = {"device_id": "slow", "view_id": "view"}
                timeout = await asyncio.wait_for(client.post(route, json=body), 1)
                assert timeout.status_code == 200 and timeout.json()["state"] == "timeout"
                assert timeout.json()["samples"] == []
                cold = await client.post(route, json={**body, "device_id": "cold"})
                assert cold.json()["state"] == "waiting" and cold.json()["samples"] == []
                disconnected = await client.post(route, json={**body, "device_id": "disconnect"})
                assert disconnected.json()["state"] == "offline" and disconnected.json()["samples"] == []
                state = DeviceAccess("offline")
                offline = await client.post(route, json={**body, "device_id": "offline"})
                assert offline.json()["state"] == "offline"
                state = DeviceAccess("unsupported")
                assert (await client.post(route, json={**body, "device_id": "old"})).status_code == 409
                state = DeviceAccess("online", "grant")
                shared = await client.post(route, json={**body, "device_id": "shared-ready"})
                assert shared.json()["samples"] == []
                assert sessions.get("fixture-owner", shared.json()["session_id"]).seq == 9
                device = "shared-fixture"
                requested.clear()
                pending = asyncio.create_task(client.post(route, json={**body, "device_id": device}))
                await asyncio.wait_for(requested.wait(), 1)
                state = DeviceAccess("unavailable")
                sessions.revoke("fixture-owner", device)
                assert (await asyncio.wait_for(pending, 1)).status_code == 404
        finally:
            await sessions.shutdown()

    asyncio.run(exercise())


def test_first_sample_wait_preserves_shared_cursor_and_revoke(monkeypatch):
    from agent.tools import performance_sessions

    async def exercise():
        first = asyncio.Event()

        async def access(*_):
            return DeviceAccess("online", "fixture-grant")

        async def fetch(*_):
            first.set()
            return window("first", 8, 9).model_dump()

        sessions = PerformanceSessions(access, fetch)
        request = CreatePerformanceSession(device_id="shared-fixture", view_id="view", interval_s=30)
        session = sessions.create("fixture", request, "fixture-grant")
        try:
            await asyncio.wait_for(session.initial_poll_done.wait(), 1)
            assert first.is_set()
            assert session.seq == 9 and not session.history
            reader = asyncio.create_task(session.wait_for_first_sample("view"))
            await asyncio.sleep(0)
            assert not reader.done()
            sessions.revoke("fixture", request.device_id)
            await asyncio.wait_for(reader, 0.1)
            assert not session.history
            assert sessions.get("fixture", session.id) is None
        finally:
            await sessions.shutdown()

    monkeypatch.setattr(performance_sessions, "FIRST_SAMPLE_WAIT_SECONDS", 0.5)
    asyncio.run(exercise())


def test_first_sample_wait_offline_then_recovers():
    async def exercise():
        online = False

        async def access(*_):
            await asyncio.sleep(0)
            return DeviceAccess("online" if online else "offline")

        async def fetch(*_):
            return window("first", 1).model_dump()

        sessions = PerformanceSessions(access, fetch)
        session = sessions.create("fixture", CreatePerformanceSession(device_id="fixture", view_id="view"))
        try:
            await asyncio.wait_for(session.wait_for_first_sample("view"), 0.2)
            assert session.state == "offline" and not session.history
            online = True
            # Advance the next production poll deadline without a wall-clock delay.
            session.interval_s = 0
            session.wake.set()
            # Restore a real interval as soon as the first reconnect sample has landed.
            async def observe():
                while not session.history:
                    await asyncio.sleep(0)
                session.interval_s = 5
            await asyncio.wait_for(observe(), 1)
            assert session.state == "live"
        finally:
            await sessions.shutdown()

    asyncio.run(exercise())
