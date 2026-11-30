"""Synthetic accounts and a loopback-only CONNECT fixture."""
import asyncio
import json
import socket
import socketserver
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import redis
from fastapi import FastAPI, WebSocketDisconnect
from starlette.testclient import TestClient

from agent.llm_system.official_subscription import set_subscription_tier
from agent.llm_system.user_entitlements import MAPPING_KEY, get_subscription_mapping
from subsystems.admin_system import api as admin_api
from subsystems.user_system.user_apis import create_get_current_user_id_dependency
from agent.member_proxy_system import api
from agent.member_proxy_system.data import ProxyError, charge
from agent.member_proxy_system.egress import Egress
from infra import redis_clients
from subsystems.port_relay_system.protocol import STREAM_WINDOW, decode_data, encode_data

PATH = "/api/ws/member-proxy/v1"


@pytest.fixture
def account_fixture(request, monkeypatch):
    r = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket, db=7)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    user = f"fixture-member-proxy-{uuid.uuid4().hex}"
    token = uuid.uuid4().hex
    r.setex(f"access_token_lookup:{token}", 60, user)
    r.setex(f"access_token:{user}:{token}", 60, "fixture")
    r.set(MAPPING_KEY, '{"shareholder":["member_proxy"],"founder":["member_proxy"]}', nx=True)
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(admin_api.router)
    app.state.redis_user = r
    monkeypatch.setattr(admin_api, "_current_user_id_impl", create_get_current_user_id_dependency(app))
    monkeypatch.setattr(admin_api, "ADMIN_USER_IDS", set(), raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        yield r, user, token, client
    r.delete(f"access_token_lookup:{token}", f"access_token:{user}:{token}",
             f"official_subscription:{user}", f"member_proxy_usage:{user}", MAPPING_KEY)
    r.close()


@pytest.fixture
def upstream(monkeypatch):
    class EchoConnect(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(3)
            header = self.rfile.readline(), self.rfile.readline(), self.rfile.readline()
            self.server.headers.append(header)
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            while data := self.rfile.read1(32768):
                self.wfile.write(data)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), EchoConnect) as server:
        server.headers = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", f"http://127.0.0.1:{server.server_address[1]}")
        try:
            yield server.headers
        finally:
            server.shutdown()
            thread.join()


def hello(ws, token, host="93.184.216.34", port=443):
    ws.send_json({"type": "hello", "version": 1, "access_token": token, "host": host, "port": port})


def assert_error(ws, code, close=1008):
    assert ws.receive_json() == {"type": "error", "code": code}
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_text()
    assert exc.value.code == close


def test_policy_and_gate(account_fixture, upstream):
    _, user, token, client = account_fixture
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(PATH, headers={"Origin": "https://fixture.invalid"}):
            pytest.fail("accepted browser origin")
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"ws://testserver{PATH}"):
            pytest.fail("accepted plaintext transport")
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, "synthetic-invalid")
        assert_error(ws, "invalid_token")
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert_error(ws, "membership_required")
    set_subscription_tier(user, "shareholder")
    for host, port in [("127.0.0.1", 443), ("169.254.169.254", 443), ("168.63.129.16", 443),
                       ("224.0.0.1", 443), ("::ffff:127.0.0.1", 443), ("93.184.216.34", 7890)]:
        with client.websocket_connect(f"wss://testserver{PATH}") as ws:
            hello(ws, token, host, port)
            assert_error(ws, "target_denied")
    assert upstream == []


@pytest.mark.parametrize("revoke", ["subscription", "token"])
def test_echo_metering_and_revocation(account_fixture, upstream, monkeypatch, revoke):
    r, user, token, client = account_fixture
    monkeypatch.setattr(api, "REVALIDATE_INTERVAL_S", 0.1)
    if revoke == "subscription":
        set_subscription_tier(user, "founder")
    else:
        # Legacy records must use the official compatibility semantics.
        r.set(f"official_subscription:{user}", '{"active":true}')
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert ws.receive_json() == {"type": "ready", "window": STREAM_WINDOW}
        ws.send_bytes(encode_data(1, b"hello"))
        messages = [ws.receive(), ws.receive()]
        assert [decode_data(m["bytes"]) for m in messages if "bytes" in m] == [(1, b"hello")]
        assert [m["text"] for m in messages if "text" in m] == ['{"type":"credit","bytes":5}']
        ws.send_json({"type": "credit", "bytes": 5})
        assert r.hget(f"member_proxy_usage:{user}", "bytes") == b"10"
        if revoke == "subscription":
            set_subscription_tier(user, "none")
        else:
            r.delete(f"access_token:{user}:{token}")
        assert_error(ws, "revoked")
    assert upstream == [(b"CONNECT 93.184.216.34:443 HTTP/1.1\r\n",
                         b"Host: 93.184.216.34:443\r\n", b"\r\n")]


