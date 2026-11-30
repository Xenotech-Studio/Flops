"""Isolated tests for the loopback Clash adapter's fail-closed preflight."""

import ipaddress
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import AsyncMock, Mock

import pytest

from agent.member_proxy_system import clash_bridge


@pytest.fixture
def controls(monkeypatch):
    replies = {
        "/configs": {"mode": "rule"},
        "/rules": {"rules": [
            {"type": "DomainSuffix"},
            {"type": "Match", "proxy": "synthetic-route"},
        ]},
        "/proxies": {"proxies": {
            "synthetic-route": {"type": "Relay", "all": ["synthetic-first", "synthetic-last"]},
            "synthetic-first": {"type": "Trojan"},
            "synthetic-last": {"type": "Socks5"},
        }},
    }
    calls = []

    def inspect(path):
        calls.append(path)
        reply = replies[path]
        if isinstance(reply, OSError):
            raise reply
        return reply

    monkeypatch.setattr(clash_bridge, "inspect", inspect)
    return replies, calls


def test_approved_preflight(controls):
    assert clash_bridge.expected_relay() == "synthetic-route"
    assert controls[1] == ["/configs", "/rules", "/proxies"]


@pytest.mark.parametrize(("path", "reply", "code"), [
    ("/configs", OSError("private"), "configs_read_failed"),
    ("/rules", OSError("private"), "rules_read_failed"),
    ("/proxies", OSError("private"), "proxies_read_failed"),
    ("/configs", {}, "configs_invalid_response"),
    ("/configs", {"mode": "global"}, "mode_not_rule"),
    ("/rules", {"rules": [None]}, "rules_invalid_response"),
    ("/rules", {"rules": [{"type": "IPCIDR"}]}, "non_domain_rule_before_match"),
    ("/rules", {"rules": [{"type": "Domain"}]}, "match_missing"),
    ("/rules", {"rules": [{"type": "Match"}]}, "match_route_invalid"),
    ("/proxies", {"proxies": {}}, "match_route_missing"),
    ("/proxies", {"proxies": {"synthetic-route": {"type": "Selector"}}}, "match_not_relay"),
    ("/proxies", {"proxies": {"synthetic-route": {"type": "Relay", "all": None}}},
     "proxies_invalid_response"),
    ("/proxies", {"proxies": {"synthetic-route": {"type": "Relay", "all": ["absent"]}}},
     "relay_hop_missing"),
    ("/proxies", {"proxies": {
        "synthetic-route": {"type": "Relay", "all": ["first", "last"]},
        "first": {"type": "Socks5"}, "last": {"type": "Trojan"},
    }}, "relay_hop_types_mismatch"),
])
def test_preflight_failure_code(controls, path, reply, code):
    controls[0][path] = reply
    with pytest.raises(clash_bridge.PreflightError, match=f"^{code}$") as caught:
        clash_bridge.expected_relay()
    assert 0 <= caught.value.check_ms <= caught.value.elapsed_ms
    assert controls[1][-1] == path


@pytest.mark.asyncio
async def test_mixed_control_plane_reads_fail_closed_then_recover(monkeypatch, capsys):
    # Model a reload between GET /rules and GET /proxies. Each generation is
    # valid by itself, but the first scan sees the old MATCH and the new proxies.
    generation = "synthetic-old"
    switch_after_rules = False

    class Control(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            nonlocal generation, switch_after_rules
            if self.path == "/configs":
                document = {"mode": "rule"}
            elif self.path == "/rules":
                document = {"rules": [{"type": "Match", "proxy": generation}]}
                if switch_after_rules:
                    generation = "synthetic-new"
                    switch_after_rules = False
            else:
                document = {"proxies": {
                    generation: {"type": "Relay", "all": ["a", "b"]},
                    "a": {"type": "Trojan"},
                    "b": {"type": "Socks5"},
                }}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(document).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Control) as control:
        thread = Thread(target=control.serve_forever)
        thread.start()
        try:
            monkeypatch.setattr(clash_bridge, "CONTROL", f"http://127.0.0.1:{control.server_port}")
            assert clash_bridge.expected_relay() == "synthetic-old"
            switch_after_rules = True
            bridge = clash_bridge.ExistingClashBridge(())
            upstream = AsyncMock()
            monkeypatch.setattr(bridge, "_open", upstream)
            with pytest.raises(clash_bridge.PreflightError, match="^match_route_missing$"):
                await bridge._dial(ipaddress.IPv4Address("192.0.2.1"))
            upstream.assert_not_awaited()
            assert clash_bridge.expected_relay() == "synthetic-new"
        finally:
            control.shutdown()
            thread.join()

    log = capsys.readouterr().out
    assert "code=match_route_missing check_ms=" in log
    assert " elapsed_ms=" in log
    assert "synthetic-" not in log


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
