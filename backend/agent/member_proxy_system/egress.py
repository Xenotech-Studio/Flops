"""Resolve a target once and pass only a validated IPv4 address to the private egress."""
from __future__ import annotations

import asyncio
import http.client
import io
import json
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import cast
from typing_extensions import Buffer, override
from urllib.parse import urlencode, urlsplit

from .data import ProxyError

_DENIED = tuple(map(ipaddress.IPv4Network, (
    "0.0.0.0/8", "192.0.0.0/24", "192.88.99.0/24", "240.0.0.0/4",
    "168.63.129.16/32",  # Azure platform virtual IP
)))
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_STATUS = re.compile(rb"HTTP/1\.[01] 200(?: [\x20-\x7e]*)?\r\n")
_CODEX_TARGETS = frozenset({"chatgpt.com", "api.openai.com"})
_DNS_HOST = "dns.google"
_DNS_ADDRESS = ipaddress.IPv4Address("8.8.8.8")
_DNS_TIMEOUT = 3.0
_DNS_BODY_LIMIT = 16384
_LOCAL_ROUTE_TIMEOUT = 2.0


ATTEMPT_ID = re.compile(r"[0-9a-f]{32}")


def attempt_id(value: object = None) -> str:
    return value if isinstance(value, str) and ATTEMPT_ID.fullmatch(value) else secrets.token_hex(16)


def log_attempt(component: str, attempt: str, stage: str, outcome: str, started: float) -> None:
    utc = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    elapsed_ms = round((time.monotonic() - started) * 1000)
    print(f"member {component} utc={utc} attempt={attempt} stage={stage} outcome={outcome} elapsed_ms={elapsed_ms}",
          flush=True)


def allowed_ipv4(ip: ipaddress.IPv4Address, deny: tuple[ipaddress.IPv4Network, ...]) -> bool:
    return ip.is_global and not ip.is_multicast and all(ip not in net for net in _DENIED + deny)


def denied_networks() -> tuple[ipaddress.IPv4Network, ...]:
    return tuple(ipaddress.IPv4Network(raw.strip()) for raw in
                 os.getenv("FLOPS_MEMBER_PROXY_DENY_CIDRS", "").split(",") if raw.strip())


def _local_routes() -> tuple[ipaddress.IPv4Network, ...]:
    # This reads the current namespace's routing table through netlink. No
    # target address is passed to the command and no test connection is made.
    result = subprocess.run(
        ["ip", "-j", "-4", "route", "show", "table", "local", "type", "local"],
        check=True, timeout=_LOCAL_ROUTE_TIMEOUT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    decoded: object = json.loads(result.stdout)
    if not isinstance(decoded, list):
        raise ValueError("unexpected local route table")
    routes: list[ipaddress.IPv4Network] = []
    for item in cast(list[object], decoded):
        if not isinstance(item, dict):
            raise ValueError("unexpected local route")
        route = cast(dict[str, object], item)
        destination = route.get("dst")
        if route.get("type") != "local" or not isinstance(destination, str):
            raise ValueError("unexpected local route")
        routes.append(ipaddress.IPv4Network("0.0.0.0/0" if destination == "default" else destination))
    return tuple(routes)


class _DeadlineReader(io.RawIOBase):
    def __init__(self, conn: ssl.SSLSocket, deadline: float) -> None:
        super().__init__()
        self.conn = conn
        self.deadline = deadline

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Buffer) -> int:
        delay = self.deadline - time.monotonic()
        if delay <= 0:
            raise TimeoutError
        self.conn.settimeout(delay)
        return self.conn.recv_into(buffer)


class _DeadlineResponse:
    def __init__(self, conn: ssl.SSLSocket, deadline: float) -> None:
        self.conn = conn
        self.deadline = deadline

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError("invalid resolver response mode")
        return io.BufferedReader(_DeadlineReader(self.conn, self.deadline))


