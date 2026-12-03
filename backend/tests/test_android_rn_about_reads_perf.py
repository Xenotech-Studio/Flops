"""Isolated differential, command-count, contract, and concurrency tests for android, resource_node_app, and about public read routes."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Dict, List

import httpx
import pytest
import redis as redis_lib
from fastapi import FastAPI, HTTPException

from subsystems.releasing_system import about, android, cli, resource_node_app
from subsystems.releasing_system.catalog import CORE_RELEASE_META_VERSIONS_SET, core_meta_key


class _CountingRedisProxy:
    def __init__(self, inner: Any, *, delay_s: float = 0.0) -> None:
        self._inner = inner
        self.delay_s = delay_s
        self.calls: List[str] = []
        self.tids: List[int] = []

    def reset(self) -> None:
        self.calls.clear()
        self.tids.clear()

    def _record(self, cmd: str) -> None:
        self.calls.append(cmd)
        self.tids.append(threading.get_ident())
        if self.delay_s > 0:
            time.sleep(self.delay_s)

    def smembers(self, key: str) -> Any:
        self._record("SMEMBERS")
        return self._inner.smembers(key)

    def exists(self, key: str) -> Any:
        self._record("EXISTS")
        return self._inner.exists(key)

    def get(self, key: str) -> Any:
        self._record("GET")
        return self._inner.get(key)

    def mget(self, keys: List[str]) -> Any:
        self._record("MGET")
        return self._inner.mget(keys)


class _MinimalNoMgetRedis:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def smembers(self, key: str) -> Any:
        return self._inner.smembers(key)

    def exists(self, key: str) -> Any:
        return self._inner.exists(key)

    def get(self, key: str) -> Any:
        return self._inner.get(key)


def _seed_all(r: Any) -> None:
    r.flushdb()
    for cv in ("0.7.0", "0.7.1", "0.7.2"):
        r.sadd(CORE_RELEASE_META_VERSIONS_SET, cv)
        r.set(core_meta_key(cv), json.dumps({"version": cv, "changelog_json": json.dumps([f"Core {cv}"])}))

    # Android releases: 1.0.1 closed, 1.0.2..1.0.10 published (1.0.10 > 1.0.9 numeric!), 1.0.11 draft, plus closed-only & dangling
    for v in range(1, 12):
        ver = f"1.0.{v}"
        rec = {
            "version": ver,
            "filename": "FlopsMobile-shared.apk" if v in (1, 5, 10, 11) else f"FlopsMobile-{ver}.apk",
            "cos_url": f"https://cos.example/android/{ver}.apk1",
            "size": 1000 + v,
            "published": 2 <= v <= 10,
            "closed": v == 1,
            "uploaded_at": f"2026-12-02T{v:02d}:00:00Z",
        }
        r.sadd("android_releases", ver)
        r.set(android._release_key(ver), json.dumps(rec))
    r.sadd("android_releases", "0.0.1")
    r.set(
        android._release_key("0.0.1"),
        json.dumps({"version": "0.0.1", "filename": "closed-only.apk", "cos_url": "https://cos.example/c",
                    "published": False, "closed": True}),
    )
    r.sadd("android_releases", "0.0.2")
    r.set(
        android._release_key("0.0.2"),
        json.dumps({"version": "0.0.2", "filename": "draft-only.apk", "cos_url": "https://cos.example/d",
                    "published": False, "closed": False}),
    )
    r.sadd("android_releases", "9.9.9")  # dangling
    r.sadd("android_releases", "   ")    # blank

    # ResourceNode app releases: win32 + darwin (complete & incomplete) + closed-only + dangling + malformed
    for v in range(1, 8):
        ver = f"0.4.{v}"
        r.sadd("resource_node_releases", f"{ver}:win32")
        r.set(
            resource_node_app._release_key(ver, "win32"),
            json.dumps({
                "version": ver, "platform": "win32",
                "filename": "FlopsResourceNode-shared.exe" if v in (1, 5, 6, 7) else f"FlopsResourceNode-{ver}.exe",
                "cos_url": f"https://cos.example/rn/{ver}/win.exe",
                "sha512": f"sha-win-{ver}", "size": 5000 + v,
                "published": 2 <= v <= 6, "closed": v == 1,
                "uploaded_at": f"2026-12-02T{v:02d}:00:00Z",
                "bundled_core_version": "0.7.1",
                "artifact_changelog_json": json.dumps([f"RN win {ver}"]),
            }),
        )
        # Darwin: 0.4.7 is published but INCOMPLETE (missing dmg) -> must be skipped by latest-mac.yml & list_releases!
        mac_rec: Dict[str, Any] = {
            "version": ver, "platform": "darwin",
            "filename": f"FlopsResourceNode-{ver}.zip",
            "cos_url": f"https://cos.example/rn/{ver}/mac.zip",
            "sha512": f"sha-mac-{ver}", "size": 6000 + v,
            "published": 2 <= v <= 7, "closed": v == 1,
            "uploaded_at": f"2026-12-02T{v:02d}:30:00Z",
            "bundled_core_version": "0.7.1",
            "artifact_changelog_json": json.dumps([f"RN mac {ver}"]),
        }
        if v != 7:
            mac_rec["filename_dmg"] = f"FlopsResourceNode-{ver}.dmg"
            mac_rec["cos_url_dmg"] = f"https://cos.example/rn/{ver}/mac.dmg"
        r.sadd("resource_node_releases", f"{ver}:darwin")
        r.set(resource_node_app._release_key(ver, "darwin"), json.dumps(mac_rec))
    r.sadd("resource_node_releases", "0.0.1:win32")
    r.set(
        resource_node_app._release_key("0.0.1", "win32"),
        json.dumps({"version": "0.0.1", "platform": "win32", "filename": "rn-closed.exe",
                    "cos_url": "https://cos.example/rnc", "published": False, "closed": True}),
    )
    r.sadd("resource_node_releases", "9.9.9:win32")  # dangling
    r.sadd("resource_node_releases", "no-colon")

    # Desktop + CLI records for /api/about/components
    r.sadd("desktop_releases", "0.6.1:win32")
    r.set(
        "desktop_release:0.6.1:win32",
        json.dumps({"version": "0.6.1", "platform": "win32", "published": True,
                    "artifact_changelog_json": json.dumps(["Desktop 0.6.1"])}),
    )
    r.sadd(cli.CLI_RELEASES_SET, "0.6.2:linux-x64")
    r.set(
        cli._cli_key("0.6.2", "linux-x64"),
        json.dumps({"version": "0.6.2", "variant": "linux-x64", "published": True,
                    "artifact_changelog_json": json.dumps(["CLI 0.6.2"])}),
    )


def test_android_and_rn_app_batch_reads_command_counts_and_fallback() -> None:
    r = redis_lib.Redis(db=7, decode_responses=True)
    _seed_all(r)
    proxy = _CountingRedisProxy(r)
    no_mget = _MinimalNoMgetRedis(r)

    # Android: latest, download, list all use 2 cmds (1 SMEMBERS + 1 MGET) & match fallback
    proxy.reset()
    latest = android.get_latest_release(proxy)
    assert latest is not None and latest["version"] == "1.0.10"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert latest == android.get_latest_release(no_mget)

    proxy.reset()
    url = android.get_download_url(proxy, "FlopsMobile-shared.apk")
    assert url == "https://cos.example/android/1.0.10.apk1"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert url == android.get_download_url(no_mget, "FlopsMobile-shared.apk")
    assert android.get_download_url(proxy, "draft-only.apk") == "https://cos.example/d"
    assert android.get_download_url(proxy, "../evil.apk") is None
    with pytest.raises(HTTPException) as exc_410:
        android.get_download_url(proxy, "closed-only.apk")
    assert exc_410.value.status_code == 410

    proxy.reset()
    a_rows = android.list_releases(proxy)
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert a_rows == android.list_releases(no_mget)
    assert a_rows[0]["version"] == "1.0.11" and a_rows[1]["version"] == "1.0.10"

    # ResourceNode app: latest.yml (win32 + darwin complete check), download (zip/dmg), list (3 cmds + core_changelog copies)
    proxy.reset()
    yml_mac = resource_node_app.get_latest_yml_content(proxy, "darwin")
    assert "version: 0.4.6" in yml_mac and "isAdminRightsRequired: false" in yml_mac
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert yml_mac == resource_node_app.get_latest_yml_content(no_mget, "darwin")

    proxy.reset()
    yml_win = resource_node_app.get_latest_yml_content(proxy, "win32")
    assert "version: 0.4.6" in yml_win and "isAdminRightsRequired: true" in yml_win
    assert proxy.calls == ["SMEMBERS", "MGET"]

    proxy.reset()
    assert resource_node_app.get_download_url(proxy, "FlopsResourceNode-shared.exe") == "https://cos.example/rn/0.4.6/win.exe"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert resource_node_app.get_download_url(proxy, "FlopsResourceNode-0.4.6.dmg") == "https://cos.example/rn/0.4.6/mac.dmg"
    assert resource_node_app.get_download_url(proxy, "FlopsResourceNode-0.4.6.zip") == "https://cos.example/rn/0.4.6/mac.zip"
    with pytest.raises(HTTPException) as rn_410:
        resource_node_app.get_download_url(proxy, "rn-closed.exe")
    assert rn_410.value.status_code == 410

    proxy.reset()
    rn_rows = resource_node_app.list_releases(proxy)
    assert proxy.calls == ["SMEMBERS", "MGET", "MGET"]
    assert rn_rows == resource_node_app.list_releases(no_mget)
    assert not any(row["version"] == "0.4.7" and row["platform"] == "darwin" for row in rn_rows)
    mac_row = next(row for row in rn_rows if row["version"] == "0.4.6" and row["platform"] == "darwin")
    assert mac_row["cos_url"] == "https://cos.example/rn/0.4.6/mac.dmg"
    core_rows = [row for row in rn_rows if row.get("bundled_core_version") == "0.7.1"]
    assert len(core_rows) >= 2
    assert core_rows[0]["core_changelog"] == ["Core 0.7.1"]
    assert core_rows[0]["core_changelog"] is not core_rows[1]["core_changelog"]


def test_public_android_rn_app_and_about_routes_contracts_and_slow_redis_concurrency() -> None:
    r = redis_lib.Redis(db=7, decode_responses=True)
    _seed_all(r)

    async def _run() -> None:
        proxy = _CountingRedisProxy(r, delay_s=0.0)
        app = FastAPI()
        app.state.redis_user = proxy
        android.register_android_update_routes(app, lambda: "u", lambda *a, **k: "")
        resource_node_app.register_resource_node_release_routes(app, lambda: "u", lambda *a, **k: "")
        about.register_about_components_routes(app)

        @app.get("/ping")
        async def ping() -> Dict[str, bool]:
            return {"ok": True}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as client:
            # Android routes
            proxy.reset()
            lat = await client.get("/api/android-update/latest")
            assert lat.status_code == 200 and lat.json()["version"] == "1.0.10"
            assert proxy.calls == ["SMEMBERS", "MGET"]

            proxy.reset()
            rels = await client.get("/api/android-update/releases")
            assert rels.status_code == 200 and len(rels.json()) == 9
            assert all("cos_url" not in item for item in rels.json())
            assert proxy.calls == ["SMEMBERS", "MGET"]

            assert (await client.get("/api/android-update/not-apk.txt")).status_code == 400
            dl = await client.get("/api/android-update/FlopsMobile-shared.apk")
            assert dl.status_code == 302 and "1.0.10" in dl.headers["location"]
            assert (await client.get("/api/android-update/closed-only.apk")).status_code == 410
            assert (await client.get("/api/android-update/missing.apk")).status_code == 404

            # ResourceNode app routes
            proxy.reset()
            assert (await client.get("/api/resource-node-update/latest.yml")).status_code == 200
            assert proxy.calls == ["SMEMBERS", "MGET"]
            assert (await client.get("/api/resource-node-update/latest-mac.yml")).status_code == 200

            proxy.reset()
            rn_rels = await client.get("/api/resource-node-update/releases?platform=darwin")
            assert rn_rels.status_code == 200
            assert all(item["platform"] == "darwin" and "cos_url" not in item and "cos_url_dmg" not in item for item in rn_rels.json())
            assert proxy.calls == ["SMEMBERS", "MGET", "MGET"]

            rn_dl = await client.get("/api/resource-node-update/FlopsResourceNode-0.4.6.dmg")
            assert rn_dl.status_code == 302 and rn_dl.headers["location"].endswith("/mac.dmg")
            assert (await client.get("/api/resource-node-update/rn-closed.exe")).status_code == 410

            # About components route
            ab = await client.get("/api/about/components")
            assert ab.status_code == 200
            body = ab.json()
            assert body["desktop"] == {"latest_version": "0.6.1", "changelog": ["Desktop 0.6.1"]}
            assert body["cli"] == {"latest_version": "0.6.2", "changelog": ["CLI 0.6.2"]}
            assert body["core"] == {"latest_version": "0.7.2", "changelog": ["Core 0.7.2"]}

            # Slow Redis (35ms RTT): concurrent requests to all 3 route families + /ping + heartbeat
            proxy.delay_s = 0.035
            proxy.reset()
            loop_tid = threading.get_ident()
            intervals: List[float] = []
            stop = False

            async def heartbeat() -> None:
                prev = time.perf_counter()
                while not stop:
                    await asyncio.sleep(0.005)
                    now = time.perf_counter()
                    intervals.append((now - prev) * 1000.0)
                    prev = now

            hb_task = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.005)
            t1 = asyncio.create_task(client.get("/api/android-update/releases"))
            t2 = asyncio.create_task(client.get("/api/resource-node-update/releases"))
            t3 = asyncio.create_task(client.get("/api/about/components"))
            await asyncio.sleep(0.015)
            t_ping = time.perf_counter()
            ping_resp = await client.get("/ping")
            ping_ms = (time.perf_counter() - t_ping) * 1000.0
            r1, r2, r3 = await asyncio.gather(t1, t2, t3)
            stop = True
            await hb_task

            assert ping_resp.status_code == 200
            assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200
            assert ping_ms < 40.0, f"concurrent /ping stalled for {ping_ms:.1f}ms"
            assert max(intervals) < 45.0, f"event loop stalled for {max(intervals):.1f}ms"
            assert proxy.tids and all(tid != loop_tid for tid in proxy.tids)

    asyncio.run(_run())
