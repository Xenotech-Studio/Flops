"""Serve the approved ASGI app on a listener inherited from the account window."""
import argparse
import socket
import sys
from pathlib import Path

import uvicorn


def run(app: str, fd: int, app_dir: Path) -> None:
    sys.path.insert(0, str(app_dir))
    with socket.socket(fileno=fd) as listener:
        if not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            raise RuntimeError("Inherited descriptor is not a listening socket")
        uvicorn.Server(uvicorn.Config(app, loop="asyncio")).run(sockets=[listener])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app")
    parser.add_argument("--app-dir", type=Path, required=True)
    parser.add_argument("--listener-fd", type=int, required=True)
    args = parser.parse_args()
    run(args.app, args.listener_fd, args.app_dir)
