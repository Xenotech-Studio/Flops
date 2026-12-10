"""Validate final-dialer nftables policy using real sockets in a private namespace."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile

from member_proxy_wss_lab import REPO, TARGET, certificates

OTHER_PUBLIC = "93.184.216.35"
UNAPPROVED = "93.184.216.36"
METADATA = "169.254.169.254"
LAN = "192.168.42.5"
POLICY = REPO / "backend/agent/member_proxy_system/deploy/member-proxy-egress.nft"
TABLE = "flops_member_egress"
ADDRESSES = (TARGET, OTHER_PUBLIC, UNAPPROVED, METADATA, LAN)


def nft(*args: str, rules: str | None = None) -> str:
    return subprocess.run(["nft", *args], input=rules, text=True, check=True, stdout=subprocess.PIPE).stdout


def packet_count(output: str) -> int:
    entries = json.loads(output)["nftables"]
    return next(entry["counter"]["packets"] for entry in entries if "counter" in entry)


def counter(name: str) -> int:
    return packet_count(nft("-j", "list", "counter", "inet", TABLE, name))


def target_syns(peer_pid: int) -> int:
    return packet_count(subprocess.check_output([
        "nsenter", f"--net=/proc/{peer_pid}/ns/net",
        "nft", "-j", "list", "counter", "inet", "fixture_observe", "syns",
    ], text=True))


def connect_request(proxy: socket.socket, address: str) -> bytes:
    proxy.sendall(f"CONNECT {address}:443 HTTP/1.1\r\nHost: {address}:443\r\n\r\n".encode())
    header = bytearray()
    while not header.endswith(b"\r\n\r\n"):
        byte = proxy.recv(1)
        if not byte:
            raise RuntimeError("bridge closed before returning a CONNECT response")
        header.extend(byte)
    return bytes(header)


def call_bridge(path: Path, ctx: ssl.SSLContext, payload: bytes = b"synthetic") -> bytes:
    with socket.socket(socket.AF_UNIX) as proxy:
        proxy.settimeout(3)
        proxy.connect(str(path))
        assert connect_request(proxy, TARGET).startswith(b"HTTP/1.1 200 ")
        with ctx.wrap_socket(proxy, server_hostname=TARGET) as tls:
            tls.sendall(payload)
            return tls.recv(1024)


def request_private_redirect(path: Path) -> bytes:
    with socket.socket(socket.AF_UNIX) as proxy:
        proxy.settimeout(3)
        proxy.connect(str(path))
        return connect_request(proxy, METADATA)


def ip(*args: str) -> None:
    subprocess.run(["ip", *args], check=True)


async def serve_targets(state: Path, control: socket.socket) -> None:
    loop = asyncio.get_running_loop()
    control.setblocking(False)
    await loop.sock_sendall(control, b"R")
    if await loop.sock_recv(control, 1) != b"G":
        return
    ip("link", "set", "lo", "up")
    ip("address", "add", "198.18.0.2/30", "dev", "labtarget")
    ip("link", "set", "labtarget", "up")
    for address in ADDRESSES:
        ip("address", "add", f"{address}/32", "dev", "lo")
    nft("-f", "-", rules="""
table inet fixture_observe {
    counter syns {}
    chain input {
        type filter hook input priority 0;
        iifname "labtarget" tcp flags & (syn | ack) == syn counter name syns
    }
}
""")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(state / "leaf.pem", state / "leaf.key")

    async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        address = writer.get_extra_info("sockname")[0]
        try:
            payload = await reader.read(64)
            if payload == b"redirect":
                writer.write(f"HTTP/1.1 302 Found\r\nLocation: https://{METADATA}/probe\r\n"
                             "Content-Length: 0\r\n\r\n".encode())
                await writer.drain()
            elif payload == b"synthetic":
                with (state / "hits").open("a") as stream:
                    stream.write(address + "\n")
                writer.write(address.encode())
                await writer.drain()
        finally:
            writer.close()

    async with (
        await asyncio.start_server(target, TARGET, 443, ssl=ctx),
        await asyncio.start_server(target, OTHER_PUBLIC, 443, ssl=ctx),
        await asyncio.start_server(target, UNAPPROVED, 443, ssl=ctx),
        await asyncio.start_server(target, METADATA, 443, ssl=ctx),
        await asyncio.start_server(target, LAN, 443, ssl=ctx),
        await asyncio.start_server(target, TARGET, 8443, ssl=ctx),
    ):
        await loop.sock_sendall(control, b"R")
        await loop.sock_recv(control, 1)


def setup_link(peer_pid: int) -> None:
    ip("link", "add", "labdial", "type", "veth", "peer", "name", "labtarget")
    ip("link", "set", "labtarget", "netns", str(peer_pid))
    ip("address", "add", "198.18.0.1/30", "dev", "labdial")
    ip("link", "set", "labdial", "up")
    for address in ADDRESSES:
        ip("route", "add", f"{address}/32", "via", "198.18.0.2", "dev", "labdial")


async def check(state: Path, peer_pid: int) -> None:
    from agent.member_proxy_system.bridge import Bridge

    def set_rewrite(destination: str) -> None:
        nft("-f", "-", rules=f"""