def test_entitlement_admin_self_query_and_live_mapping(account_fixture, upstream, monkeypatch):
    r, user, token, client = account_fixture
    monkeypatch.setattr(api, "REVALIDATE_INTERVAL_S", 0.1)
    admin = f"fixture-entitlement-admin-{uuid.uuid4().hex}"
    admin_token = uuid.uuid4().hex
    r.setex(f"access_token_lookup:{admin_token}", 60, admin)
    r.setex(f"access_token:{admin}:{admin_token}", 60, "fixture")
    monkeypatch.setattr(admin_api, "ADMIN_USER_IDS", {admin})
    headers = {"Authorization": f"Bearer {token}"}
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    mapping = "/api/admin/subscription-entitlements"
    me = "/api/me/entitlements"
    status = "/api/member-proxy/v1/status"

    assert client.get(me).status_code == 401
    assert client.get(me, headers={"Authorization": "Bearer invalid"}).status_code == 403
    assert client.get(mapping, headers=headers).status_code == 403
    assert client.put(f"{mapping}/shareholder", headers=headers, json={"entitlements": []}).status_code == 403
    admin_cookie = {"Cookie": f"estore_access_token={admin_token}"}
    assert client.get(mapping, headers=admin_cookie).status_code == 200
    assert client.get(me, headers={**headers, "Origin": "https://other.invalid"}).status_code == 403
    for extra_headers in ({}, {"Origin": "https://other.invalid"}, {"Authorization": ""}):
        assert client.put(f"{mapping}/shareholder", headers={**admin_cookie, **extra_headers},
                          json={"entitlements": []}).status_code == 403
    assert client.put(f"{mapping}/none", headers=admin_headers,
                      json={"entitlements": ["member_proxy"]}).status_code == 422
    assert client.put(f"{mapping}/founder", headers=admin_headers,
                      json={"entitlements": ["unknown"]}).status_code == 422
    assert client.get(me, headers=headers).json() == {"entitlements": []}
    assert client.get(status, headers=headers).json()["eligible"] is False

    assert client.get(mapping, headers=admin_headers).json()["tiers"] == [
        {"id": "shareholder", "label": "股东订阅", "entitlements": ["member_proxy"]},
        {"id": "founder", "label": "创始人订阅", "entitlements": ["member_proxy"]},
    ]
    set_subscription_tier(user, "shareholder")
    assert client.get(me, headers=headers).json() == {"entitlements": ["member_proxy"]}
    assert client.get(me, params={"user_id": user}, headers=admin_headers).json() == {"entitlements": []}
    assert client.get(status, headers=headers).json()["eligible"] is True
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert ws.receive_json()["type"] == "ready"
        assert client.put(f"{mapping}/shareholder", headers={**admin_cookie, "Origin": "https://testserver"},
                          json={"entitlements": []}).status_code == 200
        assert_error(ws, "revoked")

    # Read the saved edit from a new Redis client, with no process-local policy state.
    with redis.Redis(unix_socket_path=r.connection_pool.connection_kwargs["path"], db=7) as reader:
        with monkeypatch.context() as patch:
            patch.setattr(redis_clients, "redis_client_user", reader)
            assert get_subscription_mapping() == {"shareholder": [], "founder": ["member_proxy"]}
    assert r.ttl(MAPPING_KEY) == -1
    assert client.get(me, headers=headers).json() == {"entitlements": []}
    assert client.get(status, headers=headers).json()["eligible"] is False
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert_error(ws, "membership_required")

    set_subscription_tier(user, "founder")
    assert client.get(status, headers=headers).json()["eligible"] is True
    # The historical active flag is evaluated as shareholder, including its revocation.
    r.set(f"official_subscription:{user}", '{"active":true}')
    assert client.get(status, headers=headers).json()["eligible"] is False
    assert client.put(f"{mapping}/shareholder", headers=admin_headers,
                      json={"entitlements": ["member_proxy"]}).status_code == 200
    assert client.get(status, headers=headers).json()["eligible"] is True
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert ws.receive_json()["type"] == "ready"
        r.delete(MAPPING_KEY)
        assert_error(ws, "revoked")

    assert client.get(me, headers=headers).status_code == 503
    assert client.get(status, headers=headers).status_code == 503
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert_error(ws, "service_unavailable", close=1013)


