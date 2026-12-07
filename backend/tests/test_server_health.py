"""Unit and integration tests for admin-only GET /api/admin/server-health."""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from uuid import uuid4

import pytest
import redis
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from subsystems.server_health_system import (
    ADMIN_HEALTH_CACHE_CONTROL,
    DEFAULT_METRICS_PATH,
    ServerHealthCache,
    empty_admin_health_snapshot,
    install as install_server_health,
    parse_metrics_record,
    read_latest_metrics_sample,
)
from subsystems.server_health_system import health as health_mod

ADMIN_HEALTH_PATH = "/api/admin/server-health"
OLD_PUBLIC_HEALTH_PATH = "/api/public/server-health"

ALLOWED_ADMIN_KEYS = {
    "status",
    "freshness",
    "sampled_at",
    "memory",
    "cpu",
    "swap",
    "root_disk",
}
FORBIDDEN_LEAK_TOKENS = (
    "top_procs",
    "cmdline",
    "psi_mem",
    "snapshot_triggered",
    "load1",
    "/var/log",
    "metrics.jsonl",
    "snapshots.jsonl",
    "permission_denied",
    "history",
    "samples",
)


def _make_metrics_line(
    ts_utc: datetime,
    *,
    mem_used_pct: float | None = 48.5,
    mem_high: bool = False,
    swap_used_pct: float | None = 0.5,
    cpu_pct: float | None = 22.0,
    cpu_iowait_pct: float | None = 0.4,
    root_disk_used_pct: float | None = 65.0,
    psi_mem: Dict[str, Any] | None = None,
    include_ts_utc: bool = True,
) -> bytes:
    ts_bj = ts_utc.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    record: Dict[str, Any] = {
        "ts": ts_bj,
        "mem_total_mib": 30820.5,
        "mem_avail_mib": 15800.0,
        "mem_used_mib": 15020.5,
        "mem_used_pct": mem_used_pct,
        "swap_total_mib": 4096.0,
        "swap_free_mib": 4075.0,
        "swap_used_mib": 21.0,
        "swap_used_pct": swap_used_pct,
        "cpu_pct": cpu_pct,
        "cpu_iowait_pct": cpu_iowait_pct,
        "load1": 1.2,
        "load5": 1.4,
        "load15": 1.1,
        "psi_mem": (
            psi_mem
            if psi_mem is not None
            else {"some_avg10": 0.0, "some_avg60": 0.1, "full_avg60": 0.0}
        ),
        "root_disk": {
            "total_gib": 251.86,
            "used_gib": 160.0,
            "avail_gib": 91.86,
            "used_pct": root_disk_used_pct,
        },
        "mem_high": mem_high,
        "snapshot_triggered": False,
    }
    if include_ts_utc:
        record["ts_utc"] = ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")


def _assert_sanitized_admin_payload(payload: Dict[str, Any]) -> None:
    assert set(payload.keys()) == ALLOWED_ADMIN_KEYS
    assert payload["status"] in ("healthy", "degraded", "unknown")
    assert payload["freshness"] in ("fresh", "stale")
    assert payload["sampled_at"] is None or isinstance(payload["sampled_at"], str)
    for section, keys in (
        ("memory", {"used_pct", "used_mib", "avail_mib", "total_mib"}),
        ("cpu", {"used_pct", "iowait_pct"}),
        ("swap", {"used_pct", "used_mib", "total_mib"}),
        ("root_disk", {"used_pct", "used_gib", "avail_gib", "total_gib"}),
    ):
        val = payload[section]
        assert val is None or set(val.keys()) == keys
    serialized = json.dumps(payload).lower()
    for forbidden in FORBIDDEN_LEAK_TOKENS:
        assert forbidden not in serialized, f"leaked token {forbidden!r} in {payload!r}"


