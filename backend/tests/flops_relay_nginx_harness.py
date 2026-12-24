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
]
RELAY = "flops-relay.xenotech.studio"
LEGACY = "flops.xenotech.studio"
DAD = "dad2026.xenotech.studio"
CLIENT_IP = "X-Flops-Relay-Client-IP"
MEMBER_STATUS = "/api/member-proxy/v1/status"
MEMBER_WS = "/api/ws/member-proxy/v1"
PORTFWD_WS = "/portfwd/v1/session"
SSE_PROBE = "/api/__harness_sse_probe"
TARGET = "93.184.216.34"
RELAY_PEER = "127.0.0.2"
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
                .replace("/etc/nginx/flops-relay/", f"{state}/")
                .replace("origin-chain.pem", "server.pem")
                .replace("origin.key", "server.key")
                .replace("dele-client-ca.pem", "dele.pem"))
    (state / "identity.conf").write_text(identity)
    relay = (deploy / "origin.conf").read_text().replace("/etc/nginx/flops-relay/", f"{state}/")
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
    (state / "dist/worker.mjs").write_text("export const ok = true;\n")
    sites = (zones + legacy + "\n" + dad + "\n" + relay).replace("127.0.0.1:9994", f"127.0.0.1:{backend}")
    sites = sites.replace("/home/ubuntu/flowseries/Flops/FlopsWeb/dist", str(state / "dist"))
    sites = sites.replace("/home/ubuntu/flowseries/Flops/logs/", f"{state}/")
    user_line = "user root; " if os.geteuid() == 0 else ""
    config = state / "nginx.conf"
    config.write_text(
        f"{user_line}worker_processes 1; daemon off; master_process off; pid nginx.pid; "
        "error_log stderr warn; events {} http { access_log off;\n"
        f"client_body_temp_path {state}/body; proxy_temp_path {state}/proxy; "
        f"fastcgi_temp_path {state}/fastcgi; uwsgi_temp_path {state}/uwsgi; scgi_temp_path {state}/scgi;\n"
        f"include /etc/nginx/mime.types; include {demo / 'nginx-rate.conf'};\n{sites}\n}}"
    )
    return ["nginx", "-p", f"{state}/", "-c", str(config)]


def tls_context(state, client=None):
    context = ssl.create_default_context(cafile=str(state / "origin.pem"))
    if client:
        context.load_cert_chain(state / f"{client}.pem", state / f"{client}.key")
    return context


