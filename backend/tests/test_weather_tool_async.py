"""Isolated async non-blocking and contract tests for agent.tools.general.tools.get_weather_handler.

Uses an ephemeral local loopback (127.0.0.1:0) fake upstream — zero outbound network traffic.
Verifies:
- Event-loop responsiveness (heartbeat + concurrent lightweight async requests) during slow HTTP waits.
- Prompt task cancellation without leaked blocking waits.
- Exact preservation of production URLs, timeouts (5/5/10/12/15s), trust_env=False, and output contracts
  across success and failure paths (city, lat/lon, public IP, private IP, current, forecast, archive, HTTP 500, invalid JSON).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Tuple

import httpx
import pytest

from agent.tools.general import tools as general_tools


class _LoopbackInterceptTransport(httpx.AsyncBaseTransport):
    """Records exact outgoing URL + timeout and redirects traffic to 127.0.0.1:<port>."""

    def __init__(self, port: int, verify: Any) -> None:
        self.port = port
        self._inner = httpx.AsyncHTTPTransport(verify=verify)
        self.recorded: List[Dict[str, Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        timeout_ext = request.extensions.get("timeout", {})
        self.recorded.append(
            {
                "method": request.method,
                "url": str(request.url),
                "scheme": request.url.scheme,
                "host": request.url.host,
                "path": request.url.path,
                "query": request.url.query.decode("utf-8"),
                "timeout": dict(timeout_ext) if isinstance(timeout_ext, dict) else timeout_ext,
            }
        )
        local_url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        rewritten = httpx.Request(
            method=request.method,
            url=local_url,
            headers=request.headers,
            content=request.content,
            extensions=request.extensions,
        )
        return await self._inner.handle_async_request(rewritten)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _start_fake_upstream(
    responder: Callable[[str, str], Tuple[int, bytes]],
) -> Tuple[ThreadingHTTPServer, int]:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            status, body = responder(parsed.path, parsed.query)
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _patch_loopback_client(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> List[_LoopbackInterceptTransport]:
    transports: List[_LoopbackInterceptTransport] = []

    async def _factory() -> httpx.AsyncClient:
        ctx = await general_tools._get_weather_ssl_context()
        transport = _LoopbackInterceptTransport(port, verify=ctx)
        transports.append(transport)
        return httpx.AsyncClient(
            trust_env=False,
            follow_redirects=True,
            verify=ctx,
            transport=transport,
        )

    monkeypatch.setattr(general_tools, "_create_http_client", _factory)
    return transports


def test_weather_handler_does_not_block_event_loop_on_slow_upstream(monkeypatch: pytest.MonkeyPatch):
    def responder(path: str, query: str) -> Tuple[int, bytes]:
        time.sleep(0.12)
        if path == "/v1/search":
            return 200, json.dumps({"results": [{"latitude": 39.9042, "longitude": 116.4074}]}).encode()
        if path == "/v1/forecast":
            return 200, json.dumps(
                {
                    "timezone": "Asia/Shanghai",
                    "current": {
                        "temperature_2m": 15.0,
                        "relative_humidity_2m": 50,
                        "weather_code": 0,
                        "wind_speed_10m": 10.0,
                        "precipitation": 0.0,
                        "time": "2026-12-02T12:00",
                    },
                }
            ).encode()
        return 404, b"{}"

    server, port = _start_fake_upstream(responder)
    transports = _patch_loopback_client(monkeypatch, port)
    try:

        async def _run() -> Tuple[Dict[str, Any], float, int]:
            # Pre-warm cached SSL context once before timing steady-state heartbeat
            await general_tools._get_weather_ssl_context()

            stalls_ms: List[float] = []
            light_ops = 0
            done = False
            stop_hb = False

            async def _heartbeat() -> None:
                interval = 0.005
                prev = time.perf_counter()
                while not stop_hb:
                    await asyncio.sleep(interval)
                    cur = time.perf_counter()
                    stalls_ms.append(max(0.0, (cur - prev - interval) * 1000.0))
                    prev = cur

            async def _light_worker() -> None:
                nonlocal light_ops
                await asyncio.sleep(0.005)
                while not done:
                    await asyncio.sleep(0.01)
                    light_ops += 1

            hb = asyncio.create_task(_heartbeat())
            await asyncio.sleep(0.01)
            w_task = asyncio.create_task(general_tools.get_weather_handler(city="Beijing"))
            lw = asyncio.create_task(_light_worker())
            result = await w_task
            done = True
            await lw
            stop_hb = True
            await hb
            return result, max(stalls_ms) if stalls_ms else 0.0, light_ops

        res, max_stall_ms, light_ops = asyncio.run(_run())
        assert res["success"] is True
        assert res["message"] == "Beijing 当前天气: 晴，气温 15.0°C，湿度 50%，风速 10.0 km/h"
        assert max_stall_ms < 40.0, f"event loop stalled for {max_stall_ms:.1f}ms during weather HTTP wait"
        assert light_ops >= 8, f"expected concurrent light ops to run, got {light_ops}"

        reqs = [r for t in transports for r in t.recorded]
        assert len(reqs) == 2
        assert reqs[0]["scheme"] == "https"
        assert reqs[0]["host"] == "geocoding-api.open-meteo.com"
        assert reqs[0]["path"] == "/v1/search"
        assert reqs[0]["timeout"]["read"] == 5
        assert reqs[1]["scheme"] == "https"
        assert reqs[1]["host"] == "api.open-meteo.com"
        assert reqs[1]["path"] == "/v1/forecast"
        assert reqs[1]["timeout"]["read"] == 10
    finally:
        server.shutdown()
        server.server_close()


def test_weather_handler_cancellation_aborts_promptly(monkeypatch: pytest.MonkeyPatch):
    release = threading.Event()

    def responder(path: str, query: str) -> Tuple[int, bytes]:
        release.wait(timeout=3.0)
        return 200, b"{}"

    server, port = _start_fake_upstream(responder)
    _patch_loopback_client(monkeypatch, port)
    try:

        async def _run() -> float:
            task = asyncio.create_task(general_tools.get_weather_handler(latitude=31.23, longitude=121.47))
            await asyncio.sleep(0.03)
            t0 = time.perf_counter()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return (time.perf_counter() - t0) * 1000.0

        cancel_ms = asyncio.run(_run())
        assert cancel_ms < 150.0, f"cancellation took {cancel_ms:.1f}ms"
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_weather_handler_preserves_urls_timeouts_proxy_isolation_and_contracts(monkeypatch: pytest.MonkeyPatch):
    # Ensure trust_env=False ignores proxy env vars
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    async def _check_client_trust_env() -> bool:
        async with await general_tools._create_http_client() as client:
            return bool(client._trust_env)

    assert asyncio.run(_check_client_trust_env()) is False

    def responder(path: str, query: str) -> Tuple[int, bytes]:
        qs = urllib.parse.parse_qs(query)
        if path.startswith("/json/"):
            ip = path.split("/json/", 1)[1]
            if ip == "8.8.8.8":
                return 200, json.dumps(
                    {
                        "status": "success",
                        "lat": 37.386,
                        "lon": -122.0838,
                        "city": "Mountain View",
                        "regionName": "California",
                        "country": "United States",
                    }
                ).encode()
            return 200, json.dumps({"status": "fail"}).encode()
        if path == "/v1/search":
            name = (qs.get("name") or [""])[0]
            if name == "NoSuchCity":
                return 200, json.dumps({"results": []}).encode()
            if name == "BrokenUpstream":
                return 500, b"internal error"
            return 200, json.dumps({"results": [{"latitude": 35.6762, "longitude": 139.6503}]}).encode()
        if path == "/v1/archive":
            return 200, json.dumps(
                {
                    "timezone": "Asia/Tokyo",
                    "daily": {"time": ["2025-01-01", "2025-01-02"], "temperature_2m_max": [10.0, 11.0]},
                    "hourly": {"time": ["2025-01-01T00:00"], "temperature_2m": [5.0]},
                }
            ).encode()
        if path == "/v1/forecast":
            if "start_date" in qs:
                return 200, json.dumps(
                    {
                        "timezone": "Asia/Tokyo",
                        "current": {"temperature_2m": 18.0},
                        "daily": {"time": ["2099-01-01"], "temperature_2m_max": [20.0]},
                        "hourly": {"time": ["2099-01-01T00:00"], "temperature_2m": [14.0]},
                    }
                ).encode()
            if qs.get("latitude") == ["0.0"]:
                return 200, b"not-valid-json"
            return 200, json.dumps(
                {
                    "timezone": "America/Los_Angeles",
                    "current": {
                        "temperature_2m": 20.5,
                        "relative_humidity_2m": 40,
                        "weather_code": 3,
                        "wind_speed_10m": 5.0,
                        "precipitation": 0.0,
                        "time": "2026-12-02T10:00",
                    },
                }
            ).encode()
        return 404, b"{}"

    server, port = _start_fake_upstream(responder)
    transports = _patch_loopback_client(monkeypatch, port)
    try:

        async def _run() -> None:
            # 1. Public IP geolocation + current weather
            r_ip = await general_tools.get_weather_handler(client_ip="8.8.8.8")
            assert r_ip["success"] is True
            assert r_ip["result"]["location"] == "Mountain View, California, United States"
            assert "多云" in r_ip["message"]

            # 2. Private IP fails locally without calling upstream
            before_count = sum(len(t.recorded) for t in transports)
            r_priv = await general_tools.get_weather_handler(client_ip="127.0.0.1")
            assert r_priv["success"] is False
            assert "无法根据网络位置定位" in r_priv["error"]
            assert sum(len(t.recorded) for t in transports) == before_count

            # 3. Past date range -> archive endpoint (timeout=15), default daily only (hourly stripped)
            r_arch = await general_tools.get_weather_handler(
                city="Tokyo", start_date="2025-01-01", end_date="2025-01-02"
            )
            assert r_arch["success"] is True
            assert "daily" in r_arch["result"]
            assert "hourly" not in r_arch["result"]
            assert "共 2 天" in r_arch["message"]

            # 4. Future date range -> forecast endpoint (timeout=12), hourly + include_current
            r_fc = await general_tools.get_weather_handler(
                latitude=35.6762,
                longitude=139.6503,
                start_date="2099-01-01",
                end_date="2099-01-01",
                include_current=True,
                daily=True,
                hourly=True,
            )
            assert r_fc["success"] is True
            assert "current" in r_fc["result"]
            assert "daily" in r_fc["result"]
            assert "hourly" in r_fc["result"]

            # 5. Failure paths: city not found, HTTP 500, invalid JSON, bad IP lookup, bad coords
            r_nf = await general_tools.get_weather_handler(city="NoSuchCity")
            assert r_nf["success"] is False
            assert "NoSuchCity" in r_nf["error"]

            r_500 = await general_tools.get_weather_handler(city="BrokenUpstream")
            assert r_500["success"] is False
            assert "BrokenUpstream" in r_500["error"]

            r_bad_json = await general_tools.get_weather_handler(latitude=0.0, longitude=0.0)
            assert r_bad_json["success"] is False
            assert "当前天气失败" in r_bad_json["error"]

            r_bad_ip = await general_tools.get_weather_handler(client_ip="1.1.1.1")
            assert r_bad_ip["success"] is False
            assert "无法根据网络位置定位" in r_bad_ip["error"]

            r_bad_coord = await general_tools.get_weather_handler(
                latitude="bad", longitude="coord"  # type: ignore[arg-type]
            )
            assert r_bad_coord["success"] is False
            assert "经纬度格式无效" in r_bad_coord["error"]

        asyncio.run(_run())

        all_reqs = [r for t in transports for r in t.recorded]
        by_path = {r["path"]: r for r in all_reqs}
        assert by_path["/json/8.8.8.8"]["scheme"] == "http"
        assert by_path["/json/8.8.8.8"]["host"] == "ip-api.com"
        assert by_path["/json/8.8.8.8"]["timeout"]["read"] == 5
        assert by_path["/v1/archive"]["scheme"] == "https"
        assert by_path["/v1/archive"]["host"] == "archive-api.open-meteo.com"
        assert by_path["/v1/archive"]["timeout"]["read"] == 15
        forecast_range_reqs = [r for r in all_reqs if r["path"] == "/v1/forecast" and "start_date=" in r["query"]]
        assert len(forecast_range_reqs) == 1
        assert forecast_range_reqs[0]["timeout"]["read"] == 12
    finally:
        server.shutdown()
        server.server_close()