def _build_isolated_admin_app(
    *,
    metrics_path: Path,
    poll_interval_seconds: float = 60.0,
    stale_after_seconds: float = 30.0,
    now_fn: Any = None,
    admin_user_id: str = "synthetic-admin",
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install_server_health(
        app,
        metrics_path=metrics_path,
        poll_interval_seconds=poll_interval_seconds,
        stale_after_seconds=stale_after_seconds,
        now_fn=now_fn,
    )

    def _auth_dep(request: Request) -> str:
        auth = request.headers.get("authorization")
        if not auth:
            raise HTTPException(status_code=401, detail="Authorization required")
        return auth.removeprefix("Bearer ").strip()

    @app.get(ADMIN_HEALTH_PATH)
    async def _route(request: Request, user_id: str = Depends(_auth_dep)) -> JSONResponse:
        if user_id != admin_user_id:
            raise HTTPException(status_code=403, detail="Access denied. Admin only.")
        cache: ServerHealthCache | None = getattr(request.app.state, "server_health_cache", None)
        body = empty_admin_health_snapshot() if cache is None else cache.get_admin_snapshot()
        return JSONResponse(
            content=body,
            status_code=200,
            headers={"Cache-Control": ADMIN_HEALTH_CACHE_CONTROL},
        )

    return app


def test_parse_metrics_record_classification_missing_values_and_validation() -> None:
    base = datetime(2026, 12, 7, 14, 10, 0, tzinfo=timezone.utc)

    # Complete healthy sample.
    sample = parse_metrics_record(_make_metrics_line(base))
    assert sample is not None
    assert sample.coarse_status == "healthy"
    assert sample.sampled_at == base
    assert sample.sampled_at_iso == "2026-12-07T14:10:00Z"
    assert sample.memory["used_pct"] == 48.5
    assert sample.cpu["used_pct"] == 22.0
    assert sample.swap["used_pct"] == 0.5
    assert sample.root_disk["used_pct"] == 65.0

    # Missing core value (e.g. cold-start cpu_pct=None) marks status unknown unless degraded.
    cold_start = parse_metrics_record(_make_metrics_line(base, cpu_pct=None, psi_mem=None))
    assert cold_start is not None
    assert cold_start.coarse_status == "unknown"
    assert cold_start.cpu["used_pct"] is None
    assert cold_start.memory["used_pct"] == 48.5

    # Missing swap/root_disk also marks status unknown when not degraded.
    missing_disk = parse_metrics_record(_make_metrics_line(base, root_disk_used_pct=None))
    assert missing_disk is not None
    assert missing_disk.coarse_status == "unknown"

    # High memory while cpu_pct is None still surfaces degraded.
    degraded_cold = parse_metrics_record(_make_metrics_line(base, cpu_pct=None, mem_used_pct=90.0))
    assert degraded_cold is not None
    assert degraded_cold.coarse_status == "degraded"

    # Fallback to Beijing +08:00 timestamp when ts_utc is omitted.
    bj_only = parse_metrics_record(_make_metrics_line(base, include_ts_utc=False))
    assert bj_only is not None
    assert bj_only.sampled_at == base
    assert bj_only.sampled_at_iso == "2026-12-07T14:10:00Z"

    # Degraded triggers.
    assert parse_metrics_record(_make_metrics_line(base, mem_high=True)).coarse_status == "degraded"  # type: ignore[union-attr]
    assert parse_metrics_record(_make_metrics_line(base, mem_used_pct=88.0)).coarse_status == "degraded"  # type: ignore[union-attr]
    assert parse_metrics_record(_make_metrics_line(base, swap_used_pct=85.0)).coarse_status == "degraded"  # type: ignore[union-attr]
    assert parse_metrics_record(_make_metrics_line(base, cpu_pct=95.0)).coarse_status == "degraded"  # type: ignore[union-attr]
    assert parse_metrics_record(_make_metrics_line(base, root_disk_used_pct=92.0)).coarse_status == "degraded"  # type: ignore[union-attr]
    assert (
        parse_metrics_record(
            _make_metrics_line(base, psi_mem={"some_avg60": 30.0, "full_avg60": 1.0})
        ).coarse_status  # type: ignore[union-attr]
        == "degraded"
    )
    assert (
        parse_metrics_record(
            _make_metrics_line(base, psi_mem={"some_avg60": 5.0, "full_avg60": 12.0})
        ).coarse_status  # type: ignore[union-attr]
        == "degraded"
    )

    # Corrupted / invalid / unrelated lines are rejected cleanly.
    assert parse_metrics_record(b"\xff\xfeinvalid-utf8") is None
    assert parse_metrics_record(b"{not-json") is None
    assert parse_metrics_record(b"[1, 2, 3]") is None
    assert parse_metrics_record(b'{"ts_utc": "2026-12-07T14:10:00Z"}') is None
    assert parse_metrics_record(b'{"ts_utc": "2026-12-07T14:10:00", "mem_used_pct": 10}') is None
    assert parse_metrics_record(b'{"ts_utc": "2026-12-07T14:10:00Z", "mem_used_pct": true}') is None
    assert parse_metrics_record(b'{"ts_utc": "2026-12-07T14:10:00Z", "mem_used_pct": "bad"}') is None


def test_bounded_tail_read_handles_large_file_half_lines_and_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics_file = tmp_path / "metrics.jsonl"
    t0 = datetime(2026, 12, 7, 14, 0, 0, tzinfo=timezone.utc)

    with metrics_file.open("wb") as f:
        for i in range(450):
            f.write(_make_metrics_line(t0 + timedelta(seconds=i), mem_used_pct=40.0))
        latest_ts = t0 + timedelta(seconds=500)
        f.write(_make_metrics_line(latest_ts, mem_used_pct=88.0, mem_high=True))
        f.write(b'{"ts_utc":"2026-12-07T14:08:30Z","mem_used_pct":"corrupt"}\n')
        f.write(b"\xff\xfe\x00broken-utf8\n")
        f.write(b'{"ts_utc":"2026-12-07T14:08:40Z","mem_used_pct":12.3')  # half line, no newline

    assert metrics_file.stat().st_size > 200_000

    bytes_read = 0
    real_os_read = os.read

    def _counting_read(fd: int, n: int) -> bytes:
        nonlocal bytes_read
        chunk = real_os_read(fd, n)
        bytes_read += len(chunk)
        return chunk

    monkeypatch.setattr(health_mod.os, "read", _counting_read)

    max_tail = 4096
    res = read_latest_metrics_sample(metrics_file, max_tail_bytes=max_tail)
    assert res.outcome == "ok"
    assert res.sample is not None
    assert res.sample.sampled_at == latest_ts
    assert res.sample.coarse_status == "degraded"
    assert 0 < bytes_read <= max_tail


def test_rotation_replaces_inode_and_handles_transient_empty_window(tmp_path: Path) -> None:
    metrics_file = tmp_path / "metrics.jsonl"
    rotated_file = tmp_path / "metrics.jsonl.1"
    now = [datetime(2026, 12, 7, 14, 10, 0, tzinfo=timezone.utc)]

    metrics_file.write_bytes(_make_metrics_line(now[0], mem_used_pct=35.0))
    cache = ServerHealthCache(metrics_file, now_fn=lambda: now[0])

    assert cache.refresh_once() == "ok"
    snap1 = cache.get_admin_snapshot()
    _assert_sanitized_admin_payload(snap1)
    assert snap1["status"] == "healthy"
    assert snap1["freshness"] == "fresh"
    assert snap1["sampled_at"] == "2026-12-07T14:10:00Z"
    assert snap1["memory"] is not None and snap1["memory"]["used_pct"] == 35.0

    # Simulate rotation mid-step: active file moved to .1 and new file momentarily empty.
    os.replace(metrics_file, rotated_file)
    metrics_file.write_bytes(b"")
    now[0] += timedelta(seconds=5)
    assert cache.refresh_once() == "no_valid_sample"
    assert cache.get_admin_snapshot()["status"] == "healthy"
    assert cache.get_admin_snapshot()["freshness"] == "fresh"

    # New line lands in the new inode.
    now[0] += timedelta(seconds=5)
    metrics_file.write_bytes(_make_metrics_line(now[0], mem_used_pct=91.0, mem_high=True))
    assert cache.refresh_once() == "ok"
    snap2 = cache.get_admin_snapshot()
    _assert_sanitized_admin_payload(snap2)
    assert snap2["status"] == "degraded"
    assert snap2["freshness"] == "fresh"
    assert snap2["sampled_at"] == "2026-12-07T14:10:10Z"
    assert snap2["memory"] is not None and snap2["memory"]["used_pct"] == 91.0

    # If file disappears completely and stays gone past 30s, transitions to unknown/stale.
    metrics_file.unlink()
    now[0] += timedelta(seconds=31)
    assert cache.refresh_once() == "missing"
    snap3 = cache.get_admin_snapshot()
    _assert_sanitized_admin_payload(snap3)
    assert snap3["status"] == "unknown"
    assert snap3["freshness"] == "stale"
    assert snap3["sampled_at"] == "2026-12-07T14:10:10Z"


def test_stale_data_boundary_and_future_skew(tmp_path: Path) -> None:
    metrics_file = tmp_path / "metrics.jsonl"
    sample_ts = datetime(2026, 12, 7, 14, 20, 0, tzinfo=timezone.utc)
    metrics_file.write_bytes(_make_metrics_line(sample_ts, mem_used_pct=42.0))

    now = [sample_ts + timedelta(seconds=30)]
    cache = ServerHealthCache(metrics_file, stale_after_seconds=30.0, now_fn=lambda: now[0])
    assert cache.refresh_once() == "ok"

    # Exactly 30.0s old -> still fresh.
    fresh = cache.get_admin_snapshot()
    assert fresh["status"] == "healthy"
    assert fresh["freshness"] == "fresh"
    assert fresh["sampled_at"] == "2026-12-07T14:20:00Z"

    # 30.1s old -> unknown/stale purely in memory without touching disk.
    now[0] = sample_ts + timedelta(seconds=30, milliseconds=100)
    stale = cache.get_admin_snapshot()
    assert stale["status"] == "unknown"
    assert stale["freshness"] == "stale"
    assert stale["sampled_at"] == "2026-12-07T14:20:00Z"

    # Far-future sample (> 15s ahead of current clock) -> unknown/stale.
    now[0] = sample_ts - timedelta(seconds=60)
    skewed = cache.get_admin_snapshot()
    assert skewed["status"] == "unknown"
    assert skewed["freshness"] == "stale"


def test_missing_empty_corrupted_permission_denied_and_non_regular_files_never_report_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 7, 14, 30, 0, tzinfo=timezone.utc)

    # 1. Missing file -> HTTP 200 with unknown/stale and private, no-store.
    missing_app = _build_isolated_admin_app(
        metrics_path=tmp_path / "does-not-exist.jsonl",
        now_fn=lambda: now,
    )
    with TestClient(missing_app) as client:
        resp = client.get(ADMIN_HEALTH_PATH, headers={"Authorization": "Bearer synthetic-admin"})
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == ADMIN_HEALTH_CACHE_CONTROL
        body = resp.json()
        _assert_sanitized_admin_payload(body)
        assert body == empty_admin_health_snapshot()

    # 2. Only corrupted/half lines.
    corrupt_path = tmp_path / "corrupt.jsonl"
    corrupt_path.write_bytes(b"not-json\n{\"ts_utc\":\"2026-12-07T14:30:00Z\",\"mem_used_pct\":10")
    corrupt_cache = ServerHealthCache(corrupt_path, now_fn=lambda: now)
    assert corrupt_cache.refresh_once() == "no_valid_sample"
    assert corrupt_cache.get_admin_snapshot() == empty_admin_health_snapshot()

    # 3. Symlink & directory rejected safely.
    real_target = tmp_path / "real.jsonl"
    real_target.write_bytes(_make_metrics_line(now))
    link_path = tmp_path / "link.jsonl"
    link_path.symlink_to(real_target)
    assert read_latest_metrics_sample(link_path).outcome == "not_regular_file"
    assert read_latest_metrics_sample(tmp_path).outcome == "not_regular_file"

    # 4. Permission denied (real chmod 0o000 when non-root, plus explicit PermissionError test).
    unreadable = tmp_path / "unreadable.jsonl"
    unreadable.write_bytes(_make_metrics_line(now))
    perm_cache = ServerHealthCache(unreadable, now_fn=lambda: now)
    assert perm_cache.refresh_once() == "ok"
    assert perm_cache.get_admin_snapshot()["status"] == "healthy"

    if os.geteuid() != 0:
        unreadable.chmod(0o000)
        try:
            assert perm_cache.refresh_once() == "permission_denied"
            assert perm_cache.get_admin_snapshot() == empty_admin_health_snapshot()
        finally:
            unreadable.chmod(stat.S_IRUSR | stat.S_IWUSR)
        assert perm_cache.refresh_once() == "ok"
        assert perm_cache.get_admin_snapshot()["status"] == "healthy"

    def _deny_open(*_args: Any, **_kwargs: Any) -> int:
        raise PermissionError("denied")

    monkeypatch.setattr(health_mod.os, "open", _deny_open)
    assert perm_cache.refresh_once() == "permission_denied"
    assert perm_cache.get_admin_snapshot() == empty_admin_health_snapshot()


