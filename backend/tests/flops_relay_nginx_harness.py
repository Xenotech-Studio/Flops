"""Exercise the relay Nginx config and server:app in a disposable network namespace."""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT), str(ROOT / "backend"), str(ROOT / "backend/flops_agent/src"),
    str(ROOT / "scripts/deploy/flops-relay"),
]
from ingress import Ingress, relay_listener
RELAY = "flops-relay.xenotech.studio"
LEGACY = "flops.xenotech.studio"
DAD = "dad2026.xenotech.studio"
CLIENT_IP = "X-Flops-Relay-Client-IP"
MEMBER_STATUS = "/api/member-proxy/v1/status"
MEMBER_WS = "/api/ws/member-proxy/v1"
TARGET = "93.184.216.34"
SHARED_SOURCE = "9.9.9.9"


def certificate_files(state):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=state, check=True, capture_output=True)

    for ca in ("origin", "dele", "other"):
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-nodes", "-days", "1", "-subj", f"/CN={ca} harness CA",
                "-keyout", f"{ca}.key", "-out", f"{ca}.pem")

    for leaf, ca, extensions in (
        ("server", "origin", f"extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{RELAY},DNS:{LEGACY},DNS:{DAD}\n"),
        ("client", "dele", "extendedKeyUsage=clientAuth\n"),
        ("untrusted", "other", "extendedKeyUsage=clientAuth\n"),
    ):
        openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-nodes", "-subj", f"/CN={leaf}", "-keyout", f"{leaf}.key", "-out", f"{leaf}.csr")
        (state / "extensions").write_text(extensions)
        openssl("x509", "-req", "-in", f"{leaf}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key",
                "-CAcreateserial", "-days", "1", "-extfile", "extensions", "-out", f"{leaf}.pem")


def nginx_config(state, backend, relay_port, legacy_port, canonical_config, dad_config):
    deploy = ROOT / "scripts/deploy/flops-relay"
    identity = (deploy / "identity.conf.example").read_text()
    identity = (identity.replace("18443", str(relay_port))
                .replace("127.0.0.1/32", "127.0.0.2/32")
                .replace("/etc/nginx/flops-relay/", f"{state}/")
                .replace("origin-chain.pem", "server.pem")
                .replace("origin.key", "server.key")
                .replace("dele-client-ca.pem", "dele.pem"))
    (state / "identity.conf").write_text(identity)
    relay = (deploy / "origin.conf").read_text().replace("/etc/nginx/flops-relay/", f"{state}/")
    relay = relay.replace("/run/flops-relay/origin.sock", str(state / "origin.sock"))
    # Use the checked-in canonical HTTPS locations as the control.
    canonical = canonical_config.read_text()
    zones, servers = canonical.split("server {", 1)
    legacy = "server {" + servers.split("server {\n    listen       443 ssl;", 1)[1]
    legacy = legacy.replace("server {", f"server {{\n    listen 127.0.0.1:{legacy_port} ssl;", 1)
    legacy = legacy.replace("/home/ubuntu/__ssl__/xenotech.studio/xenotech.studio_bundle.pem", str(state / "server.pem"))
    legacy = legacy.replace("/home/ubuntu/__ssl__/xenotech.studio/xenotech.studio.key", str(state / "server.key"))
    demo = ROOT / "scripts/deploy/browser-wait-demo"
    legacy = legacy.replace("/etc/nginx/flops-browser-wait-location.conf", str(demo / "nginx-location.conf"))
    dad_location = dad_config.read_text().split("location /api {", 1)[1].split("\n    }", 1)[0]
    dad = (
        f"server {{ listen 127.0.0.1:{legacy_port} ssl; server_name {DAD}; "
        f"ssl_certificate {state / 'server.pem'}; ssl_certificate_key {state / 'server.key'}; "
        "location /api {" + dad_location + "} }"
    )
    (state / "dist").mkdir()
    (state / "dist/index.html").write_text("relay harness static page")
    sites = (zones + legacy + "\n" + dad + "\n" + relay).replace("127.0.0.1:9994", f"127.0.0.1:{backend}")
    sites = sites.replace("/home/ubuntu/flowseries/Flops/FlopsWeb/dist", str(state / "dist"))
    sites = sites.replace("/home/ubuntu/flowseries/Flops/logs/", f"{state}/")
    config = state / "nginx.conf"
    config.write_text(
        "worker_processes 1; daemon off; master_process off; pid nginx.pid; "
        "error_log stderr warn; events {} http { access_log off;\n"
        f"include /etc/nginx/mime.types; include {demo / 'nginx-rate.conf'};\n{sites}\n}}"
    )
    return ["nginx", "-p", f"{state}/", "-c", str(config)]