flush chain ip fixture_rewrite output
add rule ip fixture_rewrite output ip daddr {TARGET} tcp dport 443 dnat to {destination}
""")

    async def blocked(address: str, port: int, named_counter: str) -> None:
        before = counter(named_counter)
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), 0.6)
        except (OSError, asyncio.TimeoutError):
            pass
        else:
            writer.close()
            raise AssertionError(f"kernel permitted blocked case {named_counter}")
        assert counter(named_counter) > before, named_counter

    client_ctx = ssl.create_default_context(cafile=str(state / "ca.pem"))
    path = state / "egress.sock"
    async with await asyncio.start_unix_server(Bridge(()).handle, path=path, limit=1024):
        assert await asyncio.to_thread(call_bridge, path, client_ctx) == TARGET.encode()

        nft("-f", "-", rules="table ip fixture_rewrite { chain output { type nat hook output priority -100; }; }")
        set_rewrite(OTHER_PUBLIC)
        # A socket peer check and a valid TLS cert can still succeed after local DNAT.
        assert await asyncio.to_thread(call_bridge, path, client_ctx) == OTHER_PUBLIC.encode()
        nft("flush", "chain", "ip", "fixture_rewrite", "output")

        nft("-f", str(POLICY))
        syns = target_syns(peer_pid)
        await blocked(TARGET, 443, "denied_other")
        assert target_syns(peer_pid) == syns
        nft("-f", "-", rules=f"add element inet {TABLE} approved_pairs "
            f"{{ {TARGET} . {TARGET}, {OTHER_PUBLIC} . {OTHER_PUBLIC} }}")
        assert await asyncio.to_thread(call_bridge, path, client_ctx) == TARGET.encode()
        assert counter("approved_connect") > 0
        syns_after_allowed = target_syns(peer_pid)
        assert syns_after_allowed > syns
        await blocked(METADATA, 443, "denied_network")
        await blocked(LAN, 443, "denied_network")
        await blocked(UNAPPROVED, 443, "denied_other")
        await blocked(TARGET, 8443, "denied_other")
        await blocked("::1", 443, "denied_network")
        ip("link", "set", "lo", "up")
        ip("address", "add", f"{TARGET}/32", "dev", "lo")
        try:
            async with await asyncio.start_server(
                lambda reader, writer: writer.close(), TARGET, 443,
            ):
                await blocked(TARGET, 443, "denied_network")
        finally:
            ip("address", "del", f"{TARGET}/32", "dev", "lo")
        assert target_syns(peer_pid) == syns_after_allowed
        for destination in (OTHER_PUBLIC, METADATA):
            set_rewrite(destination)
            await blocked(TARGET, 443, "denied_rewrite")
        nft("flush", "chain", "ip", "fixture_rewrite", "output")
        nft("-f", "-", rules=f"""
table ip fixture_mangle {{
    chain output {{
        type route hook output priority -150;
        ip daddr {TARGET} tcp dport 443 ip daddr set {OTHER_PUBLIC}
    }}
}}
""")
        await blocked(TARGET, 443, "denied_other")
        assert (state / "hits").read_text().splitlines() == [TARGET, OTHER_PUBLIC, TARGET]
        assert target_syns(peer_pid) == syns_after_allowed
        nft("flush", "chain", "ip", "fixture_mangle", "output")
        redirect = await asyncio.to_thread(call_bridge, path, client_ctx, b"redirect")
        assert redirect.startswith(b"HTTP/1.1 302 ") and f"https://{METADATA}/".encode() in redirect
        after_redirect = target_syns(peer_pid)
        assert after_redirect == syns_after_allowed + 1
        assert (await asyncio.to_thread(request_private_redirect, path)).startswith(b"HTTP/1.1 403 ")
        assert target_syns(peer_pid) == after_redirect
    print("PASS: real TLS over veth; denied cases and private redirect sent no SYN to the target namespace")
    print(json.dumps({name: counter(name) for name in (
        "approved_connect", "denied_rewrite", "denied_network", "denied_other",
    )}, sort_keys=True))


def main() -> None:
    namespace = os.readlink("/proc/self/ns/net")
    if len(sys.argv) == 1:
        subprocess.run(["unshare", "--user", "--map-root-user", "--net", sys.executable, __file__, namespace],
                       check=True)
        return
    expected = sys.argv[-1]
    if namespace == expected or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("refusing firewall operations outside a disposable loopback-only namespace")
    if len(sys.argv) == 5 and sys.argv[1] == "--target":
        with socket.socket(fileno=int(sys.argv[3])) as control:
            asyncio.run(serve_targets(Path(sys.argv[2]), control))
        return
    if len(sys.argv) != 2:
        raise SystemExit("invalid fixture mode")

    ip("link", "set", "lo", "up")
    with tempfile.TemporaryDirectory(prefix="flops-member-acl.") as directory:
        state = Path(directory)
        certificates(state)
        parent, child = socket.socketpair()
        with parent, child:
            parent.settimeout(5)
            process = subprocess.Popen(
                ["unshare", "--net", sys.executable, __file__, "--target", directory, str(child.fileno()), namespace],
                pass_fds=[child.fileno()],
            )
            child.close()
            try:
                assert parent.recv(1) == b"R"
                setup_link(process.pid)
                parent.sendall(b"G")
                assert parent.recv(1) == b"R"
                asyncio.run(asyncio.wait_for(check(state, process.pid), 20))
            finally:
                parent.close()
                assert process.wait(timeout=5) == 0


if __name__ == "__main__":
    main()