def test_frequent_requests_perform_zero_file_reads_and_never_block_on_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics_file = tmp_path / "metrics.jsonl"
    now = datetime(2026, 12, 7, 14, 40, 0, tzinfo=timezone.utc)
    metrics_file.write_bytes(_make_metrics_line(now, mem_used_pct=45.0))

    open_calls: List[str] = []
    real_os_open = os.open

    def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if str(path) == str(metrics_file):
            open_calls.append(str(path))
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(health_mod.os, "open", _spy_open)

    app = _build_isolated_admin_app(
        metrics_path=metrics_file,
        poll_interval_seconds=3600.0,
        now_fn=lambda: now,
    )
    auth_headers = {"Authorization": "Bearer synthetic-admin"}
    with TestClient(app) as client:
        assert len(open_calls) == 1
        open_calls.clear()

        for _ in range(200):
            resp = client.get(ADMIN_HEALTH_PATH, headers=auth_headers)
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == ADMIN_HEALTH_CACHE_CONTROL
            body = resp.json()
            _assert_sanitized_admin_payload(body)
            assert body["status"] == "healthy"
            assert body["freshness"] == "fresh"
            assert body["memory"]["used_pct"] == 45.0
        assert open_calls == []

        # Even while a slow background refresh holds the refresh lock, HTTP read returns immediately.
        cache: ServerHealthCache = app.state.server_health_cache
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_refresh_lock() -> None:
            with cache._refresh_lock:  # pyright: ignore[reportPrivateUsage]
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_refresh_lock, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=2.0)
        try:
            t0 = time.monotonic()
            resp = client.get(ADMIN_HEALTH_PATH, headers=auth_headers)
            elapsed = time.monotonic() - t0
            assert resp.status_code == 200
            assert elapsed < 0.5
            assert open_calls == []
        finally:
            release_lock.set()
            holder.join(timeout=2.0)

    assert app.state.server_health_task is None


