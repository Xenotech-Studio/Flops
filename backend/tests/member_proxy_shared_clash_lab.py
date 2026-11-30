"""Exercise real Clash CONNECT semantics in a disposable network namespace.

Pass the paths to a Clash binary and a public Country.mmdb. The lab loads only its own synthetic config.
No production listener, credentials, configuration, or DNS is used.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile

from member_proxy_wss_lab import TARGET, certificates

PROXIED = "93.184.216.35"
STALLED = "93.184.216.36"
REJECTED = "93.184.216.37"
PRIVATE = "127.0.0.2"


async def exercise(core: Path, state: Path) -> None:
    from agent.member_proxy_system.egress import allowed_ipv4

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(state / "leaf.pem", state / "leaf.key")
    client_tls = ssl.create_default_context(cafile=str(state / "ca.pem"))
    dials: list[str] = []
    destinations: list[str] = []
    rewrite = False
    release = asyncio.Event()

    async def endpoint(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            destinations.append(writer.get_extra_info("sockname")[0])
            writer.write(await reader.readexactly(1))
            await writer.drain()
        finally:
            writer.close()

    async def socks(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        outbound = None
        try:
            version, size = await reader.readexactly(2)
            assert version == 5 and 0 in await reader.readexactly(size)
            writer.write(b"\x05\x00")
            await writer.drain()
            version, command, _, address_type = await reader.readexactly(4)
            assert (version, command) == (5, 1)
            if address_type == 1:
                address = str(ipaddress.IPv4Address(await reader.readexactly(4)))
            else:
                assert address_type == 3
                size = (await reader.readexactly(1))[0]
                address = (await reader.readexactly(size)).decode("ascii")
            port = int.from_bytes(await reader.readexactly(2), "big")
            assert port == 443
            dials.append(address)
            if address == STALLED:
                await release.wait()
                return
            # Only lab endpoints are reachable. Deliberately simulate a final
            # dialer ignoring CONNECT's numeric destination for one case.
            destination = PRIVATE if rewrite else TARGET if address == "localhost" else address
            incoming, outbound = await asyncio.open_connection(destination, port)
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()

            async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
                while data := await source.read(16384):
                    sink.write(data)
                    await sink.drain()

            tasks = [asyncio.create_task(copy(reader, outbound)), asyncio.create_task(copy(incoming, writer))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if outbound is not None:
                outbound.close()
            writer.close()

    def request(authority: str, timeout: float = 2) -> None:
        with socket.create_connection(("127.0.0.1", 7890), timeout=timeout) as conn:
            conn.sendall(f"CONNECT {authority}:443 HTTP/1.1\r\nHost: {authority}:443\r\n\r\n".encode())
            header = bytearray()
            while not header.endswith(b"\r\n\r\n") and len(header) < 4096:
                byte = conn.recv(1)
                if not byte:
                    raise ConnectionError("fixture closed before CONNECT response")
                header.extend(byte)
            assert header.startswith(b"HTTP/1.1 200 ")
            with client_tls.wrap_socket(conn, server_hostname="localhost") as secure:
                secure.sendall(b"x")
                if secure.recv(1) != b"x":
                    raise ConnectionError("fixture closed before echo")

    async with (
        await asyncio.start_server(endpoint, [TARGET, PROXIED, STALLED, REJECTED, PRIVATE], 443, ssl=tls),
        await asyncio.start_server(socks, "127.0.0.1", 0) as socks_server,
    ):
        port = socks_server.sockets[0].getsockname()[1]
        (state / "config.yaml").write_text(json.dumps({
            "mixed-port": 7890, "bind-address": "127.0.0.1", "allow-lan": False,
            "mode": "rule", "log-level": "silent", "dns": {"enable": False},
            "proxies": [{"name": "lab-socks", "type": "socks5", "server": "127.0.0.1", "port": port}],
            "rules": [
                "DOMAIN,localhost,lab-socks",
                f"IP-CIDR,{PROXIED}/32,lab-socks,no-resolve",
                f"IP-CIDR,{STALLED}/32,lab-socks,no-resolve",
                f"IP-CIDR,{REJECTED}/32,REJECT,no-resolve",
                "MATCH,DIRECT",
            ],
        }))
        proc = await asyncio.create_subprocess_exec(
            str(core), "-d", str(state), "-f", str(state / "config.yaml"),
            stdout=None, stderr=None,
        )
        try:
            for _ in range(100):
                if proc.returncode is not None:
                    raise RuntimeError("fixture Clash could not start")
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", 7890)
                except ConnectionRefusedError:
                    await asyncio.sleep(.025)
                else:
                    writer.close()
                    break
            else:
                raise RuntimeError("fixture Clash listener did not start")
            await asyncio.to_thread(request, TARGET)
            assert destinations == [TARGET] and not dials
            await asyncio.to_thread(request, PROXIED)
            assert destinations[-1] == PROXIED and dials == [PROXIED]
            await asyncio.to_thread(request, "localhost")
            assert dials[-1] == "localhost" and destinations[-1] == TARGET

            before = list(destinations)
            try:
                await asyncio.to_thread(request, REJECTED, 1)
            except (TimeoutError, ConnectionError, ssl.SSLError):
                pass
            else:
                raise AssertionError("rejected target unexpectedly succeeded")
            assert destinations == before and REJECTED not in dials
            try:
                await asyncio.to_thread(request, STALLED, .25)
            except TimeoutError:
                pass
            else:
                raise AssertionError("stalled upstream unexpectedly succeeded")
            assert dials[-1] == STALLED and destinations == before
            assert not allowed_ipv4(ipaddress.IPv4Address(PRIVATE), ())
            assert allowed_ipv4(ipaddress.IPv4Address(PROXIED), ())
            rewrite = True
            await asyncio.to_thread(request, PROXIED)
            assert dials[-1] == PROXIED and destinations[-1] == PRIVATE
        finally:
            release.set()
            if proc.returncode is None:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 3)
    print("PASS: real 7890 distinguishes numeric DIRECT, numeric proxy, and domain proxy")
    print("PASS: REJECT and stalled proxy did not reach the target")
    print("CONFIRMED: a permissive final dialer can rewrite a validated numeric target to private")


def main() -> None:
    if len(sys.argv) == 3:
        binary = Path(sys.argv[1]).resolve(strict=True)
        os.execvp("unshare", [
            "unshare", "--user", "--map-root-user", "--net", sys.executable, __file__,
            str(binary), str(Path(sys.argv[2]).resolve(strict=True)), os.readlink("/proc/self/ns/net"),
        ])
    if (len(sys.argv) != 4 or os.readlink("/proc/self/ns/net") == sys.argv[3]
            or {name for _, name in socket.if_nameindex()} != {"lo"}):
        raise SystemExit("refusing to run outside a disposable loopback-only namespace")
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    for address in (TARGET, PROXIED, STALLED, REJECTED, PRIVATE):
        subprocess.run(["ip", "addr", "add", f"{address}/32", "dev", "lo"], check=True)
    with tempfile.TemporaryDirectory(prefix="flops-shared-clash-lab-") as directory:
        state = Path(directory)
        shutil.copyfile(sys.argv[2], state / "Country.mmdb")
        certificates(state)
        asyncio.run(exercise(Path(sys.argv[1]), state))


if __name__ == "__main__":
    main()
