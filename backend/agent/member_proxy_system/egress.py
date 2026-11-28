"""Resolve a target once and pass only a validated IPv4 address to the private egress."""
from __future__ import annotations

import asyncio
import ipaddress
import os
from pathlib import Path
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


def allowed_ipv4(ip: ipaddress.IPv4Address, deny: tuple[ipaddress.IPv4Network, ...]) -> bool:
    return ip.is_global and not ip.is_multicast and all(ip not in net for net in _DENIED + deny)


def denied_networks() -> tuple[ipaddress.IPv4Network, ...]:
    return tuple(ipaddress.IPv4Network(raw.strip()) for raw in
                 os.getenv("FLOPS_MEMBER_PROXY_DENY_CIDRS", "").split(",") if raw.strip())


@dataclass(frozen=True)
class Egress:
    host: str
    port: int
    deny: tuple[ipaddress.IPv4Network, ...]
    unix_path: str | None = None

    @classmethod
    def from_environment(cls) -> Egress:
        try:
            url = urlsplit(os.environ["FLOPS_MEMBER_PROXY_UPSTREAM_URL"])
            deny = denied_networks()
            if url.scheme == "unix":
                path = Path(url.path)
                if (url.netloc or not path.is_absolute() or ".." in path.parts or path == Path("/")
                        or url.query or url.fragment or "\x00" in url.path):
                    raise ValueError
                return cls("", 0, deny, str(path))
            host, port = url.hostname, url.port
            if (url.scheme != "http" or not host or not port or port == 7890
                    or host != str(ipaddress.IPv4Address(host))
                    or not ipaddress.IPv4Address(host).is_loopback
                    or url.netloc != f"{host}:{port}" or url.path not in ("", "/")
                    or url.query or url.fragment):
                raise ValueError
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
        if not addresses or any(not allowed_ipv4(ip, self.deny) for ip in addresses):
            raise ProxyError("target_denied")
        return str(min(addresses))

    async def connect(self, host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        target = await self.resolve(host)
        if self.unix_path is not None:
            reader, writer = await asyncio.open_unix_connection(self.unix_path, limit=8192)
        else:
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
