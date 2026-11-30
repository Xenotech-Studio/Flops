"""Socket-activated HTTP CONNECT egress with direct, numeric IPv4 dialing."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import time

from .egress import allowed_ipv4, attempt_id, denied_networks, log_attempt

_HEADER = re.compile(
    rb"CONNECT (?P<ip>[0-9.]{7,15}):443 HTTP/1\.1\r\n"
    rb"Host: (?P=ip):443\r\n"
    rb"(?:X-Flops-Attempt-ID: (?P<attempt>[0-9a-f]{32})\r\n)?\r\n"
)
_TIMEOUT = 10
_LIFETIME = 3600
_OK = b"HTTP/1.1 200 Connection Established\r\n\r\n"


class Bridge:
    def __init__(self, deny: tuple[ipaddress.IPv4Network, ...]) -> None:
        self.deny = deny

    async def handle(self, client: asyncio.StreamReader, reply: asyncio.StreamWriter) -> None:
        outbound: asyncio.StreamWriter | None = None
        started = time.monotonic()
        attempt = attempt_id()
        try:
            try:
                header = await asyncio.wait_for(client.readuntil(b"\r\n\r\n"), _TIMEOUT)
                match = _HEADER.fullmatch(header)
                if match is None:
                    raise ValueError
                if supplied := match["attempt"]:
                    attempt = supplied.decode("ascii")
                target = ipaddress.IPv4Address(match["ip"].decode("ascii"))
                if not allowed_ipv4(target, self.deny):
                    raise ValueError
            except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                log_attempt("unix bridge", attempt, "connect", "target_denied", started)
                await self._reply(reply, b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return

            try:
                destination, outbound = await asyncio.wait_for(self._dial(target, attempt=attempt), _TIMEOUT)
            except (OSError, asyncio.TimeoutError) as exc:
                outcome = "deadline" if isinstance(exc, asyncio.TimeoutError) else "upstream_unavailable"
                log_attempt("unix bridge", attempt, "connect", outcome, started)
                await self._reply(reply, b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                return

            log_attempt("unix bridge", attempt, "connect", "ready", started)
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

    async def _dial(
        self, target: ipaddress.IPv4Address, *, attempt: str | None = None,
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
