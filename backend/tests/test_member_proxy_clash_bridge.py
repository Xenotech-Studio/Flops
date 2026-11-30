"""Synthetic tests for Global member bridge operational checks."""

import asyncio
import ipaddress
from unittest.mock import AsyncMock, Mock

import pytest

from agent.member_proxy_system import clash_bridge


@pytest.fixture
def controls(monkeypatch):
    replies = {
        "/configs": {"mode": "global"},
        "/proxies": {"proxies": {
            "GLOBAL": {"type": "Selector", "now": "relay", "all": ["relay", "left", "DIRECT"]},
            "relay": {"type": "Relay", "all": ["choice", "right"]},
            "choice": {"type": "Selector", "now": "left", "all": ["left", "DIRECT"]},
            "left": {"type": "Trojan"},
            "right": {"type": "Socks5"},
            "DIRECT": {"type": "Direct"},
        }},
    }

    def inspect(path):
        reply = replies[path]
        if isinstance(reply, OSError):
            raise reply
        return reply

    monkeypatch.setattr(clash_bridge, "inspect", inspect)
    return replies


def test_global_relay_expanded_and_selector_views(controls):
    assert clash_bridge.expected_global_chain() == ["relay", "GLOBAL"]
    proxies = controls["/proxies"]["proxies"]
    proxies["relay"]["all"] = ["left", "right"]
    assert clash_bridge.expected_global_chain() == ["relay", "GLOBAL"]
    proxies["relay"]["all"] = ["right"]
    assert clash_bridge.expected_global_chain() == ["right", "GLOBAL"]


def test_global_single_proxy(controls):
    controls["/proxies"]["proxies"]["GLOBAL"]["now"] = "left"
    assert clash_bridge.expected_global_chain() == ["left", "GLOBAL"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "code"), [
    ("direct", "global_route_not_verified_proxy"),
    ("relay-direct", "global_route_not_verified_proxy"),
    ("not-global", "mode_not_global"),
    ("cycle", "global_route_cycle_or_depth"),
    ("missing", "global_selection_unverified"),
    ("empty-relay", "global_relay_unverified"),
    ("controller", "proxies_read_failed"),
])
async def test_invalid_preflight_does_not_dial(controls, monkeypatch, capsys, case, code):
    proxies = controls["/proxies"]["proxies"]
    if case == "direct":
        proxies["GLOBAL"]["now"] = "DIRECT"
    elif case == "relay-direct":
        proxies["choice"]["now"] = "DIRECT"
    elif case == "not-global":
        controls["/configs"]["mode"] = "rule"
    elif case == "cycle":
        proxies["choice"].update(now="GLOBAL", all=["GLOBAL"])
    elif case == "missing":
        proxies["GLOBAL"]["now"] = "missing"
    elif case == "empty-relay":
        proxies["relay"]["all"] = []
    else:
        controls["/proxies"] = OSError("private")

    bridge = clash_bridge.ExistingClashBridge(())
    dial = AsyncMock()
    monkeypatch.setattr(bridge, "_open", dial)
    with pytest.raises(clash_bridge.PreflightError, match=f"^{code}$") as caught:
        await bridge._dial(ipaddress.IPv4Address("93.184.216.34"))
    assert 0 <= caught.value.check_ms <= caught.value.elapsed_ms
    dial.assert_not_awaited()
    assert "private" not in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "destination", "host", "chain", "refusal", "timeout"])
async def test_only_fixed_numeric_connect_and_fail_closed(controls, monkeypatch, case):
    target = ipaddress.IPv4Address("93.184.216.34")
    received = []
    done = asyncio.Event()
    source = 0

    async def upstream(reader, writer):
        nonlocal source
        try:
            source = writer.get_extra_info("peername")[1]
            received.append(await reader.readuntil(b"\r\n\r\n"))
            if case != "timeout":
                status = b"502 Bad Gateway" if case == "refusal" else b"200 Connection Established"
                writer.write(b"HTTP/1.1 " + status + b"\r\n\r\n")
                await writer.drain()
            assert await asyncio.wait_for(reader.read(), 2) == b""
        finally:
            writer.close()
            done.set()

    inspect = clash_bridge.inspect

    def inspect_flow(path):
        if path == "/connections":
            return {"connections": [{
                "chains": ["DIRECT", "GLOBAL"] if case == "chain" else ["relay", "GLOBAL"],
                "metadata": {
                    "sourceIP": "127.0.0.1", "sourcePort": source, "destinationPort": "443",
                    "destinationIP": "93.184.216.35" if case == "destination" else str(target),
                    "host": "replaced.example" if case == "host" else "",
                },
            }]}
        return inspect(path)

    assert clash_bridge.UPSTREAM == ("127.0.0.1", 7890)
    monkeypatch.setattr(clash_bridge, "inspect", inspect_flow)
    async with await asyncio.start_server(upstream, "127.0.0.1", 0) as server:
        monkeypatch.setattr(clash_bridge, "UPSTREAM", server.sockets[0].getsockname())
        bridge = clash_bridge.ExistingClashBridge(())
        if case == "ok":
            _, writer = await bridge._dial(target)
            writer.close()
            await writer.wait_closed()
        elif case == "timeout":
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(bridge._dial(target), .25)
        else:
            with pytest.raises(OSError):
                await bridge._dial(target)
        await asyncio.wait_for(done.wait(), 2)
    assert received == [f"CONNECT {target}:443 HTTP/1.1\r\nHost: {target}:443\r\n\r\n".encode()]


@pytest.mark.asyncio
async def test_pilot_keeps_eight_tunnel_limit(monkeypatch):
    bridge = clash_bridge.ExistingClashBridge(())
    base_handler = AsyncMock()
    monkeypatch.setattr(clash_bridge.bridge_module.Bridge, "handle", base_handler)
    reader = Mock()
    writer = Mock()

    bridge.active = 7
    await bridge.handle(reader, writer)
    base_handler.assert_awaited_once_with(reader, writer)
    writer.close.assert_not_called()

    bridge.active = 8
    await bridge.handle(reader, writer)
    assert base_handler.await_count == 1
    writer.close.assert_called_once_with()
