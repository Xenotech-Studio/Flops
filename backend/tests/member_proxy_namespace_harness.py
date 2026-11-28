"""Exercise the real numeric CONNECT socket in a disposable Linux namespace.

Run from the repository root using the test venv's Python. The outer process
creates a private user and network namespace with no route to the host/network.
"""
from __future__ import annotations

import asyncio
import os
import socket
from pathlib import Path
import subprocess
import sys
import tempfile

_TARGET = "93.184.216.34"


async def check() -> None:
    from agent.member_proxy_system.bridge import Bridge
    from agent.member_proxy_system.egress import Egress

    addresses = []

    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        addresses.append(writer.get_extra_info("sockname"))
        payload = await reader.read(32)
        writer.write(payload)
        await writer.drain()
        writer.close()

    with tempfile.TemporaryDirectory(prefix="flops-proxy-ns-") as directory:
        path = str(Path(directory) / "bridge.sock")
        bridge = Bridge(())
        async with (
            await asyncio.start_server(echo, _TARGET, 443),
            await asyncio.start_server(echo, "127.0.0.1", 443),
            await asyncio.start_unix_server(bridge.handle, path=path, limit=1024),
        ):
            egress = Egress("", 0, (), path)
            reader, writer = await egress.connect(_TARGET)
            writer.write(b"synthetic")
            await writer.drain()
            assert await reader.readexactly(9) == b"synthetic"
            writer.close()
            await writer.wait_closed()

            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n")
            await writer.drain()
            assert await reader.readline() == b"HTTP/1.1 403 Forbidden\r\n"
            writer.close()
            await writer.wait_closed()
            assert addresses == [(_TARGET, 443)]


def main() -> None:
    namespace = os.readlink("/proc/self/ns/net")
    if len(sys.argv) == 1:
        subprocess.run(
            ["unshare", "--user", "--map-root-user", "--net", sys.executable, __file__, namespace], check=True,
        )
        return
    if len(sys.argv) != 2 or namespace == sys.argv[1]:
        raise RuntimeError("refusing to change interfaces outside the disposable test namespace")
    interfaces = {name for _, name in socket.if_nameindex()}
    if interfaces != {"lo"}:
        raise RuntimeError("expected a new namespace containing only loopback")
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    subprocess.run(["ip", "address", "add", f"{_TARGET}/32", "dev", "lo"], check=True)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    asyncio.run(asyncio.wait_for(check(), timeout=10))
    print("PASS: numeric CONNECT echo reached only the synthetic target in the private namespace")


if __name__ == "__main__":
    main()
