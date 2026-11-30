"""Bounded loopback Clash adapter for the separately managed member-proxy pilot.

Run as agent.member_proxy_system.clash_bridge in the dedicated bridge process.
The default socket-activated direct bridge is a separate entry point.
"""
import asyncio
import ipaddress
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, cast

from typing_extensions import override

from . import bridge as bridge_module
from .egress import denied_networks

CONTROL = 'http://127.0.0.1:9090'
SOCKET = Path('/run/flops-member-proxy/connect.sock')
UPSTREAM = ('127.0.0.1', 7890)


def inspect(path: str) -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(CONTROL + path, timeout=2) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise OSError('Clash route inspection failed') from exc


class PreflightError(OSError):
    def __init__(self, code: str, check_started: float, started: float) -> None:
        super().__init__(code)
        now = time.monotonic()
        self.check_ms = round((now - check_started) * 1000)
        self.elapsed_ms = round((now - started) * 1000)


def _record(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def expected_relay() -> str:
    started = time.monotonic()

    def read(path: str, field: str, expected_type: type, stage: str) -> tuple[Any, float]:
        check_started = time.monotonic()
        try:
            document = inspect(path)
        except OSError:
            raise PreflightError(f'{stage}_read_failed', check_started, started) from None
        if not isinstance(document, dict):
            raise PreflightError(f'{stage}_invalid_response', check_started, started)
        value = cast(dict[str, Any], document).get(field)
        if not isinstance(value, expected_type):
            raise PreflightError(f'{stage}_invalid_response', check_started, started)
        return value, check_started

    mode, check_started = read('/configs', 'mode', str, 'configs')
    if mode != 'rule':
        raise PreflightError('mode_not_rule', check_started, started)

    rules, check_started = read('/rules', 'rules', list, 'rules')
    for entry in cast(list[Any], rules):
        rule = _record(entry)
        if not isinstance(rule.get('type'), str):
            raise PreflightError('rules_invalid_response', check_started, started)
        if rule['type'] == 'Match':
            chosen = rule.get('proxy')
            if not isinstance(chosen, str) or not chosen:
                raise PreflightError('match_route_invalid', check_started, started)
            break
        if rule['type'] not in ('Domain', 'DomainSuffix', 'DomainKeyword'):
            raise PreflightError('non_domain_rule_before_match', check_started, started)
    else:
        raise PreflightError('match_missing', check_started, started)

    proxies, check_started = read('/proxies', 'proxies', dict, 'proxies')
    # Separate endpoint reads can span a reload. Reject an inconsistent set.
    if chosen not in proxies:
        raise PreflightError('match_route_missing', check_started, started)
    route = _record(proxies[chosen])
    if not isinstance(route.get('type'), str):
        raise PreflightError('proxies_invalid_response', check_started, started)
    if route['type'] != 'Relay':
        raise PreflightError('match_not_relay', check_started, started)
    raw_hops = route.get('all')
    if not isinstance(raw_hops, list):
        raise PreflightError('proxies_invalid_response', check_started, started)
    hops = cast(list[Any], raw_hops)
    if any(not isinstance(hop, str) for hop in hops):
        raise PreflightError('proxies_invalid_response', check_started, started)
    if any(hop not in proxies for hop in hops):
        raise PreflightError('relay_hop_missing', check_started, started)
    hop_types = [_record(proxies[hop]).get('type') for hop in hops]
    if any(not isinstance(kind, str) for kind in hop_types):
        raise PreflightError('proxies_invalid_response', check_started, started)
    if hop_types != ['Trojan', 'Socks5']:
        raise PreflightError('relay_hop_types_mismatch', check_started, started)
    return chosen


class ExistingClashBridge(bridge_module.Bridge):
    permission_pause = False

    @override
    async def handle(self, client: asyncio.StreamReader, reply: asyncio.StreamWriter) -> None:
        # The base handler increments active before its first await.
        if self.active >= 8:
            reply.close()
            return
        await super().handle(client, reply)

    async def _open(
        self, target: ipaddress.IPv4Address,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self.permission_pause:
            raise OSError('upstream explicitly denied access; bridge paused')
        reader, writer = await asyncio.open_connection(*UPSTREAM, limit=8192)
        try:
            authority = f'{target}:443'
            writer.write(f'CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n'.encode('ascii'))
            await writer.drain()
            status = (await reader.readuntil(b'\r\n\r\n')).split(b'\r\n', 1)[0].split(b' ', 2)
            if len(status) < 2 or status[0] not in (b'HTTP/1.0', b'HTTP/1.1'):
                raise OSError('invalid Clash CONNECT response')
            if status[1] in (b'402', b'403', b'407', b'429', b'509'):
                self.permission_pause = True
                print('member bridge paused: explicit upstream refusal HTTP ' + status[1].decode('ascii'), flush=True)
            if status[1] != b'200':
                raise OSError('Clash CONNECT failed')
            return reader, writer
        except BaseException:
            writer.close()
            raise

    @override
    async def _dial(
        self, target: ipaddress.IPv4Address,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            relay = await asyncio.to_thread(expected_relay)
        except PreflightError as exc:
            print(
                f'member bridge policy preflight rejected code={exc} '
                f'check_ms={exc.check_ms} elapsed_ms={exc.elapsed_ms}',
                flush=True,
            )
            raise
        writer = None
        connected = False
        try:
            reader, writer = await self._open(target)
            port = writer.get_extra_info('sockname')[1]
            for _ in range(35):
                active = await asyncio.to_thread(inspect, '/connections')
                for connection in active.get('connections') or ():
                    metadata = cast(dict[str, Any], connection.get('metadata') or {})
                    if str(metadata.get('sourcePort')) == str(port):
                        if (metadata.get('sourceIP') == '127.0.0.1'
                                and connection.get('rule') == 'Match'
                                and (connection.get('chains') or []) == [relay]
                                and str(metadata.get('destinationIP')) == str(target)
                                and str(metadata.get('destinationPort')) == '443'
                                and not metadata.get('host')):
                            connected = True
                            return reader, writer
                        raise OSError('Clash observed a different destination or route')
                await asyncio.sleep(.1)
            raise OSError('Clash did not report the expected relay flow')
        except (ValueError, KeyError, TypeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise OSError('Clash upstream unavailable') from exc
        except OSError as exc:
            label = str(exc) if str(exc) in (
                'Clash observed a different destination or route',
                'Clash did not report the expected relay flow',
                'Clash route inspection failed',
            ) else type(exc).__name__
            print('member bridge upstream rejected ('+label+')', flush=True)
            raise
        finally:
            if writer is not None and not connected:
                writer.close()


async def serve() -> None:
    os.umask(0o077)
    deny = denied_networks()
    server = await asyncio.start_unix_server(ExistingClashBridge(deny).handle, path=SOCKET, limit=1024)
    SOCKET.chmod(0o600)
    print('member proxy bridge ready: Unix socket, existing Clash, eight tunnels', flush=True)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(serve())
