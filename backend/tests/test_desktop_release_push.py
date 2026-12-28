"""Tests for real-time desktop official release notifications over /api/conversations/inbox/stream.

Covers:
- Strict desktop platform/arch resolution and fail-closed backward compatibility
- Official vs Beta / draft / closed / incomplete macOS release boundary
- Single-source-of-truth parity with latest*.yml
- Subscribe-before-snapshot race immunity (no lost release, no duplicate frame)
- Deduplication and out-of-order version suppression
- Multi-connection, multi-user, and cross-process (subprocess) Redis Pub/Sub delivery
- Secret-free public event envelope and clean teardown
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

import httpx
import pytest
import redis

from subsystems.releasing_system import desktop as desktop_mod
from subsystems.releasing_system import desktop_events

_INBOX_PATH = "/api/conversations/inbox/stream"
_SENSITIVE_KEYS = {"cos_url", "cos_url_dmg", "sha512", "token", "access_token", "secret", "password"}

_CHILD_PUBLISH_SCRIPT = """
import json, os, sys, types
from pathlib import Path
import redis

config = types.ModuleType("config")
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(Path(os.environ["FLOPS_TEST_ROOT"]) / "transport-private.pem")
config.ADMIN_USER_IDS = ("release_admin_test",)
sys.modules["config"] = config

import server
from fastapi.testclient import TestClient
from infra import redis_clients
from subsystems.releasing_system import desktop as desktop_mod

desktop_mod.ADMIN_USER_IDS = ("release_admin_test",)

with redis.Redis(unix_socket_path=os.environ["FLOPS_TEST_REDIS_SOCKET"], db=28) as backing:
    server.redis_client_user = redis_clients.redis_client_user = server.app.state.redis_user = backing
    version = sys.argv[1]
    platform = sys.argv[2]
    headers = json.loads(sys.stdin.read())
    resp = TestClient(server.app).patch(
        f"/api/admin/desktop-releases/{version}",
        headers=headers,
        json={"platform": platform, "published": True},
    )
    assert resp.status_code == 200, (resp.status_code, resp.text)
