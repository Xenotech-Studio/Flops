"""设备级端口控制经账号认证和既有 executor WS 的隔离路由。"""
from __future__ import annotations

import json
import os
import threading
import tempfile
from pathlib import Path
from typing import Any, Dict

import config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

_key_dir = Path(tempfile.mkdtemp(prefix="flops-portctl-keys-"))
_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
(_key_dir / "transport.priv").write_bytes(_private.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption()))
(_key_dir / "dad2026_priv.pem").write_bytes(_private.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption()))
(_key_dir / "dad2026_pub.pem").write_bytes(_private.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
# 只在本机没配真实路径时补一把一次性 key（同 test_fork）。无条件覆写会在 server
# 已被先前测试导入后把 config 与进程内 TRANSPORT_KEY 撕裂，test_transport_key 随之挂。
if not getattr(config, "FLOPS_TRANSPORT_PRIVATE_KEY_PATH", None):
    config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(_key_dir / "transport.priv")
os.environ["FLOPS_DAD2026_KEY_DIR"] = str(_key_dir)

import server  # noqa: E402


def _login(r: Any, user_id: str) -> str:
    token = f"pf-control-{user_id}"
    r.set(f"access_token:{user_id}:{token}", "test-device")
    r.set(f"access_token_lookup:{token}", user_id)
    return token


def _executor_auth(ws: Any, token: str, device_id: str) -> None:
    ws.send_json({"type": "auth", "access_token": token, "device_id": device_id,
                  "device_name": device_id, "workspace_root": "/tmp",
                  "capabilities": ["executor.portfwd.control.v1"], "core_version": "999.0.0"})
    assert ws.receive_json()["type"] == "auth_ok"


def _roundtrip(client_ws: Any, executor_ws: Any, request: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
    received: Dict[str, Any] = {}

    def executor() -> None:
        command = executor_ws.receive_json()
        received.update(command)
        executor_ws.send_json({"type": "portfwd_control_result", "request_id": command["request_id"],
                               "ok": True, "result": result})

    worker = threading.Thread(target=executor)
    worker.start()
    client_ws.send_json(request)
    reply = client_ws.receive_json()
    worker.join(5)
    assert not worker.is_alive()
    return {"reply": reply, "command": received}  # type: ignore[return-value]


def test_same_account_device_status_export_and_revoke_are_explicit() -> None:
    with TestClient(server.app) as client:
        r = client.app.state.redis_user
        token = _login(r, "pf_owner")
        with client.websocket_connect("/api/ws/executor") as executor_ws:
            _executor_auth(executor_ws, token, "dev_target")

            with client.websocket_connect("/api/ws/port-control") as control:
                got = _roundtrip(control, executor_ws,
                                 {"access_token": token, "device_id": "dev_target", "op": "status"},
                                 {"exports": [], "imports": []})
                assert got["command"]["op"] == "status"
                assert got["reply"]["result"]["exports"] == []

            with client.websocket_connect("/api/ws/port-control") as control:
                got = _roundtrip(control, executor_ws,
                                 {"access_token": token, "device_id": "dev_target", "op": "export",
                                  "port": 5173, "name": "vite"},
                                 {"export": "ex_test", "port": 5173, "name": "vite"})
                assert {k: got["command"][k] for k in ("op", "port", "name")} == {
                    "op": "export", "port": 5173, "name": "vite"}

            with client.websocket_connect("/api/ws/port-control") as control:
                got = _roundtrip(control, executor_ws,
                                 {"access_token": token, "device_id": "dev_target", "op": "revoke",
                                  "id": "ex_test"}, {"revoked": "export", "export": "ex_test"})
                assert got["command"]["op"] == "revoke"
                assert got["command"]["id"] == "ex_test"


def test_cross_account_cannot_address_target_executor() -> None:
    with TestClient(server.app) as client:
        r = client.app.state.redis_user
        owner = _login(r, "pf_owner_cross")
        attacker = _login(r, "pf_other_cross")
        with client.websocket_connect("/api/ws/executor") as executor_ws:
            _executor_auth(executor_ws, owner, "dev_private")
            with client.websocket_connect("/api/ws/port-control") as control:
                control.send_json({"access_token": attacker, "device_id": "dev_private",
                                   "op": "export", "port": 5173})
                assert control.receive_json()["error"] == "device_not_found"


def test_bad_port_and_shared_alias_are_rejected_before_executor_dispatch() -> None:
    with TestClient(server.app) as client:
        r = client.app.state.redis_user
        token = _login(r, "pf_validation")
        r.set("local_executor:pf_validation:dev_missing", json.dumps({
            "user_id": "pf_validation", "device_id": "dev_missing",
            "capabilities": ["executor.portfwd.control.v1"],
        }))
        with client.websocket_connect("/api/ws/port-control") as control:
            control.send_json({"access_token": token, "device_id": "dev_missing",
                               "op": "export", "port": 0})
            assert control.receive_json()["error"] == "bad_port"
        with client.websocket_connect("/api/ws/port-control") as control:
            control.send_json({"access_token": token, "device_id": "device@shared:owner",
                               "op": "status"})
            assert control.receive_json()["error"] == "bad_device"
