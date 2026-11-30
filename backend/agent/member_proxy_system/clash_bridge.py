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


def expected_global_chain() -> list[str]:
    """Read a fail-closed routing hint. Clash may change it before dialing."""
    started = time.monotonic()

    def read(path: str, field: str, expected_type: type, stage: str) -> tuple[Any, float]:
        check_started = time.monotonic()
        try:
            document = inspect(path)
        except OSError:
            raise PreflightError(f'{stage}_read_failed', check_started, started) from None
        value = _record(document).get(field)
        if not isinstance(value, expected_type):
            raise PreflightError(f'{stage}_invalid_response', check_started, started)
        return value, check_started

    mode, check_started = read('/configs', 'mode', str, 'configs')
    if mode != 'global':
        raise PreflightError('mode_not_global', check_started, started)

    proxies, check_started = read('/proxies', 'proxies', dict, 'proxies')
    leaf_types = {'Trojan', 'Socks5', 'Shadowsocks', 'ShadowsocksR', 'Vmess', 'Http', 'Snell'}

    def chain(name: str, seen: frozenset[str], within_relay: bool = False) -> list[str]:
        if name in seen or len(seen) >= 16:
            raise PreflightError('global_route_cycle_or_depth', check_started, started)
        route = _record(proxies.get(name))
        kind = route.get('type')
        if isinstance(kind, str) and kind in leaf_types:
            return [name]
        if kind == 'Selector':
            choice = route.get('now')
            members = route.get('all')
            if not isinstance(choice, str) or not isinstance(members, list) or choice not in members:
                raise PreflightError('global_selection_unverified', check_started, started)
            selected = chain(choice, seen | {name}, within_relay)
            # Relay unwraps the Selector before dialing the hop.
            return selected if within_relay else [*selected, name]
        if kind == 'Relay' and not within_relay:
            members = route.get('all')
            if not isinstance(members, list):
                raise PreflightError('global_relay_unverified', check_started, started)
            relay_members = cast(list[Any], members)
            if not relay_members or len(relay_members) > 16:
                raise PreflightError('global_relay_unverified', check_started, started)
            hops: list[list[str]] = []
            for hop in relay_members:
                if not isinstance(hop, str):
                    raise PreflightError('global_relay_unverified', check_started, started)
                hops.append(chain(hop, seen | {name}, True))
            return hops[0] if len(hops) == 1 else [name]
        raise PreflightError('global_route_not_verified_proxy', check_started, started)

    if _record(proxies.get('GLOBAL')).get('type') != 'Selector':
        raise PreflightError('global_selection_unverified', check_started, started)
    return chain('GLOBAL', frozenset())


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
            expected_chain = await asyncio.to_thread(expected_global_chain)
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
                                and (connection.get('chains') or []) == expected_chain
                                and str(metadata.get('destinationIP')) == str(target)
                                and str(metadata.get('destinationPort')) == '443'
                                and not metadata.get('host')):
                            connected = True
                            return reader, writer
                        raise OSError('Clash observed a different destination or route')
                await asyncio.sleep(.1)
            raise OSError('Clash did not report the expected Global flow')
        except (ValueError, KeyError, TypeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise OSError('Clash upstream unavailable') from exc
        except OSError as exc:
            label = str(exc) if str(exc) in (
                'Clash observed a different destination or route',
                'Clash did not report the expected Global flow',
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