def test_quota_and_protocol(account_fixture, upstream, monkeypatch):
    r, user, token, client = account_fixture
    monkeypatch.setattr("agent.member_proxy_system.data.DAILY_BYTES", 16)
    set_subscription_tier(user, "shareholder")
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert ws.receive_json()["type"] == "ready"
        ws.send_bytes(encode_data(2, b"x"))
        assert_error(ws, "protocol_error")
    charge(r, user, 15)
    with client.websocket_connect(f"wss://testserver{PATH}") as ws:
        hello(ws, token)
        assert ws.receive_json()["type"] == "ready"
        ws.send_bytes(encode_data(1, b"no"))
        assert_error(ws, "quota_exceeded")
    assert r.hget(f"member_proxy_usage:{user}", "bytes") == b"15"


def test_dns_rejects_mixed_records_and_returns_only_numeric_target(monkeypatch):
    async def check():
        loop = asyncio.get_running_loop()
        addresses = ["93.184.216.34", "10.0.0.1"]

        async def resolve(name, port, *, family, type):
            assert (name, port, family, type) == ("fixture.example.", 443, socket.AF_INET, socket.SOCK_STREAM)
            return [(family, type, 6, "", (address, port)) for address in addresses]

        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        egress = Egress("127.0.0.1", 1, ())
        with pytest.raises(ProxyError, match="target_denied"):
            await egress.resolve("fixture.example")
        addresses.pop()
        assert await egress.resolve("fixture.example") == "93.184.216.34"

    asyncio.run(check())


@pytest.mark.parametrize("value", ["", "http://127.0.0.1:7890", "http://fixture.example:8888",
                                    "http://name:password@127.0.0.1:8888", "http://192.0.2.1:8888"])
def test_upstream_requires_explicit_private_configuration(monkeypatch, value):
    monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", value)
    with pytest.raises(ProxyError, match="service_unavailable"):
        Egress.from_environment()


def test_upstream_failure_does_not_fall_back(account_fixture, monkeypatch):
    _, user, token, client = account_fixture
    set_subscription_tier(user, "shareholder")
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", f"http://127.0.0.1:{reserved.getsockname()[1]}")
        with client.websocket_connect(f"wss://testserver{PATH}") as ws:
            hello(ws, token)
            assert_error(ws, "upstream_unavailable", 1013)


