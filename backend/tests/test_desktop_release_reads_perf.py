"""Isolated Redis batching, contract, and event-loop tests for desktop auto-update read routes.

Covers the public read-only desktop release entry family in releasing_system.desktop:
- GET /api/desktop-update/latest.yml
- GET /api/desktop-update/latest-mac.yml
- GET /api/desktop-update-mac-x64/latest-mac.yml
- GET /api/desktop-update/releases
- GET /api/desktop-update/{filename:path}
- GET /api/desktop-update-mac-x64/{filename:path}
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Set

import httpx
import pytest
import redis
from fastapi import FastAPI, HTTPException

from subsystems.releasing_system import desktop as desktop_mod


class _CountingFakeRedis:
    def __init__(self, *, rtt_s: float = 0.0) -> None:
        self.rtt_s = rtt_s
        self.kv: Dict[str, bytes] = {}
        self.sets: Dict[str, Set[bytes]] = {}
        self.counts: Dict[str, int] = {"smembers": 0, "exists": 0, "get": 0, "mget": 0}

    def _delay(self) -> None:
        if self.rtt_s > 0:
            time.sleep(self.rtt_s)

    def smembers(self, key: str) -> Set[bytes]:
        self.counts["smembers"] += 1
        self._delay()
        return set(self.sets.get(key, set()))

    def exists(self, key: str) -> int:
        self.counts["exists"] += 1
        self._delay()
        return 1 if key in self.kv else 0

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        self._delay()
        return self.kv.get(key)

    def mget(self, keys: List[str]) -> List[Optional[bytes]]:
        self.counts["mget"] += 1
        self._delay()
        return [self.kv.get(k) for k in keys]


class _GetOnlyFakeRedis:
    """Minimal Redis stub without mget, verifying fallback path."""

    def __init__(self) -> None:
        self.kv: Dict[str, bytes] = {}
        self.sets: Dict[str, Set[bytes]] = {}

    def smembers(self, key: str) -> Set[bytes]:
        return set(self.sets.get(key, set()))

    def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    def get(self, key: str) -> Optional[bytes]:
        return self.kv.get(key)


def _seed_release_fixture() -> tuple[Set[bytes], Dict[str, bytes]]:
    members: Set[bytes] = {
        b"malformed_no_colon",
        b"0.0.1:win32",  # dangling set member (key missing)
        b"0.1.0:win32",
        b"0.2.0:win32",
        b"0.3.0:win32",  # unpublished draft
        b"0.4.0:win32",  # closed
        b"0.1.0:darwin-arm64",  # complete published
        b"0.2.0:darwin-arm64",  # incomplete (missing dmg)
        b"0.2.1:darwin-arm64",  # complete published (latest arm64)
        b"0.1.5:darwin-x64",  # complete published
    }
    kv: Dict[str, bytes] = {
        "core_release_meta:1.0.0": json.dumps(
            {"version": "1.0.0", "changelog_json": json.dumps(["Core 1.0 fix"])}
        ).encode("utf-8"),
        "core_release_meta:bad": b"not-json",
        "desktop_release:0.1.0:win32": json.dumps(
            {
                "version": "0.1.0",
                "platform": "win32",
                "filename": "FlopsDesktop-shared.exe",
                "cos_url": "https://cdn.example/win-0.1.0.exe",
                "sha512": "sha-w1",
                "size": 100,
                "published": True,
                "closed": False,
                "uploaded_at": "2026-11-01T00:00:00Z",
                "bundled_core_version": "1.0.0",
                "artifact_changelog_json": json.dumps(["win 0.1.0"]),
            }
        ).encode("utf-8"),
        "desktop_release:0.2.0:win32": json.dumps(
            {
                "version": "0.2.0",
                "platform": "win32",
                "filename": "FlopsDesktop-shared.exe",
                "cos_url": "https://cdn.example/win-0.2.0.exe",
                "sha512": "sha-w2",
                "size": 200,
                "published": True,
                "closed": False,
                "uploaded_at": "2026-11-10T00:00:00Z",
                "bundled_core_version": "1.0.0",
                "artifact_changelog_json": "invalid-json",
            }
        ).encode("utf-8"),
        "desktop_release:0.3.0:win32": json.dumps(
            {
                "version": "0.3.0",
                "platform": "win32",
                "filename": "FlopsDesktop-draft.exe",
                "cos_url": "https://cdn.example/win-0.3.0.exe",
                "sha512": "sha-w3",
                "size": 300,
                "published": False,
                "closed": False,
                "uploaded_at": "2026-11-12T00:00:00Z",
                "bundled_core_version": "missing-core",
            }
        ).encode("utf-8"),
        "desktop_release:0.4.0:win32": json.dumps(
            {
                "version": "0.4.0",
                "platform": "win32",
                "filename": "FlopsDesktop-closed.exe",
                "cos_url": "https://cdn.example/win-0.4.0.exe",
                "sha512": "sha-w4",
                "size": 400,
                "published": False,
                "closed": True,
                "close_reason": "recalled",
                "uploaded_at": "2026-11-15T00:00:00Z",
                "bundled_core_version": "bad",
            }
        ).encode("utf-8"),
        "desktop_release:0.1.0:darwin-arm64": json.dumps(
            {
                "version": "0.1.0",
                "platform": "darwin-arm64",
                "filename": "FlopsDesktop-0.1.0-arm64.zip",
                "cos_url": "https://cdn.example/mac-0.1.0.zip",
                "filename_dmg": "FlopsDesktop-0.1.0-arm64.dmg",
                "cos_url_dmg": "https://cdn.example/mac-0.1.0.dmg",
                "sha512": "sha-m1",
                "size": 110,
                "published": True,
                "closed": False,
                "uploaded_at": "2026-11-02T00:00:00Z",
                "bundled_core_version": "1.0.0",
            }
        ).encode("utf-8"),
        "desktop_release:0.2.0:darwin-arm64": json.dumps(
            {
                "version": "0.2.0",
                "platform": "darwin-arm64",
                "filename": "FlopsDesktop-0.2.0-arm64.zip",
                "cos_url": "https://cdn.example/mac-0.2.0.zip",
                "filename_dmg": "",
                "cos_url_dmg": "",
                "sha512": "sha-m2",
                "size": 210,
                "published": True,
                "closed": False,
                "uploaded_at": "2026-11-09T00:00:00Z",
            }
        ).encode("utf-8"),
        "desktop_release:0.2.1:darwin-arm64": json.dumps(
            {
                "version": "0.2.1",
                "platform": "darwin-arm64",
                "filename": "FlopsDesktop-0.2.1-arm64.zip",
                "cos_url": "https://cdn.example/mac-0.2.1.zip",
                "filename_dmg": "FlopsDesktop-0.2.1-arm64.dmg",
                "cos_url_dmg": "https://cdn.example/mac-0.2.1.dmg",
                "sha512": "sha-m3",
                "size": 220,
                "published": True,
                "closed": False,
                "uploaded_at": "2026-11-11T00:00:00Z",
                "release_date": "2026-11-11T00:00:00Z",
            }
        ).encode("utf-8"),
        "desktop_release:0.1.5:darwin-x64": json.dumps(
            {
                "version": "0.1.5",
                "platform": "darwin-x64",
                "filename": "FlopsDesktop-0.1.5-x64.zip",
                "cos_url": "https://cdn.example/mac-0.1.5-x64.zip",
                "filename_dmg": "FlopsDesktop-0.1.5-x64.dmg",
                "cos_url_dmg": "https://cdn.example/mac-0.1.5-x64.dmg",
                "sha512": "sha-x64",
                "size": 150,
                "published": True,
                "closed": False,
                "uploaded_at": "2026-11-05T00:00:00Z",
            }
        ).encode("utf-8"),
    }
    return members, kv


def test_desktop_read_queries_batch_redis_and_preserve_filtering_sorting_and_missing_keys(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)
    members, kv = _seed_release_fixture()
    fake = _CountingFakeRedis()
    fake.sets["desktop_releases"] = set(members)
    fake.kv.update(kv)

    # 1. get_latest_yml_content: 1 SMEMBERS + 1 MGET; skips closed, draft, incomplete, missing
    yml_win = desktop_mod.get_latest_yml_content(fake, desktop_mod.PLATFORM_WIN32)
    assert fake.counts == {"smembers": 1, "exists": 0, "get": 0, "mget": 1}
    assert "version: 0.2.0" in yml_win
    assert "url: FlopsDesktop-shared.exe" in yml_win
    assert "isAdminRightsRequired: true" in yml_win

    fake.counts = {"smembers": 0, "exists": 0, "get": 0, "mget": 0}
    yml_mac = desktop_mod.get_latest_yml_content(fake, desktop_mod.PLATFORM_DARWIN_ARM64)
    assert fake.counts == {"smembers": 1, "exists": 0, "get": 0, "mget": 1}
    assert "version: 0.2.1" in yml_mac
    assert "url: FlopsDesktop-0.2.1-arm64.zip" in yml_mac
    assert "isAdminRightsRequired: false" in yml_mac

    # 2. get_download_url: 1 SMEMBERS + 1 MGET; highest published wins, dmg supported, closed -> 410
    fake.counts = {"smembers": 0, "exists": 0, "get": 0, "mget": 0}
    assert desktop_mod.get_download_url(fake, "FlopsDesktop-shared.exe") == "https://cdn.example/win-0.2.0.exe"
    assert fake.counts == {"smembers": 1, "exists": 0, "get": 0, "mget": 1}

    assert desktop_mod.get_download_url(fake, "FlopsDesktop-0.2.1-arm64.dmg") == "https://cdn.example/mac-0.2.1.dmg"
    assert desktop_mod.get_download_url(fake, "FlopsDesktop-draft.exe") == "https://cdn.example/win-0.3.0.exe"
    assert desktop_mod.get_download_url(fake, "../escape.exe") is None
    with pytest.raises(HTTPException) as exc_410:
        desktop_mod.get_download_url(fake, "FlopsDesktop-closed.exe")
    assert exc_410.value.status_code == 410

    # 3. list_releases: 1 SMEMBERS + 2 MGET (releases + deduplicated core meta); sorted desc by uploaded_at
    fake.counts = {"smembers": 0, "exists": 0, "get": 0, "mget": 0}
    rows = desktop_mod.list_releases(fake)
    assert fake.counts == {"smembers": 1, "exists": 0, "get": 0, "mget": 2}
    # Incomplete 0.2.0 darwin-arm64 and missing 0.0.1 win32 are excluded -> 7 rows
    assert [(r["version"], r["platform"]) for r in rows] == [
        ("0.4.0", "win32"),
        ("0.3.0", "win32"),
        ("0.2.1", "darwin-arm64"),
        ("0.2.0", "win32"),
        ("0.1.5", "darwin-x64"),
        ("0.1.0", "darwin-arm64"),
        ("0.1.0", "win32"),
    ]
    by_vp = {(r["version"], r["platform"]): r for r in rows}
    assert by_vp[("0.1.0", "win32")]["artifact_changelog"] == ["win 0.1.0"]
    assert by_vp[("0.2.0", "win32")]["artifact_changelog"] is None
    assert by_vp[("0.1.0", "win32")]["core_changelog"] == ["Core 1.0 fix"]
    assert by_vp[("0.2.0", "win32")]["core_changelog"] == ["Core 1.0 fix"]
    # Ensure shared core_changelog lists are independent copies per row
    assert by_vp[("0.1.0", "win32")]["core_changelog"] is not by_vp[("0.2.0", "win32")]["core_changelog"]
    assert "core_changelog" not in by_vp[("0.3.0", "win32")]
    assert "core_changelog" not in by_vp[("0.4.0", "win32")]
    # macOS list rows expose dmg as cos_url
    assert by_vp[("0.2.1", "darwin-arm64")]["cos_url"] == "https://cdn.example/mac-0.2.1.dmg"


def test_desktop_read_queries_get_only_fake_fallback(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)
    members, kv = _seed_release_fixture()
    fake = _GetOnlyFakeRedis()
    fake.sets["desktop_releases"] = set(members)
    fake.kv.update(kv)

    yml = desktop_mod.get_latest_yml_content(fake, desktop_mod.PLATFORM_DARWIN_X64)
    assert "version: 0.1.5" in yml
    assert desktop_mod.get_download_url(fake, "FlopsDesktop-0.1.5-x64.zip") == "https://cdn.example/mac-0.1.5-x64.zip"
    assert len(desktop_mod.list_releases(fake)) == 7


def test_desktop_read_queries_with_isolated_real_redis(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)
    client = redis.Redis(host="localhost", port=6379, db=7)
    members, kv = _seed_release_fixture()
    try:
        client.delete("desktop_releases", *kv.keys())
        client.sadd("desktop_releases", *members)
        for k, v in kv.items():
            client.set(k, v)

        info0 = client.info("commandstats")
        rows = desktop_mod.list_releases(client)
        info1 = client.info("commandstats")

        assert len(rows) == 7
        smembers_delta = info1.get("cmdstat_smembers", {}).get("calls", 0) - info0.get("cmdstat_smembers", {}).get("calls", 0)
        mget_delta = info1.get("cmdstat_mget", {}).get("calls", 0) - info0.get("cmdstat_mget", {}).get("calls", 0)
        get_delta = info1.get("cmdstat_get", {}).get("calls", 0) - info0.get("cmdstat_get", {}).get("calls", 0)
        exists_delta = info1.get("cmdstat_exists", {}).get("calls", 0) - info0.get("cmdstat_exists", {}).get("calls", 0)
        assert (smembers_delta, mget_delta, get_delta, exists_delta) == (1, 2, 0, 0)
    finally:
        client.delete("desktop_releases", *kv.keys())
        client.close()


def test_desktop_public_read_routes_do_not_block_event_loop(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)
    members, kv = _seed_release_fixture()
    # 40ms per Redis call -> 80–120ms total in worker thread; concurrent pings must not stall.
    fake = _CountingFakeRedis(rtt_s=0.04)
    fake.sets["desktop_releases"] = set(members)
    fake.kv.update(kv)

    app = FastAPI()
    app.state.redis_user = fake
    desktop_mod.register_desktop_update_routes(app, lambda: "u_test", lambda *a, **kw: "")

    @app.get("/_test_ping")
    async def _test_ping() -> Dict[str, bool]:
        return {"ok": True}

    async def _check_route(path: str, expected_status: int) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            done = False
            pings = 0
            max_ping_ms = 0.0

            async def _ping_loop() -> None:
                nonlocal pings, max_ping_ms
                await asyncio.sleep(0.005)
                while not done:
                    t0 = time.perf_counter()
                    r = await client.get("/_test_ping")
                    assert r.status_code == 200
                    max_ping_ms = max(max_ping_ms, (time.perf_counter() - t0) * 1000.0)
                    pings += 1
                    await asyncio.sleep(0.005)

            req_task = asyncio.create_task(client.get(path))
            ping_task = asyncio.create_task(_ping_loop())
            resp = await req_task
            done = True
            await ping_task

            assert resp.status_code == expected_status
            assert pings >= 3, f"{path}: event loop stalled (only {pings} concurrent pings finished)"
            assert max_ping_ms < 50.0, f"{path}: concurrent ping stalled for {max_ping_ms:.1f}ms"
            return resp

    async def _run_all() -> None:
        r_yml = await _check_route("/api/desktop-update/latest-mac.yml", 200)
        assert "version: 0.2.1" in r_yml.text

        r_rel = await _check_route("/api/desktop-update/releases?platform=darwin", 200)
        rel_items = r_rel.json()
        assert [x["version"] for x in rel_items] == ["0.2.1", "0.1.0"]
        assert all("cos_url" not in x and "cos_url_dmg" not in x for x in rel_items)

        r_dl = await _check_route("/api/desktop-update/FlopsDesktop-shared.exe", 302)
        assert r_dl.headers["location"] == "https://cdn.example/win-0.2.0.exe"

        await _check_route("/api/desktop-update/FlopsDesktop-closed.exe", 410)
        await _check_route("/api/desktop-update/does-not-exist.exe", 404)

    asyncio.run(_run_all())
