import asyncio

from agent.tools.performance_sessions import (
    CreatePerformanceSession,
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


def test_background_session_reuses_views_and_cancels_pending_rpc():
    async def exercise():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def access(*_):
            return "online"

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
            return "unavailable" if revoked else "online"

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

        def load_record(_redis, user, device):
            assert (user, device) == (grantee_id, device_id)
            if not revoked:
                return {"capabilities": ["executor.performance.window.v1"]}

        async def dispatch(**kwargs):
            assert kwargs["user_id"] == grantee_id
            assert kwargs["device_id"] == device_id
            assert kwargs["tool_name"] == "local_performance_read_window"
            assert kwargs["ephemeral"] is True
            assert not kwargs.get("conversation_id")
            requested.set()
            return window("boot", 1).model_dump()

        monkeypatch.setattr(server._xshare, "load_record", load_record)
        monkeypatch.setattr(server, "_executor_online_state", lambda _: {"online": True})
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
