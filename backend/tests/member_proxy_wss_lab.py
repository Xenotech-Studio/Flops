"""Disposable real-TLS member proxy lab. See member_proxy_system/README.md."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys

TARGET = "93.184.216.34"
BODY = b"flops-member-proxy-lab\n"
REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / "backend"), str(REPO / "backend/flops_agent/src")]


def certificates(state: Path) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(timezone.utc)
    ca_key, leaf_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Flops disposable lab CA")])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Flops lab endpoint")])

    def certificate(subject, issuer, key):
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=2)).not_valid_after(now + timedelta(days=2)))

    ca = (certificate(ca_name, ca_name, ca_key)
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
          .sign(ca_key, hashes.SHA256()))
    leaf = (certificate(leaf_name, ca_name, leaf_key)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .add_extension(x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                x509.IPAddress(ipaddress.ip_address(TARGET)),
            ]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    (state / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (state / "leaf.pem").write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    with open(state / "leaf.key", "xb", opener=private_open) as stream:
        stream.write(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))


def private_open(path, flags):
    return os.open(path, flags, 0o600)


def serve(state: Path, ns: str, fd: int) -> None:
    if os.readlink("/proc/self/ns/net") == ns or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("lab requires its own loopback-only network namespace")
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    subprocess.run(["ip", "addr", "add", f"{TARGET}/32", "dev", "lo"], check=True)
    from scripts.test_sandbox import TestSandbox
    with socket.socket(fileno=fd) as listener, TestSandbox() as sandbox:
        if listener.getsockname()[0] != "127.0.0.1":
            raise SystemExit("lab ingress must be bound on the host loopback")
        asyncio.run(run_lab(state, listener, sandbox.socket))


async def run_lab(state: Path, listener: socket.socket, redis_socket: str) -> None:
    from fastapi import FastAPI
    import redis
    import uvicorn

    from agent.llm_system.official_subscription import set_subscription_tier
    from agent.llm_system.user_entitlements import MAPPING_KEY
    from agent.member_proxy_system import router
    from agent.member_proxy_system.bridge import Bridge
    from agent.member_proxy_system.data import ProxyError
    from agent.member_proxy_system.egress import Egress
    from infra import redis_clients

    client = redis.Redis(unix_socket_path=redis_socket, db=7)
    redis_clients.redis_client_user = client
    client.set(MAPPING_KEY, '{"shareholder":["member_proxy"],"founder":["member_proxy"]}', nx=True)
    app = FastAPI()
    app.state.redis_user = client
    app.include_router(router)
    for tier in ("shareholder", "none"):
        user, token = f"fixture-lab-{secrets.token_hex(12)}", secrets.token_hex(32)
        client.setex(f"access_token_lookup:{token}", 86400, user)
        client.setex(f"access_token:{user}:{token}", 86400, "synthetic")
        set_subscription_tier(user, tier)
        with open(state / f"{tier}.token", "x", opener=private_open) as stream:
            stream.write(token + "\n")

    class Fake7890(Bridge):
        async def _dial(self, target, *, attempt=None):
            if str(target) != TARGET:
                raise OSError("fake upstream only serves the fixture")
            reader, writer = await super()._dial(target)
            with (state / "fake-targets.log").open("a") as history:
                history.write(f"CONNECT {target}:443\n")
            return reader, writer

    fake_upstream = Egress("127.0.0.1", 7890, ())

    class LabBridge(Bridge):
        async def _dial(self, target, *, attempt=None):
            try:
                return await fake_upstream.connect(str(target))
            except (ProxyError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
                raise OSError("fixture upstream unavailable") from exc

    async def target(reader, writer):
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            if request.startswith(b"GET /probe HTTP/1.1\r\n"):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(BODY)).encode()
                             + b"\r\nConnection: close\r\n\r\n" + BODY)
                await writer.drain()
        finally:
            writer.close()

    bridge_path = state / "connect.sock"
    os.environ["FLOPS_MEMBER_PROXY_UPSTREAM_URL"] = f"unix://{bridge_path}"
    os.environ["FLOPS_MEMBER_PROXY_UNIX_ATTEMPT_ID"] = "1"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(state / "leaf.pem", state / "leaf.key")
    uvicorn_config = uvicorn.Config(app, ssl_certfile=str(state / "leaf.pem"), ssl_keyfile=str(state / "leaf.key"),
                                    proxy_headers=False, access_log=False, ws_max_size=32773, ws_max_queue=8)
    async with (
        await asyncio.start_server(target, TARGET, 443, ssl=context, limit=4096),
        await asyncio.start_server(Fake7890(()).handle, "127.0.0.1", 7890, limit=1024),
        await asyncio.start_unix_server(LabBridge(()).handle, path=bridge_path, limit=1024),
    ):
        port = listener.getsockname()[1]
        (state / "port").write_text(f"{port}\n")
        print(f"Lab loopback port {port}; state directory {state}", flush=True)
        await uvicorn.Server(uvicorn_config).serve(sockets=[listener])


async def verify(state: Path) -> None:
    import urllib.request
    import websockets

    from subsystems.port_relay_system.protocol import decode_data, encode_data

    port = int((state / "port").read_text())
    token = (state / "shareholder.token").read_text().strip()
    inactive = (state / "none.token").read_text().strip()
    context = ssl.create_default_context(cafile=str(state / "ca.pem"))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context),
    )
    for credential, eligible in ((token, True), (inactive, False)):
        request = urllib.request.Request(f"https://127.0.0.1:{port}/api/member-proxy/v1/status",
                                         headers={"Authorization": f"Bearer {credential}"})
        with opener.open(request, timeout=5) as response:
            assert json.load(response) == {"eligible": eligible, "configured": True}
    uri = f"wss://127.0.0.1:{port}/api/ws/member-proxy/v1"

    def hello(credential: str, host: str, *, attempt: str | None = None) -> str:
        fields = {"attempt_id": attempt} if attempt is not None else {}
        return json.dumps({"type": "hello", "version": 1, "access_token": credential,
                           "host": host, "port": 443, **fields})

    for credential, host, error in ((inactive, TARGET, "membership_required"), (token, "127.0.0.1", "target_denied")):
        async with websockets.connect(uri, ssl=context) as ws:
            await ws.send(hello(credential, host))
            assert json.loads(await ws.recv()) == {"type": "error", "code": error}

    async with websockets.connect(uri, ssl=context) as ws:
        await ws.send(hello(token, TARGET, attempt=secrets.token_hex(16)))
        assert json.loads(await ws.recv())["type"] == "ready"
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = context.wrap_bio(incoming, outgoing, server_hostname=TARGET)

        async def exchange(operation):
            while True:
                try:
                    result = operation()
                except ssl.SSLWantReadError:
                    while outgoing.pending:
                        await ws.send(encode_data(1, outgoing.read(32768)))
                    while True:
                        message = await ws.recv()
                        if isinstance(message, bytes):
                            frame = decode_data(message)
                            assert frame is not None and frame[0] == 1
                            incoming.write(frame[1])
                            await ws.send(json.dumps({"type": "credit", "bytes": len(frame[1])}))
                            break
                        assert json.loads(message)["type"] == "credit"
                else:
                    while outgoing.pending:
                        await ws.send(encode_data(1, outgoing.read(32768)))
                    return result

        await exchange(tls.do_handshake)
        await exchange(lambda: tls.write(f"GET /probe HTTP/1.1\r\nHost: {TARGET}\r\n\r\n".encode()))
        response = bytearray()
        while BODY not in response:
            response.extend(await exchange(tls.read))
        assert response.startswith(b"HTTP/1.1 200 OK\r\n")
    assert set((state / "fake-targets.log").read_text().splitlines()) == {f"CONNECT {TARGET}:443"}
    print("PASS: HTTPS eligibility, WSS policy denial, numeric fake 7890 CONNECT, verified target TLS and HTTP bytes")


def main() -> None:
    if len(sys.argv) == 5 and sys.argv[1] == "--child":
        serve(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["serve", "check"])
    parser.add_argument("state", type=Path, help="fresh private directory for serve, existing directory for check")
    args = parser.parse_args()
    state = args.state.resolve()
    if args.mode == "check":
        asyncio.run(asyncio.wait_for(verify(state), 20))
        return

    state.mkdir(mode=0o700)
    certificates(state)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        fd = listener.fileno()
        os.set_inheritable(fd, True)
        os.execvp("unshare", [
            "unshare", "--user", "--map-root-user", "--net", sys.executable, __file__, "--child",
            str(state), os.readlink("/proc/self/ns/net"), str(fd),
        ])


if __name__ == "__main__":
    main()
