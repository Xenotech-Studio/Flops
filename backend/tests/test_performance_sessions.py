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


def test_same_device_independent_sessions_isolate_interval_retention_and_lifecycle():
    async def exercise():
        started = 0
        cancelled = []

        async def access(*_):
            return DeviceAccess("online")

        async def fetch(_user, _device, arguments):
            nonlocal started
            assert arguments["to_utc_ms"] - arguments["from_utc_ms"] == 30000
            started += 1
            idx = started
            try:
                await asyncio.Future()
            finally:
                cancelled.append(idx)

        sessions = PerformanceSessions(access, fetch)
        first = sessions.create(
            "account",
            CreatePerformanceSession(device_id="device", view_id="cocoder", interval_s=5, retention_s=600),
        )
        second = sessions.create(
            "account",
            CreatePerformanceSession(device_id="device", view_id="widget", interval_s=15, retention_s=120),
        )
        assert first is not second
        assert first.id != second.id
        assert first.interval_s == 5 and first.retention_s == 600
        assert second.interval_s == 15 and second.retention_s == 120
        assert sessions.get("other", first.id) is None
        await asyncio.sleep(0.05)
        assert started == 2
        # Adjusting first session's interval/retention must not affect second session.
        first.update_config(interval_s=30, retention_s=180)
        assert first.interval_s == 30 and first.retention_s == 180
        assert second.interval_s == 15 and second.retention_s == 120
        # Releasing first session cancels only first; second keeps running.
        sessions.release(first, "cocoder")
        await asyncio.sleep(0.05)
        assert sessions.get("account", first.id) is None
        assert sessions.get("account", second.id) is second
        assert len(cancelled) == 1
        sessions.release(second, "widget")
        await asyncio.sleep(0.05)
        assert sessions.get("account", second.id) is None
        assert len(cancelled) == 2

    asyncio.run(exercise())


def test_dynamic_retention_shrink_prunes_and_grow_accumulates():
    session = PerformanceSession("session", "owner", "device", 5, retention_s=300)
    # Seed 5 points spanning 240s ending at t=1000.
    for i, ts in enumerate((760.0, 820.0, 880.0, 940.0, 995.0), start=1):
        session.cursor = i
        session.history.append((ts, i, {"seq": i, "cursor": i, "sampled_utc_ms": int(ts * 1000), "cpu_percent": float(i)}))
    assert [s["cursor"] for s in session.snapshot()["samples"]] == [1, 2, 3, 4, 5]
    assert session.snapshot()["retention_s"] == 300
    # Shrink to 120s at now=1000 -> drops points at 760, 820, 880 (1000-880=120 >= 120).
    session.update_config(retention_s=120, now=1000.0)
    assert [s["cursor"] for s in session.snapshot()["samples"]] == [4, 5]
    assert session.snapshot(1)["history_truncated"] is True
    # Grow to 900s -> existing points retained, maxlen expanded to cover 900s at 3s sampling.
    session.update_config(retention_s=900, now=1001.0)
    assert [s["cursor"] for s in session.snapshot()["samples"]] == [4, 5]
    assert session.history.maxlen is not None and session.history.maxlen >= 300
    for j in range(6, 260):
        session.cursor = j
        session.history.append((1001.0 + j * 3, j, {"seq": j, "cursor": j, "sampled_utc_ms": int((1001 + j * 3) * 1000)}))
    assert len(session.history) == 256


def test_revoke_closes_all_independent_sessions_for_device():
    async def exercise():
        async def access(_user, device):
            return DeviceAccess("online", "grant-v1" if "@shared:" in device else None)

        async def fetch(*_):
            return window("boot", 1, 2).model_dump()

        sessions = PerformanceSessions(access, fetch)
        s1 = sessions.create("grantee", CreatePerformanceSession(device_id="dev@shared:owner", view_id="v1", interval_s=5), "grant-v1")
        s2 = sessions.create("grantee", CreatePerformanceSession(device_id="dev@shared:owner", view_id="v2", interval_s=15, retention_s=90), "grant-v1")
        other = sessions.create("grantee", CreatePerformanceSession(device_id="own-dev", view_id="v3", interval_s=5))
        try:
            await asyncio.wait_for(asyncio.gather(s1.initial_poll_done.wait(), s2.initial_poll_done.wait(), other.initial_poll_done.wait()), 1)
            assert s1.id != s2.id
            sessions.revoke("grantee", "dev@shared:owner")
            assert sessions.get("grantee", s1.id) is None
            assert sessions.get("grantee", s2.id) is None
            assert not s1.history and not s2.history
            assert sessions.get("grantee", other.id) is other
        finally:
            await sessions.shutdown()

    asyncio.run(exercise())


def test_per_device_quota_bounds_independent_sessions():
    async def exercise():
        from agent.tools.performance_sessions import MAX_SESSIONS_PER_DEVICE

        async def access(*_):
            return DeviceAccess("online")

        async def fetch(*_):
            return window("boot", 1).model_dump()

        sessions = PerformanceSessions(access, fetch)
        try:
            created = [
                sessions.create("owner", CreatePerformanceSession(device_id="dev", view_id=f"v{i}", interval_s=5))
                for i in range(MAX_SESSIONS_PER_DEVICE)
            ]
            assert len({s.id for s in created}) == MAX_SESSIONS_PER_DEVICE
            try:
                sessions.create("owner", CreatePerformanceSession(device_id="dev", view_id="overflow", interval_s=5))
            except OverflowError:
                pass
            else:
                raise AssertionError("expected OverflowError on exceeding MAX_SESSIONS_PER_DEVICE")
        finally:
            await sessions.shutdown()

    asyncio.run(exercise())