def _authenticated_addresses(unix_path: str, name: str) -> set[ipaddress.IPv4Address]:
    """Read an authenticated A response through the same numeric CONNECT bridge."""
    deadline = time.monotonic() + _DNS_TIMEOUT

    def remaining() -> float:
        delay = deadline - time.monotonic()
        if delay <= 0:
            raise TimeoutError
        return delay

    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(remaining())
        conn.connect(unix_path)
        authority = f"{_DNS_ADDRESS}:443"
        conn.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
        header = bytearray()
        while not header.endswith(b"\r\n\r\n"):
            conn.settimeout(remaining())
            data = conn.recv(1)
            if not data or len(header) >= 8192:
                raise OSError("resolver CONNECT unavailable")
            header.extend(data)
        if not _STATUS.fullmatch(header.splitlines(keepends=True)[0]):
            raise OSError("resolver CONNECT rejected")
        conn.settimeout(remaining())
        context = ssl.create_default_context()
        with context.wrap_socket(conn, server_hostname=_DNS_HOST) as tls:
            query = urlencode({"name": name, "type": "A"})
            tls.settimeout(remaining())
            tls.sendall(f"GET /resolve?{query} HTTP/1.1\r\nHost: {_DNS_HOST}\r\n"
                        "Accept: application/dns-json\r\nConnection: close\r\n\r\n".encode("ascii"))
            tls.settimeout(remaining())
            with http.client.HTTPResponse(cast(socket.socket, _DeadlineResponse(tls, deadline))) as response:
                response.begin()
                if response.status != 200:
                    raise OSError("resolver HTTP error")
                tls.settimeout(remaining())
                body = response.read(_DNS_BODY_LIMIT + 1)
    if len(body) > _DNS_BODY_LIMIT:
        raise ValueError("resolver response too large")
    decoded: object = json.loads(body)
    if not isinstance(decoded, dict):
        raise ValueError("unexpected resolver response")
    reply = cast(dict[str, object], decoded)
    if (type(reply.get("Status")) is not int or reply["Status"] != 0
            or reply.get("TC") is not False
            or reply.get("Question") != [{"name": name + ".", "type": 1}]):
        raise ValueError("unexpected resolver response")
    # The fixed allowlist currently uses direct A answers. A changed answer
    # shape fails closed instead of accepting records for unrelated names.
    answers = reply.get("Answer")
    if not isinstance(answers, list) or not answers:
        raise ValueError("unexpected resolver answer")
    addresses: set[ipaddress.IPv4Address] = set()
    for item in cast(list[object], answers):
        if not isinstance(item, dict):
            raise ValueError("unexpected resolver answer")
        record = cast(dict[str, object], item)
        address = record.get("data")
        if record.get("type") != 1 or record.get("name") != name + "." or not isinstance(address, str):
            raise ValueError("unexpected resolver answer")
        addresses.add(ipaddress.IPv4Address(address))
    return addresses


