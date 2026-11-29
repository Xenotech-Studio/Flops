"""Build a guarded Flops process for either direction of an account cutover."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from collections.abc import Mapping

RUNTIME_FILES = (
    "server.py",
    "backend/infra/maintenance_gate.py",
    "backend/agent/tools/executor_reconcile.py",
)


def guarded_environment(
    current: Mapping[str, str], *, mode: str, gate: Path, release_marker: Path
) -> dict[str, str]:
    if mode not in {"authority", "legacy"}:
        raise ValueError("Invalid account mode")
    if gate.parent != release_marker.parent or gate == release_marker or not gate.is_absolute():
        raise ValueError("Guard files require separate names in one absolute directory")
    directory = gate.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise ValueError("Guard directory must be private and owned by the service user")
    marker = gate.lstat()
    if not stat.S_ISREG(marker.st_mode) or marker.st_uid != os.getuid() or stat.S_IMODE(marker.st_mode) != 0o600:
        raise ValueError("Admission must already be closed by a private regular marker")
    if release_marker.exists() or release_marker.is_symlink():
        raise ValueError("Use a fresh reconciliation release marker for each launch")

    env = dict(current)
    inline_url = env.get("FLOPS_USER_REDIS_URL")
    url_file = env.get("FLOPS_USER_REDIS_URL_FILE")
    if bool(inline_url) == bool(url_file):
        raise ValueError("Configure exactly one approved named Redis source")
    env.update(
        FLOPS_ACCOUNT_MAINTENANCE_FILE=str(gate),
        FLOPS_EXECUTOR_RECONCILE_RELEASE_FILE=str(release_marker),
        FLOPS_SQLITE_ACCOUNTS="1" if mode == "authority" else "0",
    )
    if mode == "legacy":
        env.pop("FLOPS_ACCOUNT_PEERS", None)
    elif not env.get("FLOPS_ACCOUNT_PEERS"):
        raise ValueError("Authority launch requires the approved peer configuration")
    return env



def verify_named_connection(env: Mapping[str, str]) -> None:
    from redis.connection import parse_url

    filename = env.get("FLOPS_USER_REDIS_URL_FILE")
    if filename:
        path = Path(filename)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("Redis credential file must be a private regular file")
            uri = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError("Redis credential file is unavailable") from None
    else:
        uri = env.get("FLOPS_USER_REDIS_URL", "")
    try:
        options = parse_url(uri)
    except (ValueError, TypeError):
        raise ValueError("Invalid Redis account connection configuration") from None
    if not options.get("username") or options["username"] == "default" or options.get("db") != 7:
        raise ValueError("Flops account storage requires a named Redis identity in DB7")

def verify_runtime(source: Path, runtime: Path, revision: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("A full approved Git revision is required")
    head = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if head != revision:
        raise ValueError("Approved source revision differs from the launch pin")
    for name in RUNTIME_FILES:
        path = runtime / name
        expected = subprocess.check_output(["git", "-C", str(source), "show", f"{revision}:{name}"])
        if path.is_symlink() or path.read_bytes() != expected:
            raise ValueError(f"Staged runtime differs in guarded component {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--working-directory", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--mode", choices=("authority", "legacy"), required=True)
    parser.add_argument("--gate", type=Path, required=True)
    parser.add_argument("--release-marker", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--listener-fd", type=int)
    args = parser.parse_args()
    runtime = args.runtime.resolve(strict=True)
    verify_runtime(args.source, runtime, args.revision)
    env = guarded_environment(os.environ, mode=args.mode, gate=args.gate, release_marker=args.release_marker)
    verify_named_connection(env)
    if args.check:
        return
    env["PYTHONPATH"] = str(runtime / "backend")
    os.chdir(args.working_directory or runtime)
    if args.listener_fd is not None:
        worker = Path(__file__).with_name("account_window_socket_worker.py").resolve()
        os.set_inheritable(args.listener_fd, True)
        os.execve(sys.executable, [
            sys.executable, str(worker), "server:app", "--app-dir", str(runtime),
            "--listener-fd", str(args.listener_fd),
        ], env)
    os.execve(sys.executable, [
        sys.executable, "-m", "uvicorn", "server:app", "--app-dir", str(runtime),
        "--host", args.host, "--port", str(args.port),
    ], env)


if __name__ == "__main__":
    main()