def test_background_lifecycle_task_periodically_refreshes_cache(tmp_path: Path) -> None:
    metrics_file = tmp_path / "metrics.jsonl"
    now = [datetime(2026, 12, 7, 14, 50, 0, tzinfo=timezone.utc)]
    metrics_file.write_bytes(_make_metrics_line(now[0], mem_used_pct=40.0))

    app = _build_isolated_admin_app(
        metrics_path=metrics_file,
        poll_interval_seconds=0.05,
        now_fn=lambda: now[0],
    )
    auth_headers = {"Authorization": "Bearer synthetic-admin"}
    with TestClient(app) as client:
        assert client.get(ADMIN_HEALTH_PATH, headers=auth_headers).json()["status"] == "healthy"

        now[0] += timedelta(seconds=10)
        with metrics_file.open("ab") as f:
            f.write(_make_metrics_line(now[0], mem_used_pct=92.0, mem_high=True))

        deadline = time.monotonic() + 2.0
        latest: Dict[str, Any] | None = None
        while time.monotonic() < deadline:
            latest = client.get(ADMIN_HEALTH_PATH, headers=auth_headers).json()
            if latest["status"] == "degraded":
                break
            time.sleep(0.03)
        assert latest is not None
        assert latest["status"] == "degraded"
        assert latest["freshness"] == "fresh"
        assert latest["sampled_at"] == "2026-12-07T14:50:10Z"
        assert latest["memory"]["used_pct"] == 92.0

    assert app.state.server_health_task is None


