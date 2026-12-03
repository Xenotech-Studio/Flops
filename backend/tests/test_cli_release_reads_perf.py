"""Isolated differential, command-count, contract, and concurrency tests for CLI & ResourceNode CLI public read routes."""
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

from subsystems.releasing_system import cli, resource_node_cli
from subsystems.releasing_system.catalog import core_meta_key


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
    """Stub implementing only smembers/exists/get to verify _mget_values fallback."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def smembers(self, key: str) -> Any:
        return self._inner.smembers(key)

    def exists(self, key: str) -> Any:
        return self._inner.exists(key)

    def get(self, key: str) -> Any:
        return self._inner.get(key)


def _seed_releases(r: Any, *, include_cli_beta: bool = True) -> None:
    r.flushdb()
    for i in range(3):
        cv = f"0.9.{i}"
        r.set(core_meta_key(cv), json.dumps({"version": cv, "changelog_json": json.dumps([f"Core {cv}"])}))

    # Flops CLI: versions 0.1.1 (closed), 0.1.2..0.1.8 (published), 0.1.9 (beta if include_cli_beta), 0.1.10 (closed beta)
    for v in range(1, 11):
        ver = f"0.1.{v}"
        for vrt in sorted(cli.CLI_VARIANTS):
            ext = "zip" if vrt == "windows-x64" else "tar.gz"
            fname = f"flops-headless-{vrt}.{ext}"
            if v == 1:
                published, closed = False, True
            elif v <= 8:
                published, closed = True, False
            elif v == 9:
                if not include_cli_beta:
                    continue
                published, closed = False, False
            else:
                published, closed = False, True  # closed newer version must never surface as beta
            rec = {
                "version": ver,
                "variant": vrt,
                "filename": fname,
                "archive_ext": ext,
                "cos_url": f"https://cos.example/flops-cli/{ver}/{fname}",
                "published": published,
                "closed": closed,
                "close_reason": "recalled" if closed else "",
                "uploaded_at": f"2026-12-02T{v:02d}:00:00Z",
                "bundled_core_version": f"0.9.{v % 3}",
                "artifact_changelog_json": json.dumps([f"CLI {ver}"]),
            }
            r.sadd(cli.CLI_RELEASES_SET, f"{ver}:{vrt}")
            r.set(cli._cli_key(ver, vrt), json.dumps(rec))

    # Closed-only filename and unpublished-only filename + dangling + malformed members
    r.sadd(cli.CLI_RELEASES_SET, "0.0.1:linux-x64")
    r.set(
        cli._cli_key("0.0.1", "linux-x64"),
        json.dumps({"version": "0.0.1", "variant": "linux-x64", "filename": "closed-only.tar.gz",
                    "archive_ext": "tar.gz", "cos_url": "https://cos.example/c", "published": False, "closed": True}),
    )
    r.sadd(cli.CLI_RELEASES_SET, "0.0.2:linux-x64")
    r.set(
        cli._cli_key("0.0.2", "linux-x64"),
        json.dumps({"version": "0.0.2", "variant": "linux-x64", "filename": "unpub-only.tar.gz",
                    "archive_ext": "tar.gz", "cos_url": "https://cos.example/u", "published": False, "closed": False}),
    )
    r.sadd(cli.CLI_RELEASES_SET, "9.9.9:linux-x64")  # dangling
    r.sadd(cli.CLI_RELEASES_SET, "malformed-member")

    # ResourceNode CLI: 0.2.1 (closed), 0.2.2..0.2.7 (published), 0.2.8 (unpublished)
    for v in range(1, 9):
        ver = f"0.2.{v}"
        for vrt in sorted(resource_node_cli.CLI_VARIANTS):
            fname = f"frn-headless-{vrt}.tar.gz"
            published = 2 <= v <= 7
            closed = v == 1
            rec = {
                "version": ver,
                "variant": vrt,
                "filename": fname,
                "archive_ext": "tar.gz",
                "cos_url": f"https://cos.example/frn-cli/{ver}/{fname}",
                "published": published,
                "closed": closed,
                "uploaded_at": f"2026-12-02T{v:02d}:00:00Z",
                "bundled_core_version": f"0.9.{v % 3}",
                "artifact_changelog_json": json.dumps([f"RN {ver}"]),
            }
            r.sadd(resource_node_cli.RN_CLI_RELEASES_SET, f"{ver}:{vrt}")
            r.set(resource_node_cli._cli_key(ver, vrt), json.dumps(rec))
    r.sadd(resource_node_cli.RN_CLI_RELEASES_SET, "0.0.1:linux-x64")
    r.set(
        resource_node_cli._cli_key("0.0.1", "linux-x64"),
        json.dumps({"version": "0.0.1", "variant": "linux-x64", "filename": "rn-closed.tar.gz",
                    "archive_ext": "tar.gz", "cos_url": "https://cos.example/rnc", "published": False, "closed": True}),
    )
    r.sadd(resource_node_cli.RN_CLI_RELEASES_SET, "9.9.9:linux-x64")  # dangling
    r.sadd(resource_node_cli.RN_CLI_RELEASES_SET, "bad-member")


def test_cli_and_rn_cli_batch_reads_command_counts_and_fallback() -> None:
    r = redis_lib.Redis(db=7, decode_responses=True)
    _seed_releases(r, include_cli_beta=True)
    proxy = _CountingRedisProxy(r)
    no_mget = _MinimalNoMgetRedis(r)

    # 1. cli.get_latest_published_record: 2 cmds (1 SMEMBERS + 1 MGET) & matches fallback
    proxy.reset()
    pub = cli.get_latest_published_record(proxy, "linux-x64")
    assert pub is not None and pub["version"] == "0.1.8"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert pub == cli.get_latest_published_record(no_mget, "linux-x64")

    # 2. cli.get_latest_beta_record: 2 cmds, ignores closed 0.1.10, selects 0.1.9
    proxy.reset()
    beta = cli.get_latest_beta_record(proxy, "windows-x64")
    assert beta is not None and beta["version"] == "0.1.9"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert beta == cli.get_latest_beta_record(no_mget, "windows-x64")

    # 3. cli.get_download_url_for_filename: published > fallback > 410 closed > None
    proxy.reset()
    url = cli.get_download_url_for_filename(proxy, "flops-headless-linux-x64.tar.gz")
    assert url == "https://cos.example/flops-cli/0.1.8/flops-headless-linux-x64.tar.gz"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert url == cli.get_download_url_for_filename(no_mget, "flops-headless-linux-x64.tar.gz")
    assert cli.get_download_url_for_filename(proxy, "unpub-only.tar.gz") == "https://cos.example/u"
    assert cli.get_download_url_for_filename(proxy, "../evil.tar.gz") is None
    with pytest.raises(HTTPException) as exc_closed:
        cli.get_download_url_for_filename(proxy, "closed-only.tar.gz")
    assert exc_closed.value.status_code == 410

    # 4. cli.list_cli_releases: 3 cmds (SMEMBERS + MGET releases + MGET unique core_meta), independent list copies
    proxy.reset()
    rows = cli.list_cli_releases(proxy)
    assert proxy.calls == ["SMEMBERS", "MGET", "MGET"]
    assert rows == cli.list_cli_releases(no_mget)
    assert len(rows) == 52
    same_core = [row for row in rows if row.get("bundled_core_version") == "0.9.1"]
    assert len(same_core) >= 2
    assert same_core[0]["core_changelog"] == ["Core 0.9.1"]
    assert same_core[0]["core_changelog"] is not same_core[1]["core_changelog"]

    # 5. resource_node_cli parity + command counts
    proxy.reset()
    rn_pub = resource_node_cli.get_latest_published_record(proxy, "darwin-arm64")
    assert rn_pub is not None and rn_pub["version"] == "0.2.7"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    assert rn_pub == resource_node_cli.get_latest_published_record(no_mget, "darwin-arm64")

    proxy.reset()
    rn_url = resource_node_cli.get_download_url_for_filename(proxy, "frn-headless-linux-x64.tar.gz")
    assert rn_url == "https://cos.example/frn-cli/0.2.7/frn-headless-linux-x64.tar.gz"
    assert proxy.calls == ["SMEMBERS", "MGET"]
    with pytest.raises(HTTPException) as rn_closed:
        resource_node_cli.get_download_url_for_filename(proxy, "rn-closed.tar.gz")
    assert rn_closed.value.status_code == 410

    proxy.reset()
    rn_rows = resource_node_cli.list_cli_releases(proxy)
    assert proxy.calls == ["SMEMBERS", "MGET", "MGET"]
    assert rn_rows == resource_node_cli.list_cli_releases(no_mget)


def test_public_cli_and_rn_cli_routes_contracts_and_slow_redis_concurrency() -> None:
    r = redis_lib.Redis(db=7, decode_responses=True)
    _seed_releases(r, include_cli_beta=True)

    async def _run() -> None:
        proxy = _CountingRedisProxy(r, delay_s=0.0)
        app = FastAPI()
        app.state.redis_user = proxy
        cli.register_cli_release_routes(app, lambda: "u", lambda *a, **k: "")
        resource_node_cli.register_resource_node_cli_release_routes(app, lambda: "u", lambda *a, **k: "")

        @app.get("/ping")
        async def ping() -> Dict[str, bool]:
            return {"ok": True}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as client:
            # GET /api/cli/info (with beta): 2 cmds!
            proxy.reset()
            resp = await client.get("/api/cli/info")
            assert resp.status_code == 200
            info = resp.json()
            assert info["has_beta"] is True
            assert "--beta" in info["install_shell_one_liner_beta"]
            assert "channel=beta" in info["install_pwsh_one_liner_beta"]
            assert len(info["published"]) == 35
            assert proxy.calls == ["SMEMBERS", "MGET"]

            # GET /api/cli/meta & latest & meta-beta & latest-beta & download (pinned + filename) & install
            proxy.reset()
            meta = await client.get("/api/cli/meta/linux-x64")
            assert meta.status_code == 200 and meta.json()["version"] == "0.1.8"
            assert proxy.calls == ["SMEMBERS", "MGET"]

            assert (await client.get("/api/cli/meta/bad-variant")).status_code == 400
            latest = await client.get("/api/cli/latest/linux-x64")
            assert latest.status_code == 302 and "0.1.8" in latest.headers["location"]

            meta_beta = await client.get("/api/cli/meta-beta/windows-x64")
            assert meta_beta.status_code == 200 and meta_beta.json()["version"] == "0.1.9"
            latest_beta = await client.get("/api/cli/latest-beta/windows-x64")
            assert latest_beta.status_code == 302 and "0.1.9" in latest_beta.headers["location"]

            proxy.reset()
            dl_pin = await client.get("/api/cli/download/0.1.5/linux-x64/flops-headless-linux-x64.tar.gz")
            assert dl_pin.status_code == 302 and "0.1.5" in dl_pin.headers["location"]
            assert proxy.calls == ["GET"]  # single GET, no EXISTS+GET

            assert (await client.get("/api/cli/download/0.1.1/linux-x64/flops-headless-linux-x64.tar.gz")).status_code == 410
            assert (await client.get("/api/cli/download/0.1.5/linux-x64/wrong.tar.gz")).status_code == 404

            proxy.reset()
            inst_pin = await client.get("/api/cli/install?version=0.1.5&variant=linux-x64")
            assert inst_pin.status_code == 200 and "0.1.5" in inst_pin.text
            assert proxy.calls == ["GET"]
            assert (await client.get("/api/cli/install?version=0.1.1&variant=linux-x64")).status_code == 410
            assert (await client.get("/api/cli/install")).status_code == 200

            # GET /api/resource-node-cli/* routes
            proxy.reset()
            rn_info = await client.get("/api/resource-node-cli/info")
            assert rn_info.status_code == 200 and len(rn_info.json()["published"]) == 24
            assert proxy.calls == ["SMEMBERS", "MGET"]

            assert (await client.get("/api/resource-node-cli/meta/linux-x64")).json()["version"] == "0.2.7"
            rn_lat = await client.get("/api/resource-node-cli/latest/linux-x64")
            assert rn_lat.status_code == 302 and "0.2.7" in rn_lat.headers["location"]
            assert (await client.get("/api/resource-node-cli/install?version=0.2.8&variant=linux-x64")).status_code == 404
            assert (await client.get("/api/resource-node-cli/install?version=0.2.1&variant=linux-x64")).status_code == 410
            assert (await client.get("/api/resource-node-cli/install?version=0.2.7&variant=linux-x64")).status_code == 200

            # Re-seed without beta: verify GET /api/cli/info returns has_beta=False in 2 cmds!
            _seed_releases(r, include_cli_beta=False)
            proxy.reset()
            info_nb = (await client.get("/api/cli/info")).json()
            assert info_nb["has_beta"] is False
            assert info_nb["install_shell_one_liner_beta"] == ""
            assert info_nb["install_pwsh_one_liner_beta"] == ""
            assert proxy.calls == ["SMEMBERS", "MGET"]

            # Slow Redis (60ms RTT -> ~120ms for 2 cmds): verify non-blocking event loop + concurrent /ping
            proxy.delay_s = 0.060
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
            info_task = asyncio.create_task(client.get("/api/cli/info"))
            rn_task = asyncio.create_task(client.get("/api/resource-node-cli/info"))
            await asyncio.sleep(0.015)
            t_ping = time.perf_counter()
            ping_resp = await client.get("/ping")
            ping_ms = (time.perf_counter() - t_ping) * 1000.0
            r1, r2 = await asyncio.gather(info_task, rn_task)
            stop = True
            await hb_task

            assert ping_resp.status_code == 200
            assert r1.status_code == 200 and r2.status_code == 200
            assert ping_ms < 40.0, f"concurrent /ping stalled for {ping_ms:.1f}ms"
            assert max(intervals) < 45.0, f"event loop stalled for {max(intervals):.1f}ms"
            assert proxy.tids and all(tid != loop_tid for tid in proxy.tids)

    asyncio.run(_run())