"""


def _seed_release(
    r: redis.Redis,
    version: str,
    platform: str,
    *,
    published: bool = False,
    closed: bool = False,
    complete_mac: bool = True,
    release_date: str = "2026-12-27T12:00:00+00:00",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if platform == desktop_mod.PLATFORM_WIN32:
        data: Dict[str, Any] = {
            "version": version,
            "platform": platform,
            "filename": f"FlopsDesktop-{version}.exe",
            "cos_url": f"https://private-cos.example/win-{version}.exe?sign=secret-token",
            "sha512": f"sha-{version}",
            "size": 1024,
            "published": published,
            "closed": closed,
            "release_date": release_date,
            "uploaded_at": release_date,
        }
    else:
        arch = "arm64" if platform == desktop_mod.PLATFORM_DARWIN_ARM64 else "x64"
        data = {
            "version": version,
            "platform": platform,
            "filename": f"FlopsDesktop-{version}-{arch}.zip",
            "cos_url": f"https://private-cos.example/mac-{version}-{arch}.zip?sign=secret-token",
            "filename_dmg": f"FlopsDesktop-{version}-{arch}.dmg" if complete_mac else "",
            "cos_url_dmg": (
                f"https://private-cos.example/mac-{version}-{arch}.dmg?sign=secret-token"
                if complete_mac
                else ""
            ),
            "sha512": f"sha-{version}-{arch}",
            "size": 2048,
            "published": published,
            "closed": closed,
            "release_date": release_date,
            "uploaded_at": release_date,
        }
    if extra:
        data.update(extra)
    r.set(f"desktop_release:{version}:{platform}", json.dumps(data))
    r.sadd("desktop_releases", f"{version}:{platform}")
    return data


def _seed_user_token(r: redis.Redis, user_id: str, *, is_admin: bool = False) -> Dict[str, str]:
    token = uuid4().hex
    r.setex(f"access_token_lookup:{token}", 300, user_id)
    r.setex(f"access_token:{user_id}:{token}", 300, "synthetic")
    if is_admin:
        r.set(f"user:{user_id}", json.dumps({"id": user_id, "username": user_id}))
    return {"Authorization": f"Bearer {token}"}


class _InboxASGIStream:
    """Minimal ASGI client for /api/conversations/inbox/stream."""

    def __init__(
        self,
        app: Any,
        auth_headers: Dict[str, str],
        *,
        query_string: str = "",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.app = app
        self.messages: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        self.disconnected = asyncio.Event()
        raw_headers: List[Tuple[bytes, bytes]] = [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in auth_headers.items()
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        self.scope: Dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "GET",
            "path": _INBOX_PATH,
            "query_string": query_string.encode("utf-8"),
            "headers": raw_headers,
        }
        self.task: Optional[asyncio.Task[Any]] = None

    async def __aenter__(self) -> "_InboxASGIStream":
        async def receive() -> Dict[str, Any]:
            await self.disconnected.wait()
            return {"type": "http.disconnect"}

        self.task = asyncio.create_task(self.app(self.scope, receive, self.messages.put))
        start = await asyncio.wait_for(self.messages.get(), 3.0)
        assert start["status"] == 200
        assert (await self.next_event())["type"] == "inbox_snapshot"
        assert (await self.next_event())["type"] == "conversation_pins"
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        self.disconnected.set()
        if self.task is not None:
            await asyncio.wait_for(self.task, 3.0)

    async def next_event(self, timeout: float = 3.0) -> Dict[str, Any]:
        while True:
            frame = await asyncio.wait_for(self.messages.get(), timeout)
            body = frame.get("body") or b""
            if not body:
                continue
            text = body.decode("utf-8", errors="ignore").strip()
            if not text.startswith("data:"):
                continue
            return json.loads(text[5:].strip())

    async def next_desktop_release(self, timeout: float = 3.0) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            ev = await self.next_event(timeout=remaining)
            if ev.get("type") == desktop_events.DESKTOP_RELEASE_EVENT_TYPE:
                return ev


def test_platform_resolution_is_strict_and_fail_closed():
    assert desktop_mod.resolve_desktop_stream_platform(query_platform="win32") == "win32"
    assert desktop_mod.resolve_desktop_stream_platform(query_platform=" DARWIN-ARM64 ") == "darwin-arm64"
    assert desktop_mod.resolve_desktop_stream_platform(header_platform="darwin-x64") == "darwin-x64"
    assert (
        desktop_mod.resolve_desktop_stream_platform(
            query_platform="darwin-arm64",
            header_platform="darwin-arm64",
            client_platform="desktop",
        )
        == "darwin-arm64"
    )
    # Fail closed on missing, legacy/ambiguous, unknown, mismatched, or non-desktop clients.
    assert desktop_mod.resolve_desktop_stream_platform() is None
    assert desktop_mod.resolve_desktop_stream_platform(query_platform="darwin") is None
    assert desktop_mod.resolve_desktop_stream_platform(header_platform="darwin") is None
    assert desktop_mod.resolve_desktop_stream_platform(query_platform="linux-x64") is None
    assert desktop_mod.resolve_desktop_stream_platform(query_platform="web") is None
    assert (
        desktop_mod.resolve_desktop_stream_platform(
            query_platform="win32", header_platform="darwin-arm64"
        )
        is None
    )
    assert (
        desktop_mod.resolve_desktop_stream_platform(
            query_platform="win32", client_platform="web"
        )
        is None
    )
    assert (
        desktop_mod.resolve_desktop_stream_platform(
            header_platform="darwin-arm64", client_platform="mobile"
        )
        is None
    )
    assert (
        desktop_mod.resolve_desktop_stream_platform(
            query_platform="darwin-x64", client_platform="cli"
        )
        is None
    )


def test_official_version_and_delivery_state_dedup_and_out_of_order():
    assert desktop_mod.is_official_desktop_version("0.6.1") is True
    assert desktop_mod.is_official_desktop_version("10.20.30") is True
    assert desktop_mod.is_official_desktop_version("0.0.1") is True
    # Must match strict 3-part SemVer accepted by electron-updater (semver.parse) & desktop client adapter.
    assert desktop_mod.is_official_desktop_version("0.6.1.0") is False
    assert desktop_mod.is_official_desktop_version("1.2.3.4") is False
    assert desktop_mod.is_official_desktop_version("0.6") is False
    assert desktop_mod.is_official_desktop_version("1") is False
    assert desktop_mod.is_official_desktop_version("0.6.01") is False
    assert desktop_mod.is_official_desktop_version("v0.6.1") is False
    assert desktop_mod.is_official_desktop_version("0.7.0-beta.1") is False
    assert desktop_mod.is_official_desktop_version("0.7.0-rc.1") is False
    assert desktop_mod.is_official_desktop_version("0.7.0-alpha") is False
    assert desktop_mod.is_official_desktop_version("0.7.0+build.1") is False
    assert desktop_mod.is_official_desktop_version("") is False
    assert desktop_mod.compare_desktop_versions("0.6.10", "0.6.2") > 0
    assert desktop_mod.compare_desktop_versions("1.2", "1.2.0") == 0

    state = desktop_events.DesktopReleaseDeliveryState("darwin-arm64")

    def _rec(ver: str, plat: str = "darwin-arm64", **extra: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "version": ver,
            "platform": plat,
            "published": True,
            "closed": False,
            "cos_url": "https://private.example/a.zip",
            "cos_url_dmg": "https://private.example/a.dmg",
            "release_date": "2026-12-27T12:00:00+00:00",
        }
        base.update(extra)
        return base

    # Wrong platform, beta, draft, incomplete are rejected.
    assert state.accept_initial(_rec("0.6.1", plat="darwin-x64")) is None
    assert state.accept_initial(_rec("0.6.1-beta.1")) is None
    assert state.accept_initial(_rec("0.6.1", published=False)) is None
    assert state.accept_initial(_rec("0.6.1", cos_url_dmg="")) is None
    assert state.accept_initial(_rec("0.6.1", channel="beta")) is None

    # Valid connect snapshot emits strictly public fields only.
    snap = state.accept_initial(_rec("0.6.1"))
    assert snap == {
        "type": "desktop_release_latest",
        "platform": "darwin-arm64",
        "version": "0.6.1",
        "channel": "stable",
        "release_date": "2026-12-27T12:00:00+00:00",
        "reason": "connect_snapshot",
    }
    assert _SENSITIVE_KEYS.isdisjoint(snap.keys())

    # Duplicate and lower versions are ignored.
    assert state.stage_live(_rec("0.6.1")) is False
    assert state.stage_live(_rec("0.6.0")) is False

    # Out-of-order burst before consume keeps highest only.
    assert state.stage_live(_rec("0.6.3")) is True
    assert state.stage_live(_rec("0.6.2")) is False
    emitted = state.consume_live()
    assert emitted is not None and emitted["version"] == "0.6.3"
    assert emitted["reason"] == "release_published"

    # Late lower version after 0.6.3 is suppressed.
    assert state.stage_live(_rec("0.6.2")) is False
    assert state.consume_live() is None


def test_desktop_release_push_end_to_end_and_cross_process(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: Any, request: pytest.FixtureRequest
):
    import server
    from infra import redis_clients, sqlite

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=28)
    request.addfinalizer(r.close)
    r.flushdb()
    request.addfinalizer(r.flushdb)

    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server.app.state, "redis_user", r, raising=False)
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)
    monkeypatch.setattr(desktop_mod, "ADMIN_USER_IDS", ("release_admin_test",))
    monkeypatch.setattr(server.archive_events, "RECONCILE_SECONDS", 60)

    admin_headers = _seed_user_token(r, "release_admin_test", is_admin=True)
    user_a = f"desktop-push-a-{uuid4()}"
    user_b = f"desktop-push-b-{uuid4()}"
    headers_a = _seed_user_token(r, user_a)
    headers_b = _seed_user_token(r, user_b)

    # Seed initial releases:
    # - darwin-arm64: 0.6.1 published, 0.6.2 draft (unpublished), 0.6.3 incomplete mac, 0.7.0-beta.1 published beta
    # - darwin-x64: 0.5.9 published
    # - win32: only draft 0.6.0 & closed 0.5.0 (no official published release yet)
    _seed_release(r, "0.6.1", "darwin-arm64", published=True)
    _seed_release(r, "0.6.2", "darwin-arm64", published=False)
    _seed_release(r, "0.6.3", "darwin-arm64", published=False, complete_mac=False)
    _seed_release(r, "0.7.0-beta.1", "darwin-arm64", published=True)
    _seed_release(r, "0.5.8", "darwin-arm64", published=False)
    _seed_release(r, "0.5.9", "darwin-x64", published=True)
    _seed_release(r, "0.6.0", "win32", published=False)
    _seed_release(r, "0.5.0", "win32", published=False, closed=True)
    _seed_release(r, "0.6.5", "darwin-arm64", published=False)

    # Truth parity with latest-mac.yml: beta & incomplete & draft are excluded.
    assert "version: 0.6.1" in desktop_mod.get_latest_yml_content(r, "darwin-arm64")
    assert "version: 0.5.9" in desktop_mod.get_latest_yml_content(r, "darwin-x64")

    child_env = {**os.environ, "FLOPS_SQLITE_PATH": str(sqlite.DB_PATH)}

    async def _run() -> None:
        shutdown = asyncio.Event()
        monkeypatch.setattr(server, "_chatv2_shutdown_event", shutdown)

        # Auth check on /api/conversations/inbox/stream
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as ac:
            assert (await ac.get(f"{_INBOX_PATH}?desktop_platform=darwin-arm64")).status_code == 401
            assert (
                await ac.get(
                    f"{_INBOX_PATH}?desktop_platform=darwin-arm64",
                    headers={"Authorization": "Bearer invalid-token"},
                )
            ).status_code == 403

            async with (
                _InboxASGIStream(server.app, headers_a, query_string="desktop_platform=darwin-arm64") as arm_a1,
                _InboxASGIStream(
                    server.app,
                    headers_a,
                    extra_headers={"X-Flops-Desktop-Platform": "darwin-arm64", "X-Client-Platform": "desktop"},
                ) as arm_a2,
                _InboxASGIStream(server.app, headers_b, query_string="desktop_platform=darwin-arm64") as arm_b,
                _InboxASGIStream(
                    server.app, headers_a, extra_headers={"X-Flops-Desktop-Platform": "darwin-x64"}
                ) as x64_a,
                _InboxASGIStream(server.app, headers_a, query_string="desktop_platform=win32") as win_a,
                _InboxASGIStream(server.app, headers_a) as legacy_or_web,
                _InboxASGIStream(
                    server.app,
                    headers_a,
                    query_string="desktop_platform=darwin",
                ) as ambiguous_darwin,
                _InboxASGIStream(
                    server.app,
                    headers_a,
                    query_string="desktop_platform=darwin-arm64",
                    extra_headers={"X-Client-Platform": "web"},
                ) as web_spoof,
            ):
                # 1. Connect snapshots: right platform gets right latest official version; no secrets.
                for stream in (arm_a1, arm_a2, arm_b):
                    ev = await stream.next_desktop_release()
                    assert ev["platform"] == "darwin-arm64"
                    assert ev["version"] == "0.6.1"
                    assert ev["channel"] == "stable"
                    assert ev["reason"] == "connect_snapshot"
                    assert _SENSITIVE_KEYS.isdisjoint(ev.keys())
                    assert "secret-token" not in json.dumps(ev)

                ev_x64 = await x64_a.next_desktop_release()
                assert ev_x64["platform"] == "darwin-x64"
                assert ev_x64["version"] == "0.5.9"
                assert ev_x64["reason"] == "connect_snapshot"

                # win32 (no published official release), legacy/web, ambiguous darwin, web spoof -> NO release frame.
                for silent in (win_a, legacy_or_web, ambiguous_darwin, web_spoof):
                    with pytest.raises(asyncio.TimeoutError):
                        await silent.next_desktop_release(timeout=0.25)

                # 2. Publishing incomplete mac release or older release or beta must NOT push anything.
                resp_inc = await ac.patch(
                    "/api/admin/desktop-releases/0.6.3",
                    headers=admin_headers,
                    json={"platform": "darwin-arm64", "published": True},
                )
                assert resp_inc.status_code == 200
                resp_old = await ac.patch(
                    "/api/admin/desktop-releases/0.5.8",
                    headers=admin_headers,
                    json={"platform": "darwin-arm64", "published": True},
                )
                assert resp_old.status_code == 200
                for stream in (arm_a1, arm_a2, arm_b, x64_a, win_a):
                    with pytest.raises(asyncio.TimeoutError):
                        await stream.next_desktop_release(timeout=0.25)

                # 3. Official publish of 0.6.2 on darwin-arm64 -> ALL darwin-arm64 connections immediately receive it;
                #    darwin-x64, win32, and web receive NOTHING.
                resp_pub = await ac.patch(
                    "/api/admin/desktop-releases/0.6.2",
                    headers=admin_headers,
                    json={"platform": "darwin-arm64", "published": True},
                )
                assert resp_pub.status_code == 200
                for stream in (arm_a1, arm_a2, arm_b):
                    ev = await stream.next_desktop_release(timeout=2.0)
                    assert ev["platform"] == "darwin-arm64"
                    assert ev["version"] == "0.6.2"
                    assert ev["reason"] == "release_published"
                    assert _SENSITIVE_KEYS.isdisjoint(ev.keys())
                for silent in (x64_a, win_a, legacy_or_web, ambiguous_darwin, web_spoof):
                    with pytest.raises(asyncio.TimeoutError):
                        await silent.next_desktop_release(timeout=0.25)

                # 4. Idempotent re-publish of 0.6.2 and unpublish rollback must NOT push duplicate/downgrade.
                resp_dup = await ac.patch(
                    "/api/admin/desktop-releases/0.6.2",
                    headers=admin_headers,
                    json={"platform": "darwin-arm64", "published": True},
                )
                assert resp_dup.status_code == 200
                resp_unpub = await ac.patch(
                    "/api/admin/desktop-releases/0.6.2",
                    headers=admin_headers,
                    json={"platform": "darwin-arm64", "published": False},
                )
                assert resp_unpub.status_code == 200
                with pytest.raises(asyncio.TimeoutError):
                    await arm_a1.next_desktop_release(timeout=0.25)

                # 5. Cross-process official release (separate Python subprocess publishing 0.6.5 on darwin-arm64):
                #    must arrive immediately over Redis Pub/Sub without any polling.
                proc = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-c", _CHILD_PUBLISH_SCRIPT, "0.6.5", "darwin-arm64"],
                    input=json.dumps(admin_headers),
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=50,
                )
                assert proc.returncode == 0, proc.stderr[-2000:]
                for stream in (arm_a1, arm_a2, arm_b):
                    ev = await stream.next_desktop_release(timeout=3.0)
                    assert ev["platform"] == "darwin-arm64"
                    assert ev["version"] == "0.6.5"
                    assert ev["reason"] == "release_published"
                for silent in (x64_a, win_a, legacy_or_web):
                    with pytest.raises(asyncio.TimeoutError):
                        await silent.next_desktop_release(timeout=0.25)

                # 6. First official win32 release (0.6.0) pushes ONLY to win32.
                resp_win = await ac.patch(
                    "/api/admin/desktop-releases/0.6.0",
                    headers=admin_headers,
                    json={"platform": "win32", "published": True},
                )
                assert resp_win.status_code == 200
                ev_win = await win_a.next_desktop_release(timeout=2.0)
                assert ev_win["platform"] == "win32"
                assert ev_win["version"] == "0.6.0"
                assert ev_win["reason"] == "release_published"
                with pytest.raises(asyncio.TimeoutError):
                    await arm_a1.next_desktop_release(timeout=0.25)

        # Clean teardown: all platform hubs closed with zero leaked tasks/connections.
        assert desktop_events.active_hub_count() == 0

    asyncio.run(_run())


def test_subscribe_before_snapshot_race_no_loss_and_no_duplicate(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: Any, request: pytest.FixtureRequest
):
    """Verify both sides of the connect/publish race window:
    - Case A: publish commits before initial read completes -> seen once (connect_snapshot), no duplicate live frame.
    - Case B: publish commits right after initial read sees 0.6.1 -> connect_snapshot(0.6.1) + live(0.6.2), zero loss.
    """
    import server
    from infra import redis_clients

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=28)
    request.addfinalizer(r.close)
    r.flushdb()
    request.addfinalizer(r.flushdb)

    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server.app.state, "redis_user", r, raising=False)
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)
    monkeypatch.setattr(server.archive_events, "RECONCILE_SECONDS", 60)

    user_id = f"race-user-{uuid4()}"
    headers = _seed_user_token(r, user_id)

    real_get_latest = desktop_mod.get_latest_official_release

    async def _run_case_a() -> None:
        r.flushdb()
        _seed_user_token(r, user_id)  # keep separate token below
        tok_headers = _seed_user_token(r, user_id)
        _seed_release(r, "0.6.1", "win32", published=True)
        _seed_release(r, "0.6.2", "win32", published=False)

        fired = False

        def _racy_get_latest(rc: Any, plat: str) -> Optional[Dict[str, Any]]:
            nonlocal fired
            if not fired and plat == "win32":
                fired = True
                # Publish happens AFTER subscribe ACK, BEFORE initial read returns.
                desktop_mod.set_release_published(rc, "0.6.2", "win32", True)
            return real_get_latest(rc, plat)

        monkeypatch.setattr("subsystems.releasing_system.get_latest_official_release", _racy_get_latest)
        async with _InboxASGIStream(server.app, tok_headers, query_string="desktop_platform=win32") as stream:
            first = await stream.next_desktop_release(timeout=2.0)
            assert first["version"] == "0.6.2"
            assert first["reason"] == "connect_snapshot"
            # Must NOT emit a duplicate 0.6.2 live push.
            with pytest.raises(asyncio.TimeoutError):
                await stream.next_desktop_release(timeout=0.35)

    async def _run_case_b() -> None:
        r.flushdb()
        tok_headers = _seed_user_token(r, user_id)
        _seed_release(r, "0.6.1", "win32", published=True)
        _seed_release(r, "0.6.2", "win32", published=False)

        fired = False

        def _racy_get_latest(rc: Any, plat: str) -> Optional[Dict[str, Any]]:
            nonlocal fired
            result = real_get_latest(rc, plat)
            if not fired and plat == "win32":
                fired = True
                # Publish happens right AFTER initial read observed 0.6.1 (before frame is sent).
                desktop_mod.set_release_published(rc, "0.6.2", "win32", True)
            return result

        monkeypatch.setattr("subsystems.releasing_system.get_latest_official_release", _racy_get_latest)
        async with _InboxASGIStream(server.app, tok_headers, query_string="desktop_platform=win32") as stream:
            first = await stream.next_desktop_release(timeout=2.0)
            assert first["version"] == "0.6.1"
            assert first["reason"] == "connect_snapshot"
            second = await stream.next_desktop_release(timeout=2.0)
            assert second["version"] == "0.6.2"
            assert second["reason"] == "release_published"
            with pytest.raises(asyncio.TimeoutError):
                await stream.next_desktop_release(timeout=0.3)

    asyncio.run(_run_case_a())
    asyncio.run(_run_case_b())
    assert desktop_events.active_hub_count() == 0
    assert headers  # silence unused check


def test_upload_and_delete_never_push_and_pubsub_reconnect_reconciles(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: Any, request: pytest.FixtureRequest
):
    """Uploading drafts or deleting releases never emits push events; transient Redis Pub/Sub drops reconcile on reconnect."""
    import io
    from fastapi import UploadFile
    from redis.exceptions import ConnectionError as RedisConnectionError

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=28)
    request.addfinalizer(r.close)
    r.flushdb()
    request.addfinalizer(r.flushdb)
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)

    published_calls: List[Tuple[str, str]] = []
    real_publish = desktop_events.publish_desktop_release

    def _spy_publish(rc: Any, plat: str, rel: Dict[str, Any]) -> bool:
        published_calls.append((plat, str(rel.get("version") or "")))
        return real_publish(rc, plat, rel)

    monkeypatch.setattr(desktop_events, "publish_desktop_release", _spy_publish)

    async def _run() -> None:
        # 1. Uploading a new Windows installer stores published=False and must NEVER publish an event.
        upload = UploadFile(filename="FlopsDesktop-0.8.0.exe", file=io.BytesIO(b"synthetic-exe-bytes"))
        res = await desktop_mod.upload_release(
            r,
            upload,
            version="0.8.0",
            platform="win32",
            file_to_url_fn=lambda *_a, **_kw: "https://private-cos.example/0.8.0.exe",
        )
        assert res["published"] is False
        assert published_calls == []

        # 2. Publishing 0.8.0 fires exactly once; closing or deleting never fires a rollback push.
        desktop_mod.set_release_published(r, "0.8.0", "win32", True)
        assert published_calls == [("win32", "0.8.0")]
        desktop_mod.set_release_published(r, "0.8.0", "win32", False, closed=True)
        desktop_mod.delete_release(r, "0.8.0", "win32")
        assert published_calls == [("win32", "0.8.0")]

        # 3. Transient Redis Pub/Sub outage -> automatic reconnect reconciles missed official release once.
        _seed_release(r, "0.8.1", "win32", published=True)
        real_async_pubsub = desktop_events.async_redis_for_pubsub
        attempts = 0

        def _flaky_pubsub(rc: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RedisConnectionError("simulated transient pubsub drop")
            return real_async_pubsub(rc)

        monkeypatch.setattr(desktop_events, "async_redis_for_pubsub", _flaky_pubsub)
        monkeypatch.setattr(desktop_events, "_RECONNECT_INITIAL_SECONDS", 0.05)

        received: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        sub = await desktop_events.subscribe_desktop_release(
            r,
            "win32",
            received.put_nowait,
            subscribe_timeout=2.0,
        )
        assert sub is not None
        try:
            # Because attempt 1 dropped before subscribing, reconnect must trigger one-time reconcile.
            reconciled = await asyncio.wait_for(received.get(), timeout=2.0)
            assert reconciled["version"] == "0.8.1"
            assert attempts >= 2
        finally:
            await sub.close()
        assert desktop_events.active_hub_count() == 0

    asyncio.run(_run())


def test_latest_yml_backward_compatibility_with_live_public_shapes_and_legacy_records(
    monkeypatch: pytest.MonkeyPatch, pytestconfig: Any, request: pytest.FixtureRequest
):
    """Verify get_latest_yml_content parity with legacy selection across win32, darwin-arm64, and darwin-x64.

    Covers historical records missing optional fields (sha512, size, closed, channel, release_date,
    uploaded_at, filename_dmg, embedded version/platform), beta/prerelease/incomplete exclusion without
    causing 404 or version downgrade, and deterministic tie-breaking across SMEMBERS order.
    """
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=28)
    request.addfinalizer(r.close)
    r.flushdb()
    request.addfinalizer(r.flushdb)
    monkeypatch.setattr(desktop_mod, "_desktop_legacy_migrated", True)

    # 1. Historical minimal record (like live win32 0.0.1 lacking sha512/size/closed/channel/release_date)
    r.set(
        "desktop_release:0.0.1:win32",
        json.dumps(
            {
                "filename": "FlopsDesktop-0.0.1.exe",
                "published": True,
                "uploaded_at": "2026-03-08T16:01:07.397112+00:00",
            }
        ),
    )
    r.sadd("desktop_releases", "0.0.1:win32")
    yml_hist_win = desktop_mod.get_latest_yml_content(r, "win32")
    assert "version: 0.0.1" in yml_hist_win
    assert "url: FlopsDesktop-0.0.1.exe" in yml_hist_win
    assert "sha512: " in yml_hist_win
    assert "size: 0" in yml_hist_win
    assert "releaseDate: '2026-03-08T16:01:07.397112+00:00'" in yml_hist_win

    # Historical minimal Mac record missing optional filename_dmg/sha512/size/closed/release_date
    # while still having both cos_url (zip) and cos_url_dmg (dmg).
    r.set(
        "desktop_release:0.0.4:darwin-arm64",
        json.dumps(
            {
                "filename": "FlopsDesktop-0.0.4-mac.zip",
                "cos_url": "https://synthetic.example/0.0.4.zip",
                "cos_url_dmg": "https://synthetic.example/0.0.4.dmg",
                "published": True,
            }
        ),
    )
    r.sadd("desktop_releases", "0.0.4:darwin-arm64")
    yml_hist_mac = desktop_mod.get_latest_yml_content(r, "darwin-arm64")
    assert "version: 0.0.4" in yml_hist_mac
    assert "url: FlopsDesktop-0.0.4-mac.zip" in yml_hist_mac

    # 2. Representative live 0.6.1 records across all 3 platforms + higher beta/incomplete/closed traps
    #    must never 404 or downgrade and must match exact latest*.yml format.
    r.set(
        "desktop_release:0.6.1:win32",
        json.dumps(
            {
                "version": "0.6.1",
                "platform": "win32",
                "filename": "FlopsDesktop Setup 0.6.1.exe",
                "cos_url": "https://synthetic.example/win-0.6.1.exe",
                "sha512": "sha-win-061",
                "size": 196980256,
                "published": True,
                "closed": False,
                "release_date": "2026-12-22T09:09:59.762677+00:00",
                "uploaded_at": "2026-12-22T09:09:59.762677+00:00",
            }
        ),
    )
    r.set(
        "desktop_release:0.6.1:darwin-arm64",
        json.dumps(
            {
                "version": "0.6.1",
                "platform": "darwin-arm64",
                "filename": "FlopsDesktop-0.6.1-mac.zip",
                "filename_dmg": "FlopsDesktop-0.6.1.dmg",
                "cos_url": "https://synthetic.example/mac-arm64-0.6.1.zip",
                "cos_url_dmg": "https://synthetic.example/mac-arm64-0.6.1.dmg",
                "sha512": "sha-arm64-061",
                "size": 233942560,
                "published": True,
                "closed": False,
                "release_date": "2026-12-22T08:41:32.928078+00:00",
                "uploaded_at": "2026-12-22T08:41:32.928078+00:00",
            }
        ),
    )
    r.set(
        "desktop_release:0.6.1:darwin-x64",
        json.dumps(
            {
                "version": "0.6.1",
                "platform": "darwin-x64",
                "filename": "FlopsDesktop-0.6.1-x64-mac.zip",
                "filename_dmg": "FlopsDesktop-0.6.1-x64.dmg",
                "cos_url": "https://synthetic.example/mac-x64-0.6.1.zip",
                "cos_url_dmg": "https://synthetic.example/mac-x64-0.6.1.dmg",
                "sha512": "sha-x64-061",
                "size": 243167233,
                "published": True,
                "closed": False,
                "release_date": "2026-12-22T09:56:36.746295+00:00",
                "uploaded_at": "2026-12-22T09:56:36.746295+00:00",
            }
        ),
    )
    r.sadd("desktop_releases", "0.6.1:win32", "0.6.1:darwin-arm64", "0.6.1:darwin-x64")

    # Add higher non-official records (beta tag, channel=beta, incomplete mac, closed) on all platforms.
    _seed_release(r, "0.7.0-beta.1", "win32", published=True)
    _seed_release(r, "0.7.0", "win32", published=True, extra={"channel": "beta"})
    _seed_release(r, "0.7.1", "darwin-arm64", published=True, complete_mac=False)
    _seed_release(r, "0.7.2-rc.1", "darwin-x64", published=True)
    _seed_release(r, "0.7.3", "darwin-x64", published=False, closed=True)

    for plat, expected_fn, expected_admin in [
        ("win32", "FlopsDesktop Setup 0.6.1.exe", "true"),
        ("darwin-arm64", "FlopsDesktop-0.6.1-mac.zip", "false"),
        ("darwin-x64", "FlopsDesktop-0.6.1-x64-mac.zip", "false"),
    ]:
        yml = desktop_mod.get_latest_yml_content(r, plat)
        latest = desktop_mod.get_latest_official_release(r, plat)
        assert latest is not None and latest["version"] == "0.6.1"
        assert "version: 0.6.1" in yml
        assert f"url: {expected_fn}" in yml
        assert f"path: {expected_fn}" in yml
        assert f"isAdminRightsRequired: {expected_admin}" in yml

    # 3. Non-x.y.z versions (4-part, 2-part, leading zero) rejected by electron-updater's semver.parse
    #    must NEVER poison latest*.yml or trigger desktop release push events.
    published_calls: List[Tuple[str, str]] = []
    monkeypatch.setattr(
        desktop_events,
        "publish_desktop_release",
        lambda _rc, plat, rel: (published_calls.append((plat, str(rel.get("version") or ""))), True)[1],
    )
    for invalid_ver in ("0.6.1.0", "0.9", "0.6.02", "v0.9.0"):
        _seed_release(r, invalid_ver, "win32", published=False)
        desktop_mod.set_release_published(r, invalid_ver, "win32", True)
    assert published_calls == []
    latest_after_invalid = desktop_mod.get_latest_official_release(r, "win32")
    assert latest_after_invalid is not None and latest_after_invalid["version"] == "0.6.1"
    assert "version: 0.6.1" in desktop_mod.get_latest_yml_content(r, "win32")

    # 4. Multi-digit minor/patch ordering (0.6.10 > 0.6.2) and channel="prod" compatibility.
    _seed_release(r, "0.6.2", "win32", published=True)
    _seed_release(r, "0.6.10", "win32", published=True, extra={"channel": "prod"})
    latest_multi = desktop_mod.get_latest_official_release(r, "win32")
    assert latest_multi is not None and latest_multi["version"] == "0.6.10"
    assert "version: 0.6.10" in desktop_mod.get_latest_yml_content(r, "win32")