def test_real_server_app_admin_auth_matrix_and_old_public_route_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: Any
) -> None:
    import server as flops_server
    from infra import redis_clients
    from subsystems.admin_system import api as admin_api

    # 1. Old unreleased anonymous public route must NOT exist.
    public_routes = [
        r for r in flops_server.app.routes if getattr(r, "path", None) == OLD_PUBLIC_HEALTH_PATH
    ]
    assert public_routes == []

    # Admin route must exist exactly once.
    admin_routes = [
        r for r in flops_server.app.routes if getattr(r, "path", None) == ADMIN_HEALTH_PATH
    ]
    assert len(admin_routes) == 1

    # Wire isolated sandbox Redis + synthetic admin/regular users (zero real user IDs).
    metrics_file = tmp_path / "metrics.jsonl"
    sample_ts = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    metrics_file.write_bytes(_make_metrics_line(sample_ts, mem_used_pct=51.2, cpu_pct=19.8))
    cache = ServerHealthCache(metrics_file, now_fn=lambda: sample_ts + timedelta(seconds=5))
    assert cache.refresh_once() == "ok"

    synthetic_admin_id = f"synthetic-admin-{uuid4().hex[:8]}"
    synthetic_user_id = f"synthetic-user-{uuid4().hex[:8]}"
    admin_token = uuid4().hex
    user_token = uuid4().hex

    with redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=1) as backing:
        assert backing.ping()
        backing.setex(f"access_token_lookup:{admin_token}", 120, synthetic_admin_id)
        backing.setex(f"access_token:{synthetic_admin_id}:{admin_token}", 120, "synthetic")
        backing.setex(f"access_token_lookup:{user_token}", 120, synthetic_user_id)
        backing.setex(f"access_token:{synthetic_user_id}:{user_token}", 120, "synthetic")

        monkeypatch.setattr(flops_server, "redis_client_user", backing)
        monkeypatch.setattr(redis_clients, "redis_client_user", backing)
        monkeypatch.setattr(flops_server.app.state, "redis_user", backing, raising=False)
        monkeypatch.setattr(admin_api, "redis_client_user", backing)
        monkeypatch.setattr(admin_api, "ADMIN_USER_IDS", (synthetic_admin_id,))
        monkeypatch.setattr(flops_server.app.state, "server_health_cache", cache, raising=False)

        client = TestClient(flops_server.app)

        # Old public route returns 404.
        old_resp = client.get(OLD_PUBLIC_HEALTH_PATH)
        assert old_resp.status_code == 404

        # Unauthenticated (no login) -> 401.
        no_auth = client.get(ADMIN_HEALTH_PATH)
        assert no_auth.status_code == 401

        # Authenticated non-admin -> 403 (both Bearer header and SSO cookie).
        non_admin_bearer = client.get(
            ADMIN_HEALTH_PATH,
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert non_admin_bearer.status_code == 403

        non_admin_cookie = client.get(
            ADMIN_HEALTH_PATH,
            cookies={"estore_access_token": user_token},
        )
        assert non_admin_cookie.status_code == 403

        # Authenticated admin (Bearer header) -> 200, private/no-store, zero disk reads.
        open_calls: List[str] = []
        real_os_open = os.open

        def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if str(path) == str(metrics_file):
                open_calls.append(str(path))
            return real_os_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(health_mod.os, "open", _spy_open)

        admin_bearer = client.get(
            ADMIN_HEALTH_PATH,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert admin_bearer.status_code == 200
        assert admin_bearer.headers.get("cache-control") == ADMIN_HEALTH_CACHE_CONTROL
        body = admin_bearer.json()
        _assert_sanitized_admin_payload(body)
        assert body["status"] == "healthy"
        assert body["freshness"] == "fresh"
        assert body["sampled_at"] == "2026-12-07T15:00:00Z"
        assert body["memory"]["used_pct"] == 51.2
        assert body["cpu"]["used_pct"] == 19.8

        # Authenticated admin (SSO cookie) -> 200 as well.
        admin_cookie = client.get(
            ADMIN_HEALTH_PATH,
            cookies={"estore_access_token": admin_token},
        )
        assert admin_cookie.status_code == 200
        assert admin_cookie.headers.get("cache-control") == ADMIN_HEALTH_CACHE_CONTROL
        assert admin_cookie.json() == body
        assert open_calls == []

        # Strictly read-only: write methods rejected with 405.
        for method in ("post", "put", "delete", "patch"):
            mresp = getattr(client, method)(
                ADMIN_HEALTH_PATH,
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert mresp.status_code == 405


def test_real_host_metrics_sample_read_only_if_present() -> None:
    if not DEFAULT_METRICS_PATH.exists() or not os.access(DEFAULT_METRICS_PATH, os.R_OK):
        pytest.skip("host-health-monitor metrics.jsonl not present or not readable in this environment")

    res = read_latest_metrics_sample(DEFAULT_METRICS_PATH)
    assert res.outcome == "ok"
    assert res.sample is not None
    assert res.sample.coarse_status in ("healthy", "degraded", "unknown")
    assert res.sample.sampled_at.tzinfo == timezone.utc
    assert res.sample.sampled_at_iso.endswith("Z")

    cache = ServerHealthCache(DEFAULT_METRICS_PATH)
    assert cache.refresh_once() == "ok"
    snap = cache.get_admin_snapshot()
    _assert_sanitized_admin_payload(snap)
    assert snap["sampled_at"] is not None
    assert snap["memory"] is not None
    assert snap["root_disk"] is not None