def test_30s_interval_reports_honest_missing_samples_gap():
    session = PerformanceSession("session", "owner", "device", 30, retention_s=600)
    # First pull gets seq 1..10; next pull after >30s Executor retention misses seq 11 and gets 12..21.
    session.ingest(window("boot", *range(1, 11)), 1000, 1050, 50)
    session.ingest(window("boot", *range(12, 22)), 32000, 32050, 50)
    samples = session.snapshot()["samples"]
    assert [s["seq"] for s in samples[:11]] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12]
    assert samples[10]["gap_before"] == "missing_samples"
    assert samples[11]["gap_before"] is None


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


def test_concurrent_posts_create_independent_sessions_with_real_initial_polls(monkeypatch):
    import time
    import httpx
    import server

    async def exercise():
        calls = []
        two_started = asyncio.Event()
        finish = asyncio.Event()

        async def access(*_):
            await asyncio.sleep(0.01)
            return DeviceAccess("online")

        async def fetch(_user, _device, args):
            calls.append((time.monotonic(), args))
            if len(calls) >= 2:
                two_started.set()
            await finish.wait()
            return window("boot", len(calls) + 1).model_dump()

        sessions = PerformanceSessions(access, fetch)
        monkeypatch.setattr(server, "_performance_sessions", sessions)
        monkeypatch.setattr(server, "_performance_access", access)
        monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "initial-fixture")
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://testserver") as client:
                route = "/api/cocoder/performance/sessions"
                readers = [
                    asyncio.create_task(client.post(route, json={"device_id": "fixture", "view_id": "first", "interval_s": 3, "retention_s": 120})),
                    asyncio.create_task(client.post(route, json={"device_id": "fixture", "view_id": "second", "interval_s": 15})),
                ]
                await asyncio.wait_for(two_started.wait(), 1)
                assert len(calls) == 2 and all(not reader.done() for reader in readers)
                finish.set()
                first_res, second_res = [response.json() for response in await asyncio.gather(*readers)]
                assert first_res["session_id"] != second_res["session_id"]
                assert first_res["interval_s"] == 3 and first_res["retention_s"] == 120
                assert second_res["interval_s"] == 15 and second_res["retention_s"] == 600
                assert first_res["samples"] and second_res["samples"]
                # PATCH first session does not alter second session
                patch_res = await client.patch(f"{route}/{first_res['session_id']}", json={"interval_s": 10, "retention_s": 90})
                assert patch_res.status_code == 200
                assert patch_res.json() == {"interval_s": 10, "retention_s": 90}
                second_get = (await client.get(f"{route}/{second_res['session_id']}", params={"view_id": "second"})).json()
                assert second_get["interval_s"] == 15 and second_get["retention_s"] == 600
                # Legacy PATCH with only interval_s remains supported
                legacy_patch = await client.patch(f"{route}/{second_res['session_id']}", json={"interval_s": 30})
                assert legacy_patch.status_code == 200
                assert legacy_patch.json() == {"interval_s": 30, "retention_s": 600}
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


def test_disk_volume_metrics_validate_and_old_core_without_disks_remains_compatible():
    # Old Core omits disks & disks_sampled_utc_ms completely -> still validates cleanly.
    legacy = Window.model_validate({
        "boot_id": "old-core",
        "executor_recv_utc_ms": 1000,
        "executor_send_utc_ms": 1002,
        "samples": [{
            "seq": 1,
            "sampled_utc_ms": 1000,
            "cpu_percent": 12.5,
            "memory_total_bytes": 1024,
            "memory_available_bytes": 512,
        }],
    })
    assert legacy.samples[0].disks == []
    assert legacy.samples[0].disks_sampled_utc_ms is None

    # New Core sends multiple mounted volumes including one unavailable volume (honest None).
    modern = Window.model_validate({
        "boot_id": "new-core",
        "executor_recv_utc_ms": 2000,
        "executor_send_utc_ms": 2004,
        "samples": [{
            "seq": 1,
            "sampled_utc_ms": 2000,
            "cpu_percent": 25.0,
            "memory_total_bytes": 1024,
            "memory_available_bytes": 512,
            "disks_sampled_utc_ms": 1995,
            "disks": [
                {
                    "id": "uuid:root-1",
                    "mountpoint": "/",
                    "name": "/",
                    "fs_type": "ext4",
                    "total_bytes": 250_000_000_000,
                    "used_bytes": 125_000_000_000,
                    "available_bytes": 112_500_000_000,
                    "used_percent": 50.0,
                    "is_system": True,
                },
                {
                    "id": "uuid:slow-2",
                    "mountpoint": "/mnt/data",
                    "name": "Data",
                    "fs_type": "xfs",
                    "total_bytes": None,
                    "used_bytes": None,
                    "available_bytes": None,
                    "used_percent": None,
                    "is_system": False,
                },
            ],
        }],
    })
    session = PerformanceSession("sid", "u1", "dev1", 5)
    session.ingest(modern, 1990, 2010, 20.0)
    snap = session.snapshot()
    assert len(snap["samples"]) == 1
    disks = snap["samples"][0]["disks"]
    assert snap["samples"][0]["disks_sampled_utc_ms"] == 1995
    assert len(disks) == 2
    assert disks[0]["id"] == "uuid:root-1" and disks[0]["used_percent"] == 50.0 and disks[0]["is_system"] is True
    assert disks[1]["id"] == "uuid:slow-2" and disks[1]["used_percent"] is None and disks[1]["total_bytes"] is None
