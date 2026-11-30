"""Synthetic tests for Global member bridge operational checks."""

import asyncio
import ipaddress
import re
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
@pytest.mark.parametrize("case", [
    "ok", "unrelated_ipv4", "unrelated_ipv6", "unrelated_mapped_ipv6",
    "only_unrelated_ipv6", "destination", "ipv6_destination", "wrong_port", "host", "chain", "refusal", "timeout",
])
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
            current = {
                "chains": ["DIRECT", "GLOBAL"] if case == "chain" else ["relay", "GLOBAL"],
                "metadata": {
                    "sourceIP": "127.0.0.1", "sourcePort": source,
                    "destinationPort": "80" if case == "wrong_port" else "443",
                    "destinationIP": {
                        "destination": "93.184.216.35",
                        "ipv6_destination": "::ffff:93.184.216.34",
                    }.get(case, str(target)),
                    "host": "replaced.example" if case == "host" else "",
                },
            }
            other_sources = {
                "unrelated_ipv4": "127.0.0.2",
                "unrelated_ipv6": "::1",
                "unrelated_mapped_ipv6": "::ffff:127.0.0.1",
                "only_unrelated_ipv6": "::1",
            }
            if case in other_sources:
                unrelated = {
                    "chains": ["DIRECT"],
                    "metadata": {**current["metadata"], "sourceIP": other_sources[case]},
                }
                matches = [unrelated] if case == "only_unrelated_ipv6" else [unrelated, current]
                return {"connections": matches}
            return {"connections": [current]}
        return inspect(path)

    assert clash_bridge.UPSTREAM == ("127.0.0.1", 7890)
    monkeypatch.setattr(clash_bridge, "inspect", inspect_flow)
    if case == "only_unrelated_ipv6":
        monkeypatch.setattr(clash_bridge, "_FLOW_CHECKS", 2)
    async with await asyncio.start_server(upstream, "127.0.0.1", 0) as server:
        monkeypatch.setattr(clash_bridge, "UPSTREAM", server.sockets[0].getsockname())
        bridge = clash_bridge.ExistingClashBridge(())
        if case == "ok" or case.startswith("unrelated_"):
            _, writer = await bridge._dial(target)
            writer.close()
            await writer.wait_closed()
        elif case == "only_unrelated_ipv6":
            with pytest.raises(OSError, match="did not report"):
                await bridge._dial(target)
        elif case == "timeout":
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(bridge._dial(target), .25)
        else:
            with pytest.raises(OSError):
                await bridge._dial(target)
        await asyncio.wait_for(done.wait(), 2)
    assert received == [f"CONNECT {target}:443 HTTP/1.1\r\nHost: {target}:443\r\n\r\n".encode()]


@pytest.mark.asyncio
async def test_shared_unix_bridge_admits_and_releases_more_than_128(tmp_path, monkeypatch):
    upstreams = []

    async def dial(target, *, attempt):
        assert len(attempt) == 32
        assert str(target) == "93.184.216.34"
        writer = Mock()
        upstreams.append(writer)
        return asyncio.StreamReader(), writer

    bridge = clash_bridge.ExistingClashBridge(())
    monkeypatch.setattr(bridge, "_dial", dial)
    path = tmp_path / "bridge.sock"
    clients = []
    try:
        async with await asyncio.start_unix_server(bridge.handle, path=path):
            for _ in range(140):
                reader, writer = await asyncio.open_unix_connection(path)
                clients.append(writer)
                writer.write(b"CONNECT 93.184.216.34:443 HTTP/1.1\r\nHost: 93.184.216.34:443\r\n\r\n")
                await writer.drain()
                assert (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)).startswith(b"HTTP/1.1 200 ")
            assert len(upstreams) == 140 and not any(w.close.called for w in upstreams)
    finally:
        for writer in clients:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in clients))
    for _ in range(100):
        if all(w.close.called for w in upstreams):
            break
        await asyncio.sleep(.01)
    for upstream in upstreams:
        upstream.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["late_tracker", "late_dial", "closed_before_tracking", "tracked_in_time"])
async def test_flow_visibility_budget(controls, monkeypatch, capsys, case):
    target = ipaddress.IPv4Address("93.184.216.34")
    dial_complete = tracker_visible = False
    source_port = checks = 0
    finished = asyncio.Event()

    async def upstream(reader, writer):
        nonlocal dial_complete, tracker_visible, source_port
        source_port = writer.get_extra_info("peername")[1]
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            if case == "closed_before_tracking":
                return
            if case == "late_tracker":
                dial_complete = True
            await reader.read()
            dial_complete = tracker_visible = True
        finally:
            writer.close()
            finished.set()

    original = clash_bridge.inspect

    def inspect(path):
        nonlocal checks
        if path != "/connections":
            return original(path)
        checks += 1
        if tracker_visible or (case == "tracked_in_time" and checks == 2):
            return {"connections": [{"metadata": {
                "sourceIP": "127.0.0.1", "sourcePort": source_port,
                "destinationIP": str(target), "destinationPort": "443", "host": "",
            }, "chains": ["relay", "GLOBAL"]}]}
        return {"connections": []}

    monkeypatch.setattr(clash_bridge, "inspect", inspect)
    monkeypatch.setattr(clash_bridge, "_FLOW_CHECKS", 3)
    monkeypatch.setattr(clash_bridge, "_FLOW_POLL_S", .01)
    async with await asyncio.start_server(upstream, "127.0.0.1", 0) as server:
        monkeypatch.setattr(clash_bridge, "UPSTREAM", server.sockets[0].getsockname())
        bridge = clash_bridge.ExistingClashBridge(())
        if case == "tracked_in_time":
            _, writer = await bridge._dial(target)
            writer.close()
            await writer.wait_closed()
        else:
            with pytest.raises(OSError, match="did not report"):
                await bridge._dial(target)
            assert dial_complete == (case == "late_tracker")
        await asyncio.wait_for(finished.wait(), 2)
    output = capsys.readouterr().out
    expected = "flow_missing_peer_eof" if case == "closed_before_tracking" else "flow_missing"
    if case == "tracked_in_time":
        expected = "verified"
    assert re.search(r"attempt=[0-9a-f]{32} stage=flow_tracking", output)
    assert f"stage=flow_tracking outcome={expected} " in output
    assert f"checks={2 if case == 'tracked_in_time' else 3}" in output
    assert str(target) not in output and "relay" not in output