def tls_context(state, client=None):
    context = ssl.create_default_context(cafile=str(state / "origin.pem"))
    if client:
        context.load_cert_chain(state / f"{client}.pem", state / f"{client}.key")
    return context


async def verify(state, relay_port, legacy_port, observations, password, fixture_id, requests, set_tier, backend_port):
    from srptools import SRPClientSession
    from websockets.exceptions import InvalidStatusCode
    from websockets.legacy.client import connect
    from subsystems.port_relay_system.protocol import decode_data, encode_data
    from subsystems.user_system import srp_helper

    trusted = tls_context(state, "client")
    plain = tls_context(state)
    untrusted = tls_context(state, "untrusted")

    def request(path, *, address="8.8.4.4", headers=None, context=trusted,
                port=relay_port, name=RELAY, peer="127.0.0.2", payload=None, method="GET"):
        outgoing = {
            "Host": name, "X-Real-IP": "127.0.0.1", "X-Forwarded-For": "127.0.0.1",
            "X-Forwarded-Proto": "http", "Forwarded": "for=127.0.0.1",
        }
        if address is not None:
            outgoing[CLIENT_IP] = address
        outgoing.update(headers or {})
        if payload is not None:
            outgoing["Content-Type"] = "application/json"
        conn = HTTPSConnection(name, port, timeout=3, context=context)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3, source_address=(peer, 0)) as tcp:
                conn.sock = context.wrap_socket(tcp, server_hostname=name)
                conn.request("POST" if payload is not None else method, path, body=payload, headers=outgoing)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    async def http(*args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(requests, partial(request, *args, **kwargs))

    path = "/api/auth/config"
    for context in (plain, untrusted):
        assert (await http(path, context=context))[0] in (400, 403)
    assert (await http(path, peer="127.0.0.3"))[0] == 400
    assert (await http(path, headers={"Host": LEGACY}))[0] == 421
    assert (await http(path, name=LEGACY, headers={"Host": RELAY}))[0] == 421
    for address in (None, "garbage", "127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1",
                    "10.0.0.1", "169.254.1.1", "192.168.0.1", "100.64.0.2",
                    "2001:db8::1", "fc00::1", "8.8.4.4:93", "8.8.4.4, 1.1.1.1", "8.8.444.4"):
        assert (await http(path, address=address))[0] == 400, address
    assert observations == []
    spoofed = {
        "X-Flops-Verified-Client-IP": "8.8.8.8", CLIENT_IP: "8.8.8.8",
        "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "https",
        "X-Real-IP": "127.0.0.1", "Forwarded": "for=127.0.0.1",
    }

    def direct(path, headers=None, method="GET", peer=SHARED_SOURCE, payload=None):
        conn = HTTPConnection("127.0.0.1", backend_port, timeout=3, source_address=(peer, 0))
        try:
            conn.request(method, path, body=payload, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    async def raw(*args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(requests, partial(direct, *args, **kwargs))

    assert (await raw(path, headers={**spoofed, "Host": RELAY}))[0] == 421
    assert (await raw(path, headers=spoofed))[0] == 200
    assert observations[-1] == (path, SHARED_SOURCE, "http", SHARED_SOURCE, None, None)
    tick = "/internal/dream/tick"
    headers = {**spoofed, "X-Internal-Dream-Token": os.environ["FLOPS_DREAM_INTERNAL_TOKEN"]}
    assert (await raw(tick, headers=headers, method="POST"))[0] == 403
    status, body = await raw(tick, headers={"X-Internal-Dream-Token": headers["X-Internal-Dream-Token"]},
                             method="POST", peer="127.0.0.1")
    assert status == 200 and json.loads(body)["note"] == "dream disabled"

    async def unix_request(path, sources):
        reader, writer = await asyncio.open_unix_connection(state / "origin.sock")
        try:
            headers = b"".join(b"X-Flops-Verified-Client-IP: " + value + b"\r\n" for value in sources)
            writer.write(f"GET {path} HTTP/1.1\r\nHost: {RELAY}\r\nConnection: close\r\n".encode()
                         + headers + b"\r\n")
            await writer.drain()
            return int((await reader.readline()).split()[1])
        finally:
            writer.close()
            await writer.wait_closed()

    for sources in ([], [b"127.0.0.1"], [b"8.8.8.8", b"1.1.1.1"]):
        assert await unix_request(path, sources) == 403
    assert await unix_request(tick, [b"8.8.8.8"]) == 404

    for address in ("8.8.4.4", "2606:4700::1111"):
        assert (await http(path, address=address))[0] == 200
        assert observations[-1] == (path, address, "https", address, None, None)
    assert (await http("/"))[2] == b"relay harness static page"
    observations_before_blocked_paths = len(observations)
    for protected in ("/internal/dream/tick", "/internal/account-writes/a/read",
                      "/api/%2e%2e/internal/dream/tick", "/_dev/browser-test/backend-wait"):
        assert (await http(protected))[0] == 404
    assert len(observations) == observations_before_blocked_paths

    login = json.dumps({"id": fixture_id, "password": password})
    assert (await http("/api/login", payload=json.dumps({"id": fixture_id, "password": "wrong"})))[0] == 400
    status, response_headers, body = await http("/api/login", payload=login)
    assert status == 200
    token = json.loads(body)["access_token"]
    cookie = next(v for k, v in response_headers.items() if k.lower() == "set-cookie").split(";", 1)[0]
    bearer = {"Authorization": f"Bearer {token}"}
    direct_status, _ = await raw(
        "/api/login", headers={**spoofed, "Content-Type": "application/json"},
        method="POST", payload=login,
    )
    assert direct_status == 200
    assert (await raw(MEMBER_STATUS, headers={**spoofed, **bearer}))[0] == 401
    assert (await raw("/api/me/entitlements", headers=bearer))[0] == 200

    try:
        async with connect(
            f"ws://127.0.0.1:{backend_port}{MEMBER_WS}", local_addr=(SHARED_SOURCE, 0),
            extra_headers=spoofed, open_timeout=3,
        ):
            raise AssertionError("direct TCP gained relay WSS authority")
    except InvalidStatusCode as exc:
        assert exc.status_code == 403

    legacy_login_status, _, _ = await http(
        "/api/login", payload=login, port=legacy_port, name=LEGACY, context=plain, address=None,
    )
    assert legacy_login_status == 200
    assert (await http("/api/dad2026/pubkey", port=legacy_port, name=DAD, context=plain,
                       peer=SHARED_SOURCE, address=None))[0] == 200
    assert observations[-1][1] == SHARED_SOURCE
    assert (await http(MEMBER_STATUS, port=legacy_port, name=DAD, context=plain, peer=SHARED_SOURCE,
                       headers={**bearer, "X-Forwarded-Proto": "https"}, address=None))[0] == 401
    entitlement = "/api/me/entitlements"
    assert (await http(entitlement))[0] == 401
    assert json.loads((await http(entitlement, headers=bearer))[2]) == {"entitlements": ["member_proxy"]}
    assert (await http(entitlement, headers={"Cookie": cookie, "Origin": f"https://{RELAY}"}))[0] == 200
    assert (await http(entitlement, headers={**bearer, "Origin": "https://elsewhere.invalid"}))[0] == 403
    assert (await http("/api/admin/subscription-entitlements", headers=bearer))[0] == 403

    challenge_path, proof_path = "/api/srp/login/challenge", "/api/srp/login/proof"
    status, _, body = await http(challenge_path, payload=json.dumps({"id": fixture_id}))
    assert status == 200
    challenge = json.loads(body)
    derived = srp_helper.derive_srp_password(password, challenge["salt"])
    client = SRPClientSession(srp_helper._make_context(fixture_id, derived))
    _, proof, server_proof = client.process(challenge["B"], challenge["salt"])
    payload = json.dumps({"session_id": challenge["session_id"], "A": client.public, "M1": proof.decode()})
    status, _, body = await http(proof_path, payload=payload)
    assert status == 200 and json.loads(body)["M2"] == server_proof.decode()
    assert (await http(proof_path, payload=payload))[0] == 403

    preflight = {"Origin": "https://elsewhere.invalid", "Access-Control-Request-Method": "GET",
                 "Access-Control-Request-Headers": "authorization"}
    status, headers, _ = await http(path, headers=preflight, method="OPTIONS")
    assert status == 200 and "access-control-allow-credentials" not in {k.lower() for k in headers}
    assert (await http(entitlement, headers={"Cookie": cookie, "Sec-Fetch-Site": "same-site"}))[0] == 401

    cross_headers = {"Origin": "https://elsewhere.invalid", "Cookie": cookie}
    status, headers, body = await http(MEMBER_STATUS, address="1.1.1.2", headers={**cross_headers, **bearer})
    assert status == 200 and json.loads(body) == {"eligible": True, "configured": True}
    cors_headers = {k.lower(): v for k, v in headers.items()}
    assert cors_headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in cors_headers
    assert observations[-1][-1] is None
    assert (await http(MEMBER_STATUS, address="1.1.1.2", headers=cross_headers))[0] == 401

    def ws(address, *, port=relay_port, name=RELAY, context=trusted, origin=None, path=MEMBER_WS, peer="127.0.0.2"):
        return connect(
            f"wss://{name}:{port}{path}", host="127.0.0.1", server_hostname=name,
            ssl=context, local_addr=(peer, 0), extra_headers={CLIENT_IP: address},
            open_timeout=3, close_timeout=1, origin=origin,
        )

    def hello(credential, target=TARGET):
        return json.dumps({"type": "hello", "version": 1, "access_token": credential,
                           "host": target, "port": 443})

    async with ws("8.8.8.8") as connection:
        await connection.send(hello(token))
        assert json.loads(await connection.recv())["type"] == "ready"
        await connection.send(encode_data(1, b"isolated bridge bytes"))
        while True:
            frame = await connection.recv()
            if isinstance(frame, bytes):
                assert decode_data(frame) == (1, b"isolated bridge bytes")
                break
            assert json.loads(frame)["type"] == "credit"
    for credential, target, code in (
        ("invalid", TARGET, "invalid_token"), (token, "127.0.0.1", "target_denied"),
    ):
        async with ws("8.8.8.8") as connection:
            await connection.send(hello(credential, target))
            assert json.loads(await connection.recv()) == {"type": "error", "code": code}

    set_tier(fixture_id, "none")
    status, _, body = await http(MEMBER_STATUS, address="1.1.1.2", headers=bearer)
    assert status == 200 and json.loads(body) == {"eligible": False, "configured": True}
    async with ws("8.8.8.8") as connection:
        await connection.send(hello(token))
        assert json.loads(await connection.recv()) == {"type": "error", "code": "membership_required"}
    set_tier(fixture_id, "shareholder")

    async def handshake(address, **kwargs):
        try:
            async with ws(address, **kwargs):
                return 101
        except InvalidStatusCode as exc:
            return exc.status_code

    assert await handshake("8.8.8.8", origin="https://elsewhere.invalid") == 403
    same = await asyncio.gather(*(handshake(SHARED_SOURCE) for _ in range(12)))
    assert same.count(101) == 9 and same.count(429) == 3, same
    assert await handshake(SHARED_SOURCE, path="/api/ws/member-proxy/%76%31") == 429
    assert await handshake("9.9.9.10") == 101
    assert await handshake("8.8.8.8", port=legacy_port, name=LEGACY, context=plain, peer=SHARED_SOURCE) == 101
    assert observations[-1][1] == SHARED_SOURCE  # Canonical location ignores the relay header.
    statuses = await asyncio.gather(*(http(MEMBER_STATUS, address=SHARED_SOURCE, headers=bearer) for _ in range(20)))
    assert sorted(item[0] for item in statuses) == [200] * 17 + [429] * 3
    status, _, _ = await http(MEMBER_STATUS, address="9.9.9.10", headers=bearer)
    assert status == 200
    status, _, _ = await http(
        MEMBER_STATUS, port=legacy_port, name=LEGACY, context=plain, peer=SHARED_SOURCE, headers=bearer,
    )
    assert status == 200 and observations[-1][1] == SHARED_SOURCE


async def run(state, sandbox, canonical_config, dad_config):
    import redis
    import uvicorn
    os.environ["FLOPS_DREAM_INTERNAL_TOKEN"] = secrets.token_hex(24)
    os.environ["FLOPS_MEMORY_DREAM"] = "0"
    import server
    from agent.llm_system.official_subscription import set_subscription_tier
    from agent.llm_system.user_entitlements import MAPPING_KEY
    from agent.member_proxy_system.bridge import Bridge
    from infra import redis_clients
    from subsystems.user_system import srp_helper

    backing = redis.Redis(unix_socket_path=sandbox.socket, db=7)
    server.app.state.redis_user = backing
    redis_clients.redis_client_user = backing
    fixture_id, password = f"fixture-relay-{secrets.token_hex(10)}", secrets.token_hex(24)
    salt = srp_helper.generate_salt_hex()
    verifier = srp_helper.compute_verifier(fixture_id, srp_helper.derive_srp_password(password, salt), salt)
    backing.set(f"user:{fixture_id}", json.dumps({
        "id": fixture_id, "password": password, "srp_salt": salt, "srp_verifier": verifier,
    }))
    backing.set(MAPPING_KEY, '{"shareholder":["member_proxy"],"founder":["member_proxy"]}')
    set_subscription_tier(fixture_id, "shareholder")
    observations = []

    async def app(scope, receive, send):
        headers = dict(scope["headers"])
        observations.append((
            scope["path"], scope["client"][0], scope["scheme"],
            headers.get(b"x-forwarded-for", b"").decode(), headers.get(b"forwarded"),
            bool(headers.get(b"cookie")) or None,
        ))
        assert b"x-flops-relay-client-ip" not in headers
        assert b"x-flops-verified-client-ip" not in headers
        await server.app(scope, receive, send)

    async def echo(reader, writer):
        try:
            while data := await reader.read(4096):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()

    bridge_path = state / "connect.sock"
    os.environ["FLOPS_MEMBER_PROXY_UPSTREAM_URL"] = f"unix://{bridge_path}"
    os.environ["FLOPS_MEMBER_PROXY_UNIX_ATTEMPT_ID"] = "1"
    os.environ["FLOPS_MEMBER_PROXY_CHECK_LOCAL_ROUTES"] = "0"
    # A numeric fixture peer in a loopback-only namespace exercises Bridge._dial.
    async with (
        await asyncio.start_server(echo, TARGET, 443),
        await asyncio.start_unix_server(Bridge(()).handle, path=bridge_path, limit=1024),
    ):
        with ExitStack() as stack:
            listeners = [stack.enter_context(socket.socket()) for _ in range(3)]
            for listener in listeners:
                listener.bind(("127.0.0.1", 0))
            backend_port, relay_port, legacy_port = [sock.getsockname()[1] for sock in listeners]
            for listener in listeners[1:]:
                listener.close()
            relay_socket = stack.enter_context(relay_listener(state / "origin.sock"))
            command = nginx_config(state, backend_port, relay_port, legacy_port, canonical_config, dad_config)
            subprocess.run([*command, "-t"], check=True)
            nginx = await asyncio.create_subprocess_exec(*command)
            uv = uvicorn.Server(uvicorn.Config(Ingress(app), lifespan="off", access_log=False, proxy_headers=False))
            serving = asyncio.create_task(uv.serve(sockets=[listeners[0], relay_socket]))
            try:
                for _ in range(100):
                    if uv.started and nginx.returncode is None:
                        try:
                            _, writer = await asyncio.open_connection("127.0.0.1", relay_port)
                        except ConnectionRefusedError:
                            pass
                        else:
                            writer.close()
                            await writer.wait_closed()
                            break
                    await asyncio.sleep(0.03)
                else:
                    raise RuntimeError("isolated services did not start")
                # Keep client I/O out of the executor used by Flops' Redis calls.
                with ThreadPoolExecutor(max_workers=24) as requests:
                    await asyncio.wait_for(
                        verify(state, relay_port, legacy_port, observations, password,
                               fixture_id, requests, set_subscription_tier, backend_port), 35,
                    )
            finally:
                uv.should_exit = True
                await serving
                if nginx.returncode is None:
                    # Only the Nginx process created by this harness.
                    nginx.terminate()
                await nginx.wait()


if __name__ == "__main__":
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("requires an isolated loopback-only network namespace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("canonical_config", type=Path, help="isolated copy of the live Flops nginx.conf")
    parser.add_argument("dad_config", type=Path, help="isolated copy of the live dad2026 nginx.conf")
    args = parser.parse_args()
    from scripts.test_sandbox import TestSandbox
    with tempfile.TemporaryDirectory(prefix="flops-relay-", dir="/tmp") as tmp, TestSandbox() as sandbox:
        state = Path(tmp)
        certificate_files(state)
        asyncio.run(run(state, sandbox, args.canonical_config, args.dad_config))
    print("PASS: relay TLS, source, Flops login and permissions, Unix member bridge, WSS and status rate limits")