@pytest.mark.asyncio
async def test_many_same_account_connections_still_authenticate_revoke_and_close(monkeypatch):
    writers = []
    revoked = False
    marker = object()

    class WS:
        url = SimpleNamespace(scheme="wss")
        headers = {}
        app = SimpleNamespace(state=SimpleNamespace(redis_user=marker))

        def __init__(self, token):
            self.incoming = asyncio.Queue()
            self.outgoing = asyncio.Queue()
            self.incoming.put_nowait({"type": "websocket.receive", "text": json.dumps({
                "type": "hello", "version": 1, "access_token": token,
                "host": "93.184.216.34", "port": 443,
            })})

        async def accept(self):
            pass

        async def receive(self):
            return await self.incoming.get()

        async def send_json(self, value):
            await self.outgoing.put(value)

        async def close(self, code, reason=""):
            await self.outgoing.put(code)

    async def backend(operation, *args):
        assert args[0] is marker
        if operation is api.account:
            if args[1] != "synthetic":
                raise ProxyError("invalid_token")
            if revoked:
                raise ProxyError("membership_required")
            return "synthetic-member"
        assert operation is api.charge and args[1:] == ("synthetic-member", 0)

    async def dial(host, *, attempt):
        assert len(attempt) == 32
        assert host == "93.184.216.34"
        writer = Mock()
        writers.append(writer)
        return asyncio.StreamReader(), writer

    monkeypatch.setattr(api, "_backend", backend)
    monkeypatch.setattr(api, "_egress", lambda: SimpleNamespace(connect=dial))
    monkeypatch.setattr(api, "REVALIDATE_INTERVAL_S", .05)
    sockets = [WS("synthetic") for _ in range(140)]
    sessions = [asyncio.create_task(api.member_proxy(ws)) for ws in sockets]
    try:
        replies = await asyncio.wait_for(asyncio.gather(*(ws.outgoing.get() for ws in sockets)), 3)
        assert all(reply["type"] == "ready" for reply in replies)
        assert len(writers) == 140 and not any(writer.close.called for writer in writers)

        invalid = WS("invalid-fixture")
        await asyncio.wait_for(api.member_proxy(invalid), 1)
        assert await invalid.outgoing.get() == {"type": "error", "code": "invalid_token"}
        assert await invalid.outgoing.get() == 1008
        assert len(writers) == 140

        sessions[0].cancel()
        await asyncio.gather(sessions[0], return_exceptions=True)
        writers[0].close.assert_called_once()
        revoked = True
        await asyncio.wait_for(asyncio.gather(*sessions[1:]), 3)
        for ws in sockets[1:]:
            assert await ws.outgoing.get() == {"type": "error", "code": "revoked"}
            assert await ws.outgoing.get() == 1008
        for writer in writers:
            writer.close.assert_called_once()
    finally:
        for task in sessions:
            task.cancel()
        await asyncio.gather(*sessions, return_exceptions=True)


def test_status_is_authenticated_uncached_and_refreshes(account_fixture, upstream):
    r, user, token, client = account_fixture
    path = "/api/member-proxy/v1/status"
    assert client.get(path).status_code == 401
    assert client.get(f"http://testserver{path}", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    headers = {"Authorization": f"Bearer {token}"}
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"eligible": False, "configured": True}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["vary"] == "Authorization"
    set_subscription_tier(user, "founder")
    assert client.get(path, headers=headers).json() == {"eligible": True, "configured": True}
    set_subscription_tier(user, "none")
    assert client.get(path, headers=headers).json() == {"eligible": False, "configured": True}
    r.delete(f"access_token:{user}:{token}")
    assert client.get(path, headers=headers).status_code == 401
    assert upstream == []


def test_unix_bridge_integration(account_fixture, tmp_path, monkeypatch):
    from agent.member_proxy_system.bridge import Bridge

    _, user, token, test_client = account_fixture
    set_subscription_tier(user, "shareholder")

    def websocket_roundtrip():
        with test_client.websocket_connect(f"wss://testserver{PATH}") as ws:
            hello(ws, token)
            assert ws.receive_json()["type"] == "ready"
            ws.send_bytes(encode_data(1, b"through all layers"))
            messages = [ws.receive(), ws.receive()]
            assert [decode_data(m["bytes"]) for m in messages if "bytes" in m] == [(1, b"through all layers")]
            ws.send_json({"type": "credit", "bytes": STREAM_WINDOW + 1})
            assert_error(ws, "protocol_error")

    async def check():
        async def echo(reader, writer):
            while payload := await reader.read(32768):
                writer.write(payload)
                await writer.drain()
            writer.close()

        async with await asyncio.start_server(echo, "127.0.0.1", 0) as target:
            address = target.sockets[0].getsockname()
            real_connect = asyncio.open_connection
            dialed = []

            class FakePeerWriter:
                def __init__(self, writer, host):
                    self.writer = writer
                    self.host = host

                def __getattr__(self, name):
                    return getattr(self.writer, name)

                def get_extra_info(self, name):
                    assert name == "peername"
                    peer = "93.184.216.35" if self.host == "93.184.216.36" else self.host
                    return peer, 443

            async def dial(host, port, *, family, flags):
                assert host in {"93.184.216.34", "93.184.216.36"}
                assert (port, family, flags) == (443, socket.AF_INET, socket.AI_NUMERICHOST)
                dialed.append(host)
                reader, writer = await real_connect(*address)
                return reader, FakePeerWriter(writer, host)

            monkeypatch.setattr(asyncio, "open_connection", dial)
            sock = tmp_path / "proxy.sock"
            monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", f"unix://{sock}")
            async with await asyncio.start_unix_server(Bridge(()).handle, path=sock, limit=1024):
                egress = Egress.from_environment()
                reader, writer = await egress.connect("93.184.216.34")
                writer.write(b"synthetic traffic")
                await writer.drain()
                assert await reader.readexactly(17) == b"synthetic traffic"
                writer.close()
                await writer.wait_closed()

                for authority in (
                    "localhost:443", "127.0.0.1:443", "10.1.2.3:443", "168.63.129.16:443",
                    "93.184.216.34:80", "93.184.216.34:443\r\nProxy-Authorization: synthetic",
                ):
                    denied, client = await asyncio.open_unix_connection(sock)
                    client.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
                    assert (await denied.readline()).startswith(b"HTTP/1.1 403 ")
                    client.close()
                    await client.wait_closed()
                with pytest.raises(ProxyError, match="upstream_unavailable"):
                    await egress.connect("93.184.216.36")
                await asyncio.to_thread(websocket_roundtrip)
                assert dialed == ["93.184.216.34", "93.184.216.36", "93.184.216.34"]

    asyncio.run(asyncio.wait_for(check(), 10))


