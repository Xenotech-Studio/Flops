"""Operate the Flops admission marker under the existing account writer lock."""
from __future__ import annotations

import argparse
import fcntl
import os
from pathlib import Path
import stat
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener


def require_writer_lock(lock: Path, inherited_fd: int) -> None:
    open_lock = os.fstat(inherited_fd)
    configured_lock = lock.lstat()
    if not stat.S_ISREG(configured_lock.st_mode) or not os.path.samestat(open_lock, configured_lock):
        raise RuntimeError("Inherited writer lock differs from the configured lock")
    if configured_lock.st_uid != os.getuid() or stat.S_IMODE(configured_lock.st_mode) != 0o600:
        raise RuntimeError("Writer lock must be a private file owned by the coordinator")
    # Check ownership before taking any lock. An independent fd must contend,
    # while applying LOCK_EX to the inherited description must succeed.
    with lock.open("rb") as observer:
        try:
            fcntl.flock(observer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise RuntimeError("Coordinator has not acquired the writer lock")
    fcntl.flock(inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def direct_status(port: int, path: str) -> int:
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{path}", timeout=3) as response:
            return response.status
    except HTTPError as error:
        return error.code


def close_admission(marker: Path, port: int) -> None:
    fd = os.open(marker, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    try:
        if direct_status(port, "/openapi.json") != 200 or direct_status(port, "/api/server-info") != 503:
            raise RuntimeError("Direct Flops listener did not confirm closed admission")
    except BaseException:
        # No service has been stopped or account written at this step.
        marker.unlink()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--marker", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--lock-fd", type=int, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("action", choices=("close", "reopen"))
    args = parser.parse_args()
    require_writer_lock(args.lock, args.lock_fd)
    directory = args.marker.parent.lstat()
    if (
        not args.marker.is_absolute()
        or not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != os.getuid()
        or stat.S_IMODE(directory.st_mode) != 0o700
    ):
        raise RuntimeError("Admission marker requires an absolute private directory")
    if args.action == "close":
        close_admission(args.marker, args.port)
    else:
        if direct_status(args.port, "/openapi.json") != 200 or direct_status(args.port, "/api/server-info") != 503:
            raise RuntimeError("Refusing to reopen admission on an unverified process")
        marker = args.marker.lstat()
        if not stat.S_ISREG(marker.st_mode) or marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o600:
            raise RuntimeError("Admission marker changed")
        args.marker.unlink()


if __name__ == "__main__":
    main()
