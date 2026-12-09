"""Single Flops worker with the existing TCP ingress and an owner-only relay socket."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import socket
import stat
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

RELAY_HOST = b"flops-relay.xenotech.studio"
LEGACY_HOST = b"flops.xenotech.studio"
MEMBER_PATHS = {"/api/member-proxy/v1/status", "/api/ws/member-proxy/v1"}
RELAY_IP = b"x-flops-verified-client-ip"
FORWARDING_HEADERS = {RELAY_IP, b"x-flops-relay-client-ip", b"forwarded", b"x-real-ip"}


def parse_ip(value: bytes):
    if not value or len(value) > 45 or b"%" in value:
        return None
    try:
        return ipaddress.ip_address(value.decode("ascii"))
    except ValueError:
        return None


def public_ip(value: bytes):
    address = parse_ip(value)
    if (address is None or not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified
            or (address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo))):
        return None
    return address


async def reject(scope, send, status):
    if scope["type"] == "websocket":
        # Older Uvicorn WebSocket implementations use a 403 handshake denial.
        await send({"type": "websocket.close", "code": 1008})
    else:
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})


class Ingress:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)

        headers = scope["headers"]
        hosts = [value for name, value in headers if name == b"host"]
        local = scope.get("server")
        peer = scope.get("client")
        path = scope["path"]
        scheme = scope["scheme"]
        if local is None and peer is None:
            # With proxy_headers=False, Uvicorn 0.32 supplies (None, None)
            # for the sole AF_UNIX listener and address tuples for AF_INET.
            sources = [value for name, value in headers if name == RELAY_IP]
            source = public_ip(sources[0]) if len(sources) == 1 else None
            if hosts != [RELAY_HOST] or source is None:
                return await reject(scope, send, 403)
            if not (path.startswith("/api/") or path == "/portfwd/v1/session"):
                return await reject(scope, send, 404)
            peer = (str(source), 0)
            scheme = "wss" if scope["type"] == "websocket" else "https"
        elif local is None or peer is None:
            return await reject(scope, send, 403)
        elif any(host.lower().split(b":", 1)[0].rstrip(b".") == RELAY_HOST for host in hosts):
            return await reject(scope, send, 421)
        elif peer[0] in {"127.0.0.1", "::1"}:
            # Both existing local Nginx vhosts append or replace XFF with the
            # actual peer as its last entry. Raw localhost jobs send no XFF.
            forwarded = [value for name, value in headers if name == b"x-forwarded-for"]
            if forwarded:
                source = parse_ip(forwarded[-1].rsplit(b",", 1)[-1].strip())
                if source is None:
                    return await reject(scope, send, 400)
                peer = (str(source), 0)
            protocols = [value for name, value in headers if name == b"x-forwarded-proto"]
            # The other live vhost proxies generic /api and does not
            # overwrite X-Forwarded-Proto. Only the regular Flops TLS
            # locations supply both this Host and an explicit scheme.
            member_origin = path.rstrip("/") not in MEMBER_PATHS or hosts == [LEGACY_HOST]
            if member_origin and protocols and protocols[-1] in {b"http", b"https", b"ws", b"wss"}:
                tls = protocols[-1] in {b"https", b"wss"}
                scheme = ("wss" if tls else "ws") if scope["type"] == "websocket" else ("https" if tls else "http")

        cleaned = [
            (name, value) for name, value in headers
            if name not in FORWARDING_HEADERS and not name.startswith(b"x-forwarded-")
        ]
        cleaned.append((b"x-forwarded-for", peer[0].encode("ascii")))
        cleaned.append((b"x-real-ip", peer[0].encode("ascii")))
        scope = {**scope, "client": peer, "scheme": scheme, "headers": cleaned}
        await self.app(scope, receive, send)


def create_app():
    import server

    return Ingress(server.app)


@contextmanager
def relay_listener(path: Path):
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
        raise SystemExit("relay socket directory must be owned by the service user with mode 0700")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # bind fails closed on an existing name, including stale sockets.
        listener.bind(str(path))
        entry = path.lstat()
        try:
            path.chmod(0o600)
            listener.set_inheritable(True)
            yield listener
        finally:
            current = path.lstat() if path.exists() else None
            if current and (current.st_dev, current.st_ino) == (entry.st_dev, entry.st_ino):
                path.unlink()


def main():
    import uvicorn
    from uvicorn.supervisors import ChangeReload

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9994)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    # A factory import string is required by Uvicorn's reload subprocess.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    config = uvicorn.Config(
        "ingress:create_app", factory=True, host=args.host, port=args.port,
        proxy_headers=False, reload=args.reload, workers=1,
    )
    server = uvicorn.Server(config)
    with config.bind_socket() as public, relay_listener(args.socket) as relay:
        listeners = [public, relay]
        if args.reload:
            ChangeReload(config, target=server.run, sockets=listeners).run()
        else:
            server.run(sockets=listeners)


if __name__ == "__main__":
    main()
