import fcntl
import json
import os
from pathlib import Path

import httpx
import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from infra.maintenance_gate import AccountMaintenanceGate
from scripts.account_peer_harness import isolated_http
from scripts.account_window_flops import guarded_environment, verify_named_connection
from scripts.account_window_admission import close_admission, require_writer_lock


def test_direct_http_keepalive_and_executor_websocket(tmp_path, monkeypatch):
    from redis import Redis
    import server

    tmp_path.chmod(0o700)
    marker = tmp_path / "admission"
    user_redis = Redis(db=7)
    monkeypatch.setattr(server.app.state, "redis_user", user_redis, raising=False)
    monkeypatch.setattr(server, "redis_client_user", user_redis)
    token = server.issue_or_reuse_access_token(user_redis, "synthetic-maintenance-user", "maintenance")
    guarded_app = AccountMaintenanceGate(server.app, marker)

    def authenticate(ws):
        ws.send(json.dumps({"type": "auth", "device_id": "synthetic-maintenance-executor",
                            "access_token": token, "core_version": "99.0.0"}))
        assert json.loads(ws.recv(timeout=5))["type"] == "auth_ok"

    with isolated_http(guarded_app) as base:
        ws_base = base.replace("http:", "ws:")
        with httpx.Client(base_url=base, trust_env=False) as client:
            initial = client.get("/api/server-info")
            assert initial.status_code == 200
            http_socket = initial.extensions["network_stream"]
            with connect(ws_base + "/api/ws/executor") as ws:
                authenticate(ws)
                marker.touch(mode=0o600)
                blocked = client.get("/api/server-info")
                assert blocked.status_code == 503
                assert blocked.extensions["network_stream"] is http_socket
                assert blocked.headers["Retry-After"] == "60"
                assert client.post("/api/login", json={}).status_code == 503
                assert client.get("/openapi.json").status_code == 200
                with pytest.raises(InvalidStatus) as denied:
                    connect(ws_base + "/api/ws/terminal")
                assert denied.value.response.status_code == 403
                ws.ping().wait(timeout=5)

            with connect(ws_base + "/api/ws/executor") as ws:
                authenticate(ws)
            marker.unlink()
            assert client.get("/api/server-info").status_code == 200
            tmp_path.chmod(0o755)
            assert client.get("/api/server-info").status_code == 503


@pytest.mark.parametrize("mode,sql", [("authority", "1"), ("legacy", "0")])
def test_launcher_protects_both_directions(tmp_path, mode, sql):
    tmp_path.chmod(0o700)
    gate = tmp_path / "admission"
    release = tmp_path / ("release-" + mode)
    current = {"FLOPS_USER_REDIS_URL_FILE": "/synthetic/redis.uri", "FLOPS_ACCOUNT_PEERS": "synthetic"}
    with pytest.raises(FileNotFoundError):
        guarded_environment(current, mode=mode, gate=gate, release_marker=release)
    gate.touch(mode=0o600)
    env = guarded_environment(current, mode=mode, gate=gate, release_marker=release)
    assert env["FLOPS_SQLITE_ACCOUNTS"] == sql
    assert ("FLOPS_ACCOUNT_PEERS" in env) is (mode == "authority")
    assert Path(env["FLOPS_ACCOUNT_MAINTENANCE_FILE"]) == gate
    assert Path(env["FLOPS_EXECUTOR_RECONCILE_RELEASE_FILE"]) == release
    release.touch()
    with pytest.raises(ValueError, match="fresh"):
        guarded_environment(current, mode=mode, gate=gate, release_marker=release)


def test_writer_lock_and_unsupported_listener_fail_closed(tmp_path):
    marker = tmp_path / "admission"
    lock = tmp_path / "writer.lock"
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    with os.fdopen(fd, "rb") as writer:
        with pytest.raises(RuntimeError, match="has not acquired"):
            require_writer_lock(lock, writer.fileno())
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_writer_lock(lock, writer.fileno())
        with lock.open("rb") as duplicate:
            with pytest.raises(BlockingIOError):
                require_writer_lock(lock, duplicate.fileno())

        from fastapi import FastAPI
        app = FastAPI()

        @app.get("/api/server-info")
        def healthy():
            return {"ok": True}

        with isolated_http(app) as base:
            with pytest.raises(RuntimeError, match="did not confirm"):
                close_admission(marker, int(base.rsplit(":", 1)[1]))
        assert not marker.exists()


def test_launcher_checks_named_db_without_connecting(tmp_path):
    credential = tmp_path / "redis.uri"
    credential.touch(mode=0o600)
    env = {"FLOPS_USER_REDIS_URL_FILE": str(credential)}
    credential.write_text("unix:///synthetic/missing?db=7&username=synthetic-authority")
    verify_named_connection(env)
    credential.write_text("unix:///synthetic/missing?db=7&username=default")
    with pytest.raises(ValueError, match="named Redis identity"):
        verify_named_connection(env)
    credential.write_text("unix:///synthetic/missing?db=17&username=synthetic-authority")
    with pytest.raises(ValueError, match="DB7"):
        verify_named_connection(env)
    credential.chmod(0o644)
    with pytest.raises(ValueError, match="private regular"):
        verify_named_connection(env)
