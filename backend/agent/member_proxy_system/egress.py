"""Resolve a target once and pass only a validated IPv4 address to the private egress."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

from .data import ProxyError

_DENIED = tuple(map(ipaddress.IPv4Network, (
    "0.0.0.0/8", "192.0.0.0/24", "192.88.99.0/24", "240.0.0.0/4",
    "168.63.129.16/32",  # Azure platform virtual IP
)))
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_STATUS = re.compile(rb"HTTP/1\.[01] 200(?: [\x20-\x7e]*)?\r\n")


@dataclass(frozen=True)
class Egress:
    host: str
    port: int
    deny: tuple[ipaddress.IPv4Network, ...]

    @classmethod
    def from_environment(cls) -> Egress:
        try:
            url = urlsplit(os.environ["FLOPS_MEMBER_PROXY_UPSTREAM_URL"])
            host, port = url.hostname, url.port
            if (url.scheme != "http" or not host or not port or port == 7890
                    or host != str(ipaddress.IPv4Address(host))
                    or not ipaddress.IPv4Address(host).is_loopback
                    or url.netloc != f"{host}:{port}" or url.path not in ("", "/")
                    or url.query or url.fragment):
                raise ValueError
            deny = tuple(ipaddress.IPv4Network(raw.strip()) for raw in
                         os.getenv("FLOPS_MEMBER_PROXY_DENY_CIDRS", "").split(",") if raw.strip())
        except (KeyError, ValueError):
            raise ProxyError("service_unavailable") from None
        return cls(host, port, deny)

    async def resolve(self, host: str) -> str:
        name = host.removesuffix(".")
        if len(name) > 253 or "." not in name or not all(
            _LABEL.fullmatch(label) for label in name.split(".")
        ):
            raise ProxyError("target_denied")
        try:
            literal = ipaddress.IPv4Address(name)
        except ValueError:
            # Absolute DNS name keeps resolver search domains out of the request.
            records = await asyncio.get_running_loop().getaddrinfo(
                name + ".", 443, family=socket.AF_INET, type=socket.SOCK_STREAM,
            )
            addresses = {ipaddress.IPv4Address(record[4][0]) for record in records}
        else:
            addresses = {literal}
        if not addresses or any(
            not ip.is_global or ip.is_multicast or any(ip in net for net in _DENIED + self.deny)
            for ip in addresses
        ):
            raise ProxyError("target_denied")
        return str(min(addresses))

    async def connect(self, host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        target = await self.resolve(host)
        reader, writer = await asyncio.open_connection(
            self.host, self.port, family=socket.AF_INET, flags=socket.AI_NUMERICHOST, limit=8192,
        )
        try:
            authority = f"{target}:443"
            writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
            await writer.drain()
            response = await reader.readuntil(b"\r\n\r\n")
            if not _STATUS.fullmatch(response.splitlines(keepends=True)[0]):
                raise ProxyError("upstream_unavailable")
            return reader, writer
        except BaseException:
            writer.close()
            raise
