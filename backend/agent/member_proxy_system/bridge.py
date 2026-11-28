"""Socket-activated HTTP CONNECT egress with direct, numeric IPv4 dialing."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket

from .egress import allowed_ipv4, denied_networks

_HEADER = re.compile(
    rb"CONNECT (?P<ip>[0-9.]{7,15}):443 HTTP/1\.1\r\n"
    rb"Host: (?P=ip):443\r\n\r\n"
)
_TIMEOUT = 10
_LIFETIME = 3600
_MAX_TUNNELS = 128
_OK = b"HTTP/1.1 200 Connection Established\r\n\r\n"


class Bridge:
    def __init__(self, deny: tuple[ipaddress.IPv4Network, ...]) -> None:
        self.deny = deny
        self.active = 0

    async def handle(self, client: asyncio.StreamReader, reply: asyncio.StreamWriter) -> None:
        if self.active >= _MAX_TUNNELS:
            reply.close()
            return
        self.active += 1
        outbound: asyncio.StreamWriter | None = None
        try:
            try:
                header = await asyncio.wait_for(client.readuntil(b"\r\n\r\n"), _TIMEOUT)
                match = _HEADER.fullmatch(header)
                if match is None:
                    raise ValueError
                target = ipaddress.IPv4Address(match["ip"].decode("ascii"))
                if not allowed_ipv4(target, self.deny):
                    raise ValueError
            except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                await self._reply(reply, b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return

            try:
                destination, outbound = await asyncio.wait_for(self._dial(target), _TIMEOUT)
            except (OSError, asyncio.TimeoutError):
                await self._reply(reply, b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                return

            await self._reply(reply, _OK)
            tasks = (
                asyncio.create_task(self._copy(client, outbound)),
                asyncio.create_task(self._copy(destination, reply)),
            )
            try:
                await asyncio.wait(tasks, timeout=_LIFETIME, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            if outbound is not None:
                outbound.close()
            reply.close()
            self.active -= 1

    async def _dial(
        self, target: ipaddress.IPv4Address,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection(
            str(target), 443, family=socket.AF_INET, flags=socket.AI_NUMERICHOST,
        )
        if writer.get_extra_info("peername") != (str(target), 443):
            writer.close()
            raise OSError("unexpected CONNECT peer")
        return reader, writer

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, data: bytes) -> None:
        writer.write(data)
        await asyncio.wait_for(writer.drain(), _TIMEOUT)

    @staticmethod
    async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(32768):
            writer.write(data)
            await asyncio.wait_for(writer.drain(), _TIMEOUT)


async def serve() -> None:
    if (os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1"):
        raise SystemExit("one socket-activated UNIX listener required")
    with socket.socket(fileno=3) as listener:
        if listener.family != socket.AF_UNIX or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            raise SystemExit("expected a listening UNIX socket")
        bridge = Bridge(denied_networks())
        async with await asyncio.start_unix_server(bridge.handle, sock=listener, limit=1024) as server:
            await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve())