def test_attempt_id_crosses_wss_and_unix_bridge(account_fixture, monkeypatch, capsys):
    from agent.member_proxy_system import bridge as bridge_module
    from agent.member_proxy_system.bridge import Bridge

    redis_client, user, token, client = account_fixture
    set_subscription_tier(user, "shareholder")
    requested = uuid.uuid4().hex
    dialed = []
    disconnected = threading.Event()
    failure = None

    async def echo(reader, writer):
        try:
            while data := await reader.read(32768):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            disconnected.set()

    class FixtureBridge(Bridge):
        async def _dial(self, target, *, attempt=None):
            dialed.append(attempt)
            if failure == "refusal":
                raise OSError("synthetic upstream connection lost")
            if failure == "stall":
                await asyncio.Future()  # No response until the bridge deadline cancels the dial.
            return await asyncio.open_connection("127.0.0.1", echo_port)

    async def start_echo():
        return await asyncio.start_server(echo, "127.0.0.1", 0)

    path = f"/tmp/flops-proxy-test-{uuid.uuid4().hex}.sock"
    monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", f"unix://{path}")
    monkeypatch.setenv("FLOPS_MEMBER_PROXY_UNIX_ATTEMPT_ID", "1")
    monkeypatch.setattr(api, "REVALIDATE_INTERVAL_S", .05)
    portal = client.portal
    async def start_bridge():
        return await asyncio.start_unix_server(FixtureBridge(()).handle, path=path)

    echo_server = portal.call(start_echo)
    echo_port = echo_server.sockets[0].getsockname()[1]
    bridge = portal.call(start_bridge)
    try:
        def send(ws, credential, **extra):
            ws.send_json({"type": "hello", "version": 1, "access_token": credential,
                          "host": "93.184.216.34", "port": 443, **extra})

        with client.websocket_connect(f"wss://testserver{PATH}") as ws:
            send(ws, "invalid-fixture", attempt_id=requested)
            assert ws.receive_json() == {"type": "error", "code": "invalid_token"}
        assert dialed == []
        # A client may retry or reuse an ID. The ID is observational only.
        with client.websocket_connect(f"wss://testserver{PATH}") as ws:
            send(ws, token, attempt_id=requested)
            assert ws.receive_json() == {"type": "ready", "window": STREAM_WINDOW}
            ws.send_bytes(encode_data(1, b"synthetic"))
            frames = [ws.receive(), ws.receive()]
            assert any(decode_data(frame.get("bytes", b"")) == (1, b"synthetic") for frame in frames)
            redis_client.delete(f"access_token:{user}:{token}")
            assert ws.receive_json() == {"type": "error", "code": "revoked"}
        assert disconnected.wait(2)
        redis_client.setex(f"access_token:{user}:{token}", 60, "fixture")

        monkeypatch.setattr(bridge_module, "_TIMEOUT", .25)
        for failure, extra in (("refusal", {}), ("stall", {"attempt_id": "invalid\nforged"})):
            with client.websocket_connect(f"wss://testserver{PATH}") as ws:
                send(ws, token, **extra)
                assert ws.receive_json() == {"type": "error", "code": "upstream_unavailable"}
        assert dialed[0] == requested
        assert len(set(dialed)) == 3
        assert all(len(attempt) == 32 for attempt in dialed)
        logs = capsys.readouterr().out
        for attempt in dialed:
            assert f"attempt={attempt} stage=connect " in logs
            assert f"attempt={attempt} stage=egress " in logs or f"attempt={attempt} stage=reauthorization " in logs
        assert token not in logs and user not in logs and "93.184.216.34" not in logs
        assert f"attempt={dialed[-1]} stage=connect outcome=deadline" in logs
        assert "forged" not in logs
    finally:
        portal.call(bridge.close)
        portal.call(bridge.wait_closed)
        portal.call(echo_server.close)
        portal.call(echo_server.wait_closed)
        from pathlib import Path
        Path(path).unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize(("answers", "expected"), [
    (["93.184.216.34", "93.184.216.35"], "93.184.216.34"),
    (["93.184.216.34", "127.0.0.1"], "target_denied"),
    (["93.184.216.34", "invalid-literal"], "upstream_unavailable"),
])
async def test_authenticated_codex_dns_uses_strict_tls_over_numeric_unix_bridge(
    monkeypatch, tmp_path, answers, expected,
):
    import ssl
    from member_proxy_wss_lab import certificates
    from agent.member_proxy_system import egress as module

    certificates(tmp_path)
    host = "api.openai.com"
    monkeypatch.setattr(module, "_DNS_HOST", "localhost")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf.key")
    requests = []
    body = json.dumps({
        "Status": 0, "TC": False, "Question": [{"name": host + ".", "type": 1}],
        "Answer": [{"name": host + ".", "type": 1, "data": item} for item in answers],
    }).encode()

    class DnsHandler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(3)
            requests.append(tuple(self.rfile.readline() for _ in range(3)))
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            with context.wrap_socket(self.connection, server_side=True) as tls:
                with tls.makefile("rb") as stream:
                    line = stream.readline()
                    assert line.startswith(b"GET /resolve?") and b"type=A" in line
                    while stream.readline() not in (b"\r\n", b""):
                        pass
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/dns-json\r\nContent-Length: "
                            + str(len(body)).encode() + b"\r\n\r\n" + body)

    unix_path = str(tmp_path / "dns.sock")
    with socketserver.UnixStreamServer(unix_path, DnsHandler) as server:
        worker = threading.Thread(target=server.handle_request)
        worker.start()
        try:
            egress = Egress("", 0, (), unix_path, authenticated_codex_dns=True)
            if expected == "93.184.216.34":
                assert await egress.resolve(host) == expected
            else:
                with pytest.raises(ProxyError, match=expected):
                    await egress.resolve(host)
        finally:
            worker.join(5)
    assert not worker.is_alive()
    assert len(requests) == 1
    assert requests[0][0] == f"CONNECT {module._DNS_ADDRESS}:443 HTTP/1.1\r\n".encode()