async def verify(state, relay_port, legacy_port, observations, password, fixture_id, requests, set_tier, backend_port, sse_release):
    from srptools import SRPClientSession
    from websockets.exceptions import InvalidStatusCode
    from websockets.legacy.client import connect
    from subsystems.port_relay_system.protocol import decode_data, encode_data
    from subsystems.user_system import srp_helper

    trusted = tls_context(state, "client")
    plain = tls_context(state)
    untrusted = tls_context(state, "untrusted")

    def request(path, *, address=None, headers=None, context=trusted,
                port=relay_port, name=RELAY, peer=RELAY_PEER, payload=None, method="GET"):
        outgoing = {
            "Host": name, "X-Real-IP": "127.0.0.1", "X-Forwarded-For": "127.0.0.1",
            "X-Forwarded-Proto": "http", "Forwarded": "for=127.0.0.1",
        }
        if address is not None:
            outgoing[CLIENT_IP] = address
        outgoing.update(headers or {})
        if payload is not None:
            outgoing["Content-Type"] = "application/json"
        conn = HTTPSConnection(name, port, timeout=5, context=context)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5, source_address=(peer, 0)) as tcp:
                conn.sock = context.wrap_socket(tcp, server_hostname=name)
                conn.request("POST" if payload is not None else method, path, body=payload, headers=outgoing)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    async def http(*args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(requests, partial(request, *args, **kwargs))

    path = "/api/auth/config"
    # mTLS, source IP, loopback guard, and SNI/Host pinning remain enforced.
    for context in (plain, untrusted):
        assert (await http(path, context=context))[0] in (400, 403)
    assert (await http(path, peer="127.0.0.3"))[0] == 403
    assert (await http(path, peer="127.0.0.1"))[0] == 403
    assert (await http(path, headers={"Host": LEGACY}))[0] == 421
    assert (await http(path, name=LEGACY, headers={"Host": RELAY}))[0] == 421
    assert observations == []

    # Client real IP header is no longer required; spoofed forwarding headers are
    # overwritten with the verified non-loopback relay peer address.
    spoofed = {
        "X-Flops-Verified-Client-IP": "127.0.0.1", CLIENT_IP: "127.0.0.1",
        "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "http",
        "X-Real-IP": "127.0.0.1", "Forwarded": "for=127.0.0.1",
    }
    assert (await http(path))[0] == 200
    assert observations[-1] == (path, RELAY_PEER, "https", RELAY_PEER, None, None)
    assert (await http(path, headers=spoofed))[0] == 200
    assert observations[-1] == (path, RELAY_PEER, "https", RELAY_PEER, None, None)

    def direct(path, headers=None, method="GET", peer=SHARED_SOURCE, payload=None):
        conn = HTTPConnection("127.0.0.1", backend_port, timeout=5, source_address=(peer, 0))
        try:
            conn.request(method, path, body=payload, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    async def raw(*args, **kwargs):
        return await asyncio.get_running_loop().run_in_executor(requests, partial(direct, *args, **kwargs))

    # Direct non-loopback TCP cannot spoof proxy headers because Uvicorn only trusts 127.0.0.1.
    direct_spoofed = {**spoofed, "X-Forwarded-Proto": "https"}
    assert (await raw(path, headers=direct_spoofed))[0] == 200
    assert observations[-1][0] == path and observations[-1][1] == SHARED_SOURCE and observations[-1][2] == "http"
    tick = "/internal/dream/tick"
    tick_headers = {**direct_spoofed, "X-Internal-Dream-Token": os.environ["FLOPS_DREAM_INTERNAL_TOKEN"]}
    assert (await raw(tick, headers=tick_headers, method="POST"))[0] == 403
    status, body = await raw(tick, headers={"X-Internal-Dream-Token": tick_headers["X-Internal-Dream-Token"]},
                             method="POST", peer="127.0.0.1")
    assert status == 200 and json.loads(body)["note"] == "dream disabled"

    # Static assets and blocked internal/dev paths on relay.
    assert (await http("/"))[2] == b"relay harness static page"
    mjs_status, mjs_headers, mjs_body = await http("/worker.mjs")
    assert mjs_status == 200 and "javascript" in {k.lower(): v for k, v in mjs_headers.items()}["content-type"]
    assert b"export const ok" in mjs_body
    observations_before_blocked_paths = len(observations)
    for protected in ("/internal", "/internal/dream/tick", "/internal/account-writes/a/read",
                      "/api/%2e%2e/internal/dream/tick", "/_dev", "/_dev/browser-test/backend-wait"):
        assert (await http(protected))[0] == 404, protected
    assert len(observations) == observations_before_blocked_paths

    # Incremental SSE streaming through relay without Nginx buffering.
    def read_sse_first_chunk():
        conn = HTTPSConnection(RELAY, relay_port, timeout=5, context=trusted)
        with socket.create_connection(("127.0.0.1", relay_port), timeout=5, source_address=(RELAY_PEER, 0)) as tcp:
            conn.sock = trusted.wrap_socket(tcp, server_hostname=RELAY)
            conn.request("GET", SSE_PROBE, headers={"Host": RELAY, "Accept": "text/event-stream"})
            resp = conn.getresponse()
            assert resp.status == 200
            line = resp.readline()
            return conn, resp, line

    sse_conn, sse_resp, first_line = await asyncio.get_running_loop().run_in_executor(requests, read_sse_first_chunk)
    try:
        assert first_line == b"data: chunk-1\n", first_line
        sse_release.set()
        rest = await asyncio.get_running_loop().run_in_executor(requests, sse_resp.read)
        assert b"data: chunk-2\n" in rest, rest
    finally:
        sse_conn.close()

    # Auth, login, SRP, entitlements, and CORS/cookie isolation.
    login = json.dumps({"id": fixture_id, "password": password})
    assert (await http("/api/login", payload=json.dumps({"id": fixture_id, "password": "wrong"})))[0] == 400
    status, response_headers, body = await http("/api/login", payload=login)
    assert status == 200
    token = json.loads(body)["access_token"]
    cookie = next(v for k, v in response_headers.items() if k.lower() == "set-cookie").split(";", 1)[0]
    bearer = {"Authorization": f"Bearer {token}"}
    direct_status, _ = await raw(
        "/api/login", headers={**direct_spoofed, "Content-Type": "application/json"},
        method="POST", payload=login,
    )
    assert direct_status == 200
    assert (await raw(MEMBER_STATUS, headers={**direct_spoofed, **bearer}))[0] == 401
    assert (await raw("/api/me/entitlements", headers=bearer))[0] == 200

    try:
        async with connect(
            f"ws://127.0.0.1:{backend_port}{MEMBER_WS}", local_addr=(SHARED_SOURCE, 0),
            extra_headers=direct_spoofed, open_timeout=3,
        ):
            raise AssertionError("direct TCP gained relay WSS authority")
    except InvalidStatusCode as exc:
        assert exc.status_code == 403

    legacy_login_status, _, _ = await http(
        "/api/login", payload=login, port=legacy_port, name=LEGACY, context=plain,
    )
    assert legacy_login_status == 200
    assert (await http("/api/dad2026/pubkey", port=legacy_port, name=DAD, context=plain,
                       peer=SHARED_SOURCE))[0] == 200
    assert observations[-1][1] == SHARED_SOURCE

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
    status, headers, body = await http(MEMBER_STATUS, headers={**cross_headers, **bearer})
    assert status == 200 and json.loads(body) == {"eligible": True, "configured": True}
    cors_headers = {k.lower(): v for k, v in headers.items()}
    assert cors_headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in cors_headers
    assert observations[-1][-1] is None
    assert (await http(MEMBER_STATUS, headers=cross_headers))[0] == 401

    def ws(*, port=relay_port, name=RELAY, context=trusted, origin=None, path=MEMBER_WS, peer=RELAY_PEER):
        return connect(
            f"wss://{name}:{port}{path}", host="127.0.0.1", server_hostname=name,
            ssl=context, local_addr=(peer, 0),
            open_timeout=5, close_timeout=1, origin=origin,
        )

    def hello(credential, target=TARGET):
        return json.dumps({"type": "hello", "version": 1, "access_token": credential,
                           "host": target, "port": 443})

    # Member proxy WSS end-to-end data transfer, error codes, and entitlement revocation.
    async with ws() as connection:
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
        async with ws() as connection:
            await connection.send(hello(credential, target))
            assert json.loads(await connection.recv()) == {"type": "error", "code": code}

    set_tier(fixture_id, "none")
    status, _, body = await http(MEMBER_STATUS, headers=bearer)
    assert status == 200 and json.loads(body) == {"eligible": False, "configured": True}
    async with ws() as connection:
        await connection.send(hello(token))
        assert json.loads(await connection.recv()) == {"type": "error", "code": "membership_required"}
    set_tier(fixture_id, "shareholder")

    # Port relay WebSocket (/portfwd/v1/session) over relay: rejects browser Origin, accepts native.
    try:
        async with ws(path=PORTFWD_WS, origin=f"https://{RELAY}"):
            raise AssertionError("portfwd accepted browser Origin")
    except InvalidStatusCode as exc:
        assert exc.status_code == 403
    async with ws(path=PORTFWD_WS) as connection:
        await connection.send(json.dumps({"type": "hello", "v": 1, "access_token": "bad", "device_id": "dev-1"}))
        reply = json.loads(await connection.recv())
        assert reply["type"] == "hello_fail", reply

    async def handshake(**kwargs):
        try:
            async with ws(**kwargs):
                return 101
        except InvalidStatusCode as exc:
            return exc.status_code

    # Relay-wide rate limits (burst=20 for handshake, burst=32 for status) and
    # independent legacy buckets.
    assert await handshake(origin="https://elsewhere.invalid") == 403
    burst_ws = await asyncio.gather(*(handshake() for _ in range(28)))
    assert burst_ws.count(429) >= 3 and burst_ws.count(101) >= 1, burst_ws
    encoded_ws = await asyncio.gather(*(handshake(path="/api/ws/member-proxy/%76%31") for _ in range(5)))
    assert 429 in encoded_ws, encoded_ws
    assert await handshake(port=legacy_port, name=LEGACY, context=plain, peer=SHARED_SOURCE) == 101
    assert observations[-1][1] == SHARED_SOURCE

    burst_status = await asyncio.gather(*(http(MEMBER_STATUS, headers=bearer) for _ in range(42)))
    codes = [item[0] for item in burst_status]
    assert codes.count(429) >= 3 and codes.count(200) >= 1, codes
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
    from subsystems.port_relay_system.data import RedisDeviceAuthority
    from subsystems.port_relay_system.relay import RelayHub
    from subsystems.user_system import srp_helper

    backing = redis.Redis(unix_socket_path=sandbox.socket, db=7)
    server.app.state.redis_user = backing
    redis_clients.redis_client_user = backing
    server.app.state.port_relay_hub = RelayHub(RedisDeviceAuthority(backing))
    fixture_id, password = f"fixture-relay-{secrets.token_hex(10)}", secrets.token_hex(24)
    salt = srp_helper.generate_salt_hex()
    verifier = srp_helper.compute_verifier(fixture_id, srp_helper.derive_srp_password(password, salt), salt)
    profile = {
        "id": fixture_id, "password": password, "srp_salt": salt, "srp_verifier": verifier,
    }
    backing.set(f"user:{fixture_id}", json.dumps(profile))
    if getattr(server, "_profile_store", None) is not None:
        server._profile_store.upsert_user(profile, clear_password=False)
    backing.set(MAPPING_KEY, '{"shareholder":["member_proxy"],"founder":["member_proxy"]}')
    set_subscription_tier(fixture_id, "shareholder")
    observations = []
    sse_release = asyncio.Event()

    async def app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == SSE_PROBE:
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                    (b"x-accel-buffering", b"no"),
                ],
            })
            await send({"type": "http.response.body", "body": b"data: chunk-1\n\n", "more_body": True})
            await asyncio.wait_for(sse_release.wait(), timeout=5)
            await send({"type": "http.response.body", "body": b"data: chunk-2\n\n", "more_body": False})
            return
        headers = dict(scope["headers"])
        observations.append((
            scope["path"], scope["client"][0], scope["scheme"],
            headers.get(b"x-forwarded-for", b"").decode(),
            headers.get(b"forwarded") or None,
            bool(headers.get(b"cookie")) or None,
        ))
        if scope["client"][0] == RELAY_PEER:
            assert not headers.get(b"x-flops-relay-client-ip")
            assert not headers.get(b"x-flops-verified-client-ip")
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
            command = nginx_config(state, backend_port, relay_port, legacy_port, canonical_config, dad_config)
            subprocess.run([*command, "-t"], check=True)
            nginx = await asyncio.create_subprocess_exec(*command)
            uv = uvicorn.Server(uvicorn.Config(
                app, lifespan="off", access_log=False,
                proxy_headers=True, forwarded_allow_ips="127.0.0.1",
            ))
            serving = asyncio.create_task(uv.serve(sockets=[listeners[0]]))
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
                with ThreadPoolExecutor(max_workers=48) as requests:
                    await asyncio.wait_for(
                        verify(state, relay_port, legacy_port, observations, password,
                               fixture_id, requests, set_subscription_tier, backend_port, sse_release), 35,
                    )
            finally:
                uv.should_exit = True
                await serving
                if nginx.returncode is None:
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
    print("PASS: relay mTLS, source/loopback guards, Flops auth/SRP/entitlements, member bridge, portfwd, SSE, and rate limits")