@dataclass(frozen=True)
class Egress:
    host: str
    port: int
    deny: tuple[ipaddress.IPv4Network, ...]
    unix_path: str | None = None
    unix_attempt_ids: bool = False
    authenticated_codex_dns: bool = False
    check_local_routes: bool = False

    @classmethod
    def from_environment(cls) -> Egress:
        try:
            url = urlsplit(os.environ["FLOPS_MEMBER_PROXY_UPSTREAM_URL"])
            deny = denied_networks()
            local_routes_setting = os.getenv("FLOPS_MEMBER_PROXY_CHECK_LOCAL_ROUTES", "0")
            if local_routes_setting not in ("0", "1"):
                raise ValueError
            check_local_routes = local_routes_setting == "1"
            if url.scheme == "unix":
                path = Path(url.path)
                if (url.netloc or not path.is_absolute() or ".." in path.parts or path == Path("/")
                        or url.query or url.fragment or "\x00" in url.path):
                    raise ValueError
                return cls("", 0, deny, str(path),
                           os.getenv("FLOPS_MEMBER_PROXY_UNIX_ATTEMPT_ID") == "1",
                           os.getenv("FLOPS_MEMBER_PROXY_AUTHENTICATED_CODEX_DNS") == "1",
                           check_local_routes=check_local_routes)
            host, port = url.hostname, url.port
            if (url.scheme != "http" or not host or not port or port == 7890
                    or host != str(ipaddress.IPv4Address(host))
                    or not ipaddress.IPv4Address(host).is_loopback
                    or url.netloc != f"{host}:{port}" or url.path not in ("", "/")
                    or url.query or url.fragment):
                raise ValueError
        except (KeyError, ValueError):
            raise ProxyError("service_unavailable") from None
        return cls(host, port, deny, check_local_routes=check_local_routes)

    async def resolve(self, host: str) -> str:
        name = host.removesuffix(".")
        if len(name) > 253 or "." not in name or not all(
            _LABEL.fullmatch(label) for label in name.split(".")
        ):
            raise ProxyError("target_denied")
        if self.authenticated_codex_dns and name.lower() in _CODEX_TARGETS:
            if self.unix_path is None or not allowed_ipv4(_DNS_ADDRESS, self.deny):
                raise ProxyError("service_unavailable")
            await self._reject_local_routes({_DNS_ADDRESS})
            try:
                addresses = await asyncio.wait_for(
                    asyncio.to_thread(_authenticated_addresses, self.unix_path, name.lower()), _DNS_TIMEOUT,
                )
            except (OSError, asyncio.TimeoutError, ValueError, KeyError, TypeError, http.client.HTTPException):
                raise ProxyError("upstream_unavailable") from None
        else:
            addresses = await self._system_addresses(name)
        if not addresses or any(not allowed_ipv4(ip, self.deny) for ip in addresses):
            raise ProxyError("target_denied")
        await self._reject_local_routes(addresses)
        return str(min(addresses))

    async def _reject_local_routes(self, addresses: set[ipaddress.IPv4Address]) -> None:
        if not self.check_local_routes:
            return
        try:
            local = await asyncio.to_thread(_local_routes)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ProxyError("service_unavailable") from None
        if any(address in route for address in addresses for route in local):
            raise ProxyError("target_denied")

    @staticmethod
    async def _system_addresses(name: str) -> set[ipaddress.IPv4Address]:
        try:
            literal = ipaddress.IPv4Address(name)
        except ValueError:
            # Absolute DNS name keeps resolver search domains out of the request.
            records = await asyncio.get_running_loop().getaddrinfo(
                name + ".", 443, family=socket.AF_INET, type=socket.SOCK_STREAM,
            )
            return {ipaddress.IPv4Address(record[4][0]) for record in records}
        return {literal}

    async def connect(
        self, host: str, *, attempt: str | None = None, on_stage: Callable[[str], None] | None = None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if on_stage is not None:
            on_stage("resolve")
        target = await self.resolve(host)
        if on_stage is not None:
            on_stage("unix_dial" if self.unix_path is not None else "proxy_dial")
        if self.unix_path is not None:
            reader, writer = await asyncio.open_unix_connection(self.unix_path, limit=8192)
        else:
            reader, writer = await asyncio.open_connection(
                self.host, self.port, family=socket.AF_INET, flags=socket.AI_NUMERICHOST, limit=8192,
            )
        try:
            if on_stage is not None:
                on_stage("upstream_connect")
            authority = f"{target}:443"
            trace = (f"X-Flops-Attempt-ID: {attempt_id(attempt)}\r\n"
                     if self.unix_path is not None and self.unix_attempt_ids else "")
            writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n{trace}\r\n".encode("ascii"))
            await writer.drain()
            response = await reader.readuntil(b"\r\n\r\n")
            if not _STATUS.fullmatch(response.splitlines(keepends=True)[0]):
                raise ProxyError("upstream_unavailable")
            return reader, writer
        except BaseException:
            writer.close()
            raise