@pytest.mark.asyncio
async def test_authenticated_codex_dns_flag_scope_and_resolver_policy(monkeypatch):
    from agent.member_proxy_system import egress as module

    monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", "unix:///run/fixture.sock")
    assert not Egress.from_environment().authenticated_codex_dns
    monkeypatch.setenv("FLOPS_MEMBER_PROXY_AUTHENTICATED_CODEX_DNS", "1")
    assert Egress.from_environment().authenticated_codex_dns
    monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", "http://127.0.0.1:12345")
    assert not Egress.from_environment().authenticated_codex_dns
    monkeypatch.setattr(module, "_authenticated_addresses", pytest.fail)
    egress = Egress("", 0, (module.ipaddress.IPv4Network(f"{module._DNS_ADDRESS}/32"),),
                    "/run/fixture.sock", authenticated_codex_dns=True)
    with pytest.raises(ProxyError, match="service_unavailable"):
        await egress.resolve("api.openai.com")
    assert await egress.resolve("93.184.216.34") == "93.184.216.34"


def test_authenticated_dns_response_reader_enforces_absolute_deadline():
    from agent.member_proxy_system import egress as module

    conn = Mock()
    reader = module._DeadlineReader(conn, 0)
    with pytest.raises(TimeoutError):
        reader.readinto(bytearray(3))
    conn.recv_into.assert_not_called()
