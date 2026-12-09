"""Exercise membership and numeric CONNECT without reaching real destinations."""
import asyncio
import ipaddress
import secrets
from unittest.mock import AsyncMock, Mock

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent.llm_system.official_subscription import set_subscription_tier
from agent.llm_system.user_entitlements import MAPPING_KEY, MEMBER_PROXY, set_subscription_entitlements
from agent.member_proxy_system import api, egress as egress_module
from agent.member_proxy_system.data import ProxyError
from agent.member_proxy_system.egress import Egress
from infra import redis_clients


@pytest.mark.parametrize("revocation", ["entitlement", "token", "policy_unavailable"])
def test_membership_checked_before_and_during_tunnel(monkeypatch, pytestconfig, revocation):
    backing = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=13)
    user = f"fixture-member-{secrets.token_hex(12)}"
    token = secrets.token_hex(32)
    lookup = f"access_token_lookup:{token}"
    token_key = f"access_token:{user}:{token}"
    backing.setex(lookup, 120, user)
    backing.setex(token_key, 120, "synthetic")
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    backing.set(MAPPING_KEY, '{"shareholder":[],"founder":[]}')
    set_subscription_tier(user, "shareholder")
    monkeypatch.setattr(api, "audit_event", Mock())
    monkeypatch.setattr(api, "REVALIDATE_INTERVAL_S", 0.01)
    writer = Mock()

    async def connect(*args, **kwargs):
        return asyncio.StreamReader(), writer

    dial = AsyncMock(side_effect=connect)
    monkeypatch.setattr(Egress, "connect", dial)
    monkeypatch.setenv("FLOPS_MEMBER_PROXY_UPSTREAM_URL", "unix:///synthetic-member.sock")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    monkeypatch.setenv("UVICORN_WORKERS", "1")
    app = FastAPI()
    app.state.redis_user = backing
    app.include_router(api.router)
    hello = {"type": "hello", "version": 1, "access_token": token, "host": "test.invalid", "port": 443}
    path = "wss://testserver/api/ws/member-proxy/v1"

    with TestClient(app) as client:
        with client.websocket_connect(path) as ws:
            ws.send_json(dict(hello, access_token=secrets.token_hex(32)))
            assert ws.receive_json() == {"type": "error", "code": "invalid_token"}
        with client.websocket_connect(path) as ws:
            ws.send_json(hello)
            assert ws.receive_json() == {"type": "error", "code": "membership_required"}
        dial.assert_not_awaited()

        set_subscription_entitlements("shareholder", [MEMBER_PROXY])
        with client.websocket_connect(path) as ws:
            ws.send_json(hello)
            assert ws.receive_json()["type"] == "ready"
            if revocation == "entitlement":
                set_subscription_entitlements("shareholder", [])
            elif revocation == "token":
                backing.delete(token_key)
            else:
                backing.delete(MAPPING_KEY)
            assert ws.receive_json() == {"type": "error", "code": "revoked"}
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == 1008
        writer.close.assert_called_once()
        dial.assert_awaited_once()


@pytest.mark.parametrize("authenticated_dns", [False, True])
@pytest.mark.parametrize("response", [b"HTTP/1.1 200 OK\r\n\r\n", b"HTTP/1.1 502 Failed\r\n\r\n", b""])
def test_dns_result_pinned_to_one_unix_connect_and_no_fallback(monkeypatch, tmp_path, response, authenticated_dns):
    async def check():
        path = str(tmp_path / "bridge.sock")
        requests = []

        async def handle(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        addresses = {ipaddress.IPv4Address("93.184.216.34")}
        system_resolver = AsyncMock(return_value=addresses)
        authenticated_resolver = Mock(return_value=addresses)
        monkeypatch.setattr(Egress, "_system_addresses", system_resolver)
        monkeypatch.setattr(egress_module, "_authenticated_addresses", authenticated_resolver)
        direct = AsyncMock(side_effect=AssertionError("unexpected TCP dial"))
        monkeypatch.setattr(asyncio, "open_connection", direct)
        egress = Egress("", 0, (), path, authenticated_codex_dns=authenticated_dns)

        async with await asyncio.start_unix_server(handle, path):
            if b"200" in response:
                _, writer = await egress.connect("chatgpt.com")
                writer.close()
                await writer.wait_closed()
            else:
                with pytest.raises((ProxyError, asyncio.IncompleteReadError)):
                    await egress.connect("chatgpt.com")
        direct.assert_not_awaited()
        if authenticated_dns:
            authenticated_resolver.assert_called_once_with(path, "chatgpt.com")
            system_resolver.assert_not_awaited()
        else:
            system_resolver.assert_awaited_once_with("chatgpt.com")
            authenticated_resolver.assert_not_called()
        assert requests == [b"CONNECT 93.184.216.34:443 HTTP/1.1\r\nHost: 93.184.216.34:443\r\n\r\n"]

    asyncio.run(check())


def test_authenticated_dns_failure_never_falls_back(monkeypatch):
    lookup = Mock(side_effect=TimeoutError)
    system_resolver = AsyncMock()
    upstream = AsyncMock()
    monkeypatch.setattr(egress_module, "_authenticated_addresses", lookup)
    monkeypatch.setattr(Egress, "_system_addresses", system_resolver)
    monkeypatch.setattr(asyncio, "open_unix_connection", upstream)
    egress = Egress("", 0, (), "/synthetic-member.sock", authenticated_codex_dns=True)

    with pytest.raises(ProxyError, match="^upstream_unavailable$"):
        asyncio.run(egress.connect("chatgpt.com"))
    lookup.assert_called_once_with("/synthetic-member.sock", "chatgpt.com")
    system_resolver.assert_not_awaited()
    upstream.assert_not_awaited()


@pytest.mark.parametrize("host", [
    "localhost", "127.0.0.1", "10.0.0.1", "100.64.0.1", "169.254.169.254", "168.63.129.16",
    "224.0.0.1", "::1", "::ffff:127.0.0.1", "2001:4860::1", "bad..invalid", "bad name.invalid",
    "93.184.216.34", "mixed.invalid",
])
def test_denied_addresses_never_open_upstream(monkeypatch, host):
    async def getaddrinfo(name, *args, **kwargs):
        assert name == "mixed.invalid."
        return [(None, None, None, "", ("93.184.216.35", 443)),
                (None, None, None, "", ("192.168.0.1", 443))]

    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
        upstream = AsyncMock(side_effect=AssertionError("unexpected upstream dial"))
        monkeypatch.setattr(asyncio, "open_unix_connection", upstream)
        egress = Egress("", 0, (ipaddress.IPv4Network("93.184.216.34/32"),), "/synthetic-member.sock")
        with pytest.raises(ProxyError, match="^target_denied$"):
            await egress.connect(host)
        upstream.assert_not_awaited()

    asyncio.run(check())
