"""Isolated differential, command-count, error-contract, and slow-Redis heartbeat tests
for user_prefs_system boot-time read-only routes:
  - GET /api/user/timezone
  - GET /api/user/layout-preferences
  - GET /api/user/me/my-applets
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List

import httpx
import pytest
import redis
from fastapi import FastAPI

from infra import redis_clients
from infra.time_policy import USER_TIME_ZONE_KEY, get_user_time_zone
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.user_prefs_system import api as prefs_api


def _legacy_read_json_pref(r: Any, key: str, default: Dict[str, Any]) -> Dict[str, Any]:
    if r.exists(key):
        try:
            return json.loads(r.get(key))
        except Exception:
            pass
    return dict(default)


class _CountingRedisProxy:
    """Wraps an isolated test Redis handle to count commands, detect any writes, and inject RTT."""

    def __init__(self, inner: Any, *, delay_sec: float = 0.0) -> None:
        self._inner = inner
        self._delay_sec = delay_sec
        self.counts: Dict[str, int] = {"exists": 0, "get": 0, "writes": 0}

    def reset(self) -> None:
        for k in self.counts:
            self.counts[k] = 0

    def _sleep(self) -> None:
        if self._delay_sec > 0:
            time.sleep(self._delay_sec)

    def exists(self, key: str) -> int:
        self.counts["exists"] += 1
        self._sleep()
        return int(self._inner.exists(key))

    def get(self, key: str) -> Any:
        self.counts["get"] += 1
        self._sleep()
        return self._inner.get(key)

    def set(self, *args: Any, **kwargs: Any) -> Any:
        self.counts["writes"] += 1
        return self._inner.set(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        self.counts["writes"] += 1
        return self._inner.delete(*args, **kwargs)


def test_user_prefs_reads_differential_command_counts_and_edge_cases(monkeypatch: Any) -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()

    # User A: valid populated preferences
    r.set(USER_TIME_ZONE_KEY.format(user_id="u-a"), "America/Los_Angeles")
    r.set("user_layout_preferences:u-a", json.dumps({"sidebar_width": 320, "theme": "dark"}))
    r.set("user_my_applets:u-a", json.dumps({"my_applets": [{"appId": "a1", "baseId": "b1"}]}))

    # User B: malformed JSON + empty string + invalid timezone
    r.set(USER_TIME_ZONE_KEY.format(user_id="u-b"), "Mars/Olympus_Mons")
    r.set("user_layout_preferences:u-b", "{broken-json")
    r.set("user_my_applets:u-b", "")

    # User C: WRONGTYPE corrupted keys in real Redis
    r.hset("user_layout_preferences:u-c", "k", "v")
    r.sadd("user_my_applets:u-c", "not-a-string")

    # User D: completely missing keys (new user)

    proxy = _CountingRedisProxy(r)
    monkeypatch.setattr(redis_clients, "redis_client_user", proxy)

    uid_box = {"v": "u-a"}
    app = FastAPI()
    app.include_router(prefs_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: uid_box["v"]

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for uid in ("u-a", "u-b", "u-c", "u-d"):
                uid_box["v"] = uid

                # 1. GET /api/user/timezone
                proxy.reset()
                resp_tz = await client.get("/api/user/timezone")
                assert resp_tz.status_code == 200
                expected_tz = get_user_time_zone(r, uid)
                assert resp_tz.json() == {"time_zone": expected_tz, "timeZone": expected_tz}
                assert proxy.counts == {"exists": 0, "get": 1, "writes": 0}

                # 2. GET /api/user/layout-preferences
                proxy.reset()
                resp_lp = await client.get("/api/user/layout-preferences")
                assert resp_lp.status_code == 200
                assert resp_lp.json() == _legacy_read_json_pref(r, f"user_layout_preferences:{uid}", {})
                assert proxy.counts == {"exists": 0, "get": 1, "writes": 0}

                # 3. GET /api/user/me/my-applets
                proxy.reset()
                resp_ma = await client.get("/api/user/me/my-applets")
                assert resp_ma.status_code == 200
                assert resp_ma.json() == _legacy_read_json_pref(
                    r, f"user_my_applets:{uid}", {"my_applets": []}
                )
                assert proxy.counts == {"exists": 0, "get": 1, "writes": 0}

            # Verify decode_responses=False (bytes) compatibility
            r_bytes = redis.Redis(db=7, decode_responses=False)
            bytes_proxy = _CountingRedisProxy(r_bytes)
            monkeypatch.setattr(redis_clients, "redis_client_user", bytes_proxy)
            uid_box["v"] = "u-a"
            assert (await client.get("/api/user/timezone")).json()["time_zone"] == "America/Los_Angeles"
            assert (await client.get("/api/user/layout-preferences")).json() == {"sidebar_width": 320, "theme": "dark"}
            assert (await client.get("/api/user/me/my-applets")).json() == {
                "my_applets": [{"appId": "a1", "baseId": "b1"}]
            }
            assert bytes_proxy.counts == {"exists": 0, "get": 3, "writes": 0}

            # Verify 503 when Redis not ready
            monkeypatch.setattr(redis_clients, "redis_client_user", None)
            for path in ("/api/user/timezone", "/api/user/layout-preferences", "/api/user/me/my-applets"):
                resp_503 = await client.get(path)
                assert resp_503.status_code == 503

    asyncio.run(_run())


def test_user_prefs_reads_preserve_connection_error_and_auth_gate(monkeypatch: Any) -> None:
    class _DownRedis:
        def get(self, _k: str) -> Any:
            raise redis.ConnectionError("redis unreachable")

    # ConnectionError propagates on _read_json_pref (parity with legacy r.exists raising outside try)
    with pytest.raises(redis.ConnectionError):
        prefs_api._read_json_pref(_DownRedis(), "user_layout_preferences:u1", dict)

    # Auth dependency remains enforced when not overridden (no auth bypass)
    monkeypatch.setattr(redis_clients, "redis_client_user", _DownRedis())
    app = FastAPI()
    app.include_router(prefs_api.router)

    async def _check_auth() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for path in ("/api/user/timezone", "/api/user/layout-preferences", "/api/user/me/my-applets"):
                resp = await client.get(path)
                assert resp.status_code in (401, 403)

    asyncio.run(_check_auth())


def test_user_prefs_boot_burst_slow_redis_heartbeat(monkeypatch: Any) -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()
    r.set(USER_TIME_ZONE_KEY.format(user_id="u-boot"), "Asia/Tokyo")
    r.set("user_layout_preferences:u-boot", json.dumps({"sidebar_width": 280}))
    r.set("user_my_applets:u-boot", json.dumps({"my_applets": [{"appId": "x", "baseId": "y"}]}))

    slow_proxy = _CountingRedisProxy(r, delay_sec=0.04)  # 40ms simulated RTT per command
    monkeypatch.setattr(redis_clients, "redis_client_user", slow_proxy)

    app = FastAPI()
    app.include_router(prefs_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: "u-boot"

    async def _run() -> Dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ticks: List[float] = []
            stop = asyncio.Event()

            async def _ticker() -> None:
                while not stop.is_set():
                    ticks.append(time.perf_counter())
                    await asyncio.sleep(0.005)

            tt = asyncio.create_task(_ticker())
            await asyncio.sleep(0.015)

            t0 = time.perf_counter()
            r_tz, r_lp, r_ma = await asyncio.gather(
                client.get("/api/user/timezone"),
                client.get("/api/user/layout-preferences"),
                client.get("/api/user/me/my-applets"),
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            await asyncio.sleep(0.015)
            stop.set()
            await tt

            assert r_tz.status_code == 200 and r_tz.json()["time_zone"] == "Asia/Tokyo"
            assert r_lp.status_code == 200 and r_lp.json() == {"sidebar_width": 280}
            assert r_ma.status_code == 200 and r_ma.json() == {"my_applets": [{"appId": "x", "baseId": "y"}]}
            assert slow_proxy.counts == {"exists": 0, "get": 3, "writes": 0}

            gaps_ms = [(ticks[i] - ticks[i - 1]) * 1000.0 for i in range(1, len(ticks))]
            return {"elapsed_ms": elapsed_ms, "max_gap_ms": max(gaps_ms) if gaps_ms else 0.0, "ticks": len(ticks)}

    stats = asyncio.run(_run())
    # All 3 slow 40ms Redis reads execute concurrently in threads (~40-65ms wall, <35ms loop gap)
    assert stats["ticks"] >= 6
    assert stats["max_gap_ms"] < 35.0, f"Event loop stalled for {stats['max_gap_ms']:.2f}ms"
    assert stats["elapsed_ms"] < 120.0, f"Concurrent 3-route boot burst serialized: {stats['elapsed_ms']:.2f}ms"
