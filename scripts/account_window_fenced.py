"""Account cutover transaction with kernel listener ownership and a Redis source fence.

The caller keeps its existing ingress gate, WIP and remote-pin checks. Snapshot,
projection import and reverse reconciliation are supplied by the deployment plan.
The plan starts both generations using the inherited listeners and named Redis.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import socket
import signal
import subprocess
import time

from scripts.account_window_admission import require_writer_lock

TARGET_DATABASES = frozenset({7, 17})
RESTRICTED_COMMANDS = (
    "-move", "-swapdb", "-migrate", "-restore-asking", "-acl", "-config",
    "+config|get", "-flushall", "-module", "-replicaof", "-slaveof",
    "-debug", "-shutdown",
)


class RedisSourceFence:
    def __init__(self, admin):
        self.admin = admin
        self.applied = False

    def verify_drained(self, *, include_named=False):
        if any(
            (include_named or client["user"] == "default") and int(client["db"]) in TARGET_DATABASES
            for client in self.admin.client_list()
        ):
            raise RuntimeError("DB7/DB17 has connections outside the current approved phase")

    def close(self):
        rule = self.admin.acl_getuser("default")
        if (
            not {"on", "nopass"}.issubset(rule["flags"])
            or rule["keys"] not in ([b"*"], ["*"])
            or rule["commands"]
            or rule["categories"] != ["+@all"]
        ):
            raise RuntimeError("Redis default ACL differs from the reviewed baseline")
        self.verify_drained(include_named=True)
        self.admin.execute_command(
            "ACL", "SETUSER", "default", "-select",
            *(f"+select|{db}" for db in range(32) if db not in TARGET_DATABASES),
            *RESTRICTED_COMMANDS,
        )
        self.applied = True
        self.verify_drained(include_named=True)

    def restore_legacy(self):
        if self.applied:
            self.admin.execute_command("ACL", "SETUSER", "default", "reset", "on", "nopass", "~*", "+@all")
            self.applied = False


class ListenerSet:
    def __init__(self):
        self.listeners: dict[str, socket.socket] = {}
        self.children: dict[str, subprocess.Popen] = {}

    def reserve(self, endpoints: Mapping[str, tuple[str, int]]):
        try:
            for service, endpoint in endpoints.items():
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self.listeners[service] = listener
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(endpoint)
                listener.listen(socket.SOMAXCONN)
        except BaseException:
            self.release()
            raise

    def launch(self, service: str, argv: Sequence[str], *, env=None, cwd=None, stdout=None):
        child = self.children.get(service)
        if child is not None and child.poll() is None:
            raise RuntimeError("An owned service process is still running")
        fd = self.listeners[service].fileno()
        self.children[service] = subprocess.Popen(
            [*argv, "--listener-fd", str(fd)], pass_fds=(fd,), start_new_session=True,
            env=env, cwd=cwd, stdout=stdout, stderr=stdout,
        )

    def stop(self, timeout: float):
        children = [child for child in self.children.values() if child.poll() is None]
        for child in children:
            child.terminate()
        deadline = time.monotonic() + timeout
        for child in children:
            child.wait(timeout=max(0, deadline - time.monotonic()))

    def release(self):
        for listener in self.listeners.values():
            listener.close()
        self.listeners.clear()


@dataclass(frozen=True)
class Plan:
    freeze_and_drain: Callable[[], None]
    take_verified_snapshot: Callable[[], Path]
    publish_authority: Callable[[Path], None]
    restore_projection: Callable[[Path], None]
    start: Callable[[ListenerSet, str], None]
    verify: Callable[[str], None]
    reopen: Callable[[str], None]
    recover_unclaimed: Callable[[], None]


def execute(
    plan: Plan, writer_lock: Path, inherited_fd: int, admin,
    endpoints: Mapping[str, tuple[str, int]], *, shutdown_timeout: float = 30,
) -> str:
    """Return a verified outcome. Exceptions during recovery keep ingress closed."""
    require_writer_lock(writer_lock, inherited_fd)
    lease = ListenerSet()
    fence = RedisSourceFence(admin)
    point = None
    claimed = False
    projection_may_have_changed = False
    try:
        try:
            plan.freeze_and_drain()
            fence.close()
            lease.reserve(endpoints)
            claimed = True
            fence.verify_drained()
            point = plan.take_verified_snapshot()
            projection_may_have_changed = True
            plan.publish_authority(point)
            plan.start(lease, "authority")
            plan.verify("authority")
            fence.verify_drained()
            plan.reopen("authority")
            return "authority"
        except (Exception, KeyboardInterrupt):
            if not claimed:
                # No account writes or snapshots ran. The callback must verify
                # existing legacy listeners and never launch over surviving owners.
                fence.restore_legacy()
                plan.recover_unclaimed()
                return "unclaimed-legacy"
            lease.stop(shutdown_timeout)
            if projection_may_have_changed:
                assert point is not None
                plan.restore_projection(point)
            plan.start(lease, "legacy")
            plan.verify("legacy")
            fence.verify_drained()
            # The default role remains fenced while legacy startup is executing.
            # Reopen restores public admission only after verifying named legacy.
            plan.reopen("legacy")
            fence.restore_legacy()
            return "rolled-back"
    finally:
        # Healthy children retain their inherited listeners after handoff.
        lease.release()


def main() -> None:
    """Execute an approved, local phase plan with no credentials in argv."""
    import argparse
    import json
    import stat

    from redis import Redis
    from redis.connection import parse_url

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--writer-lock", type=Path, required=True)
    parser.add_argument("--lock-fd", type=int, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    require_writer_lock(args.writer_lock, args.lock_fd)
    directory = args.plan.parent.stat()
    if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise RuntimeError("Phase plan requires a private directory")
    info = args.plan.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError("Phase plan must be a private file owned by the coordinator")
    config = json.loads(args.plan.read_text())
    credential = Path(config["redis_maintenance_uri_file"])
    info = credential.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError("Maintenance Redis URI must be provided by a private file")
    uri = credential.read_text().strip()
    try:
        options = parse_url(uri)
    except (TypeError, ValueError):
        raise RuntimeError("Invalid maintenance Redis URI") from None
    if not options.get("username") or options["username"] == "default":
        raise RuntimeError("A named Redis maintenance identity is required")
    commands = config["commands"]
    point_file = Path(config["verified_snapshot_path_file"])
    if point_file.exists():
        raise RuntimeError("This run already has a snapshot marker")
    cwd = args.plan.parent

    def run(name, *extra):
        env = {
            **os.environ,
            "ACCOUNT_WINDOW_WRITER_LOCK": str(args.writer_lock.resolve()),
            "ACCOUNT_WINDOW_LOCK_FD": str(args.lock_fd),
            "ACCOUNT_WINDOW_BROKER_PID": str(os.getpid()),
        }
        subprocess.run([*commands[name], *extra], cwd=cwd, check=True,
                       timeout=config["timeouts"][name], pass_fds=(args.lock_fd,), env=env)

    def snapshot():
        run("snapshot")
        point = Path(point_file.read_text().strip()).resolve(strict=True)
        info = point.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise RuntimeError("Snapshot hook did not return a verified private directory")
        return point

    def start(lease, mode):
        for service, argv in config["launches"][mode].items():
            log = cwd / (service + "-" + mode + ".log")
            with log.open("ab") as stream:
                lease.launch(service, argv, cwd=cwd, stdout=stream)

    plan = Plan(
        lambda: run("freeze_and_drain"), snapshot,
        lambda point: run("publish_authority", str(point)),
        lambda point: run("restore_projection", str(point)),
        start, lambda mode: run("verify", mode), lambda mode: run("reopen", mode),
        lambda: run("recover_unclaimed"),
    )
    endpoints = {service: (address, port) for service, (address, port) in config["listeners"].items()}
    if any(config["launches"][mode].keys() != endpoints.keys() for mode in ("authority", "legacy")):
        raise RuntimeError("Every reserved listener requires both launch modes")
    if args.check:
        return
    os.umask(0o077)
    def interrupted(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        with Redis.from_url(uri, socket_timeout=5) as admin:
            print(execute(plan, args.writer_lock, args.lock_fd, admin, endpoints), flush=True)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    main()
