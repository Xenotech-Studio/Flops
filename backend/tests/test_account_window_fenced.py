"""Real socket, Redis 6 and WAL coverage for the fenced maintenance transaction."""
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import socket
import sqlite3
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import pytest
from redis import Redis
from redis.exceptions import NoPermissionError

from scripts.account_window_fenced import Plan, execute
from scripts.account_window_named_snapshot import snapshot_sqlite

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("fault", [None, "active-client", "snapshot", "authority", "rollback", "rogue-listener", "named-client"])
def test_fenced_window(request, tmp_path, fault):
    redis_socket = request.config._flops_test_sandbox.start_extra_redis()

    def connect(db=0, **auth):
        return Redis(unix_socket_path=redis_socket, db=db, socket_timeout=2, **auth)

    default = connect()
    password = os.urandom(24).hex()
    default.acl_setuser("synthetic-admin", enabled=True, keys=["*"], commands=["+@all"], passwords=["+"+password])

    def named(db=0):
        return connect(db, username="synthetic-admin", password=password)

    admin, accounts, repos = named(), named(7), named(17)
    assert admin.info("server")["redis_version"].startswith("6.0.")
    token = "access_token:synthetic-window:current"
    accounts.set(token, "synthetic-session", px=180000)
    accounts.set("user:synthetic-window", "legacy")
    repos.sadd("synthetic-repos", "one")
    before = ttl_floor(accounts, token)
    unaffected = connect(6)
    unaffected.set("synthetic-unrelated", "private")

    def assert_fenced():
        for db in (7, 17):
            with connect(db) as default_target:
                with pytest.raises(NoPermissionError):
                    default_target.ping()
        assert unaffected.get("synthetic-unrelated") == b"private"
        assert repos.smembers("synthetic-repos") == {b"one"}
        assert abs(ttl_floor(accounts, token) - before) <= 2

    old_socket = connect(7) if fault == "active-client" else named(7) if fault == "named-client" else None
    if old_socket is not None:
        old_socket.ping()
    current = sqlite3.connect(tmp_path / "active.sqlite")
    assert current.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    current.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY)")
    current.execute("INSERT INTO accounts VALUES ('legacy')")
    current.commit()
    point = tmp_path / "point.sqlite"
    events = []
    owned = []
    ports = {}
    endpoints = {}
    services = ("Flops", "FlowDoc", "FlowDrive", "FlowTask", "GitDoc") if fault in {None, "authority"} else ("Flops",)
    with ExitStack() as held:
        for service in services:
            placeholder = held.enter_context(socket.socket())
            placeholder.bind(("127.0.0.1", 0))
            endpoints[service] = placeholder.getsockname()
    rogue = None
    if fault == "rogue-listener":
        rogue = socket.socket()
        rogue.bind(endpoints["Flops"])
        rogue.listen()
    opener = build_opener(ProxyHandler({}))
    (tmp_path / "app.py").write_text(
        "import os\nfrom fastapi import FastAPI\napp=FastAPI()\n"
        "@app.get('/health')\ndef health(): return {'mode':os.environ['FIXTURE_MODE']}\n"
    )

    def drain():
        accounts.close()
        repos.close()
        events.append("drain")

    def snapshot():
        assert_fenced()
        events.append("snapshot")
        if fault == "snapshot":
            raise RuntimeError("synthetic snapshot failure")
        snapshot_sqlite(tmp_path / "active.sqlite", point)
        with sqlite3.connect(point) as saved:
            assert saved.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert saved.execute("SELECT id FROM accounts").fetchall() == [("legacy",)]
        return point

    def publish(snapshot_file):
        assert snapshot_file == point
        assert_fenced()
        accounts.set("user:synthetic-window", "authority")
        current.execute("UPDATE accounts SET id='authority'")
        current.commit()

    def restore(snapshot_file):
        events.append("restore")
        assert_fenced()
        with sqlite3.connect(snapshot_file.as_uri() + "?mode=ro&immutable=1", uri=True) as saved:
            assert saved.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            saved.backup(current)
        accounts.set("user:synthetic-window", "legacy")

    def start(lease, mode):
        events.append(mode)
        assert_fenced()
        ports[mode] = []
        for service in services:
            port = lease.listeners[service].getsockname()[1]
            ports[mode].append(port)
            with socket.socket() as contender:
                contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with pytest.raises(OSError):
                    contender.bind(("127.0.0.1", port))
            lease.launch(
                service, [sys.executable, str(ROOT / "scripts/account_window_socket_worker.py"),
                          "app:app", "--app-dir", str(tmp_path)],
                env={**os.environ, "FIXTURE_MODE": mode},
            )
            owned.append(lease.children[service])

    def verify(mode):
        for port in ports[mode]:
            for _ in range(60):
                try:
                    with opener.open(f"http://127.0.0.1:{port}/health", timeout=.2) as response:
                        assert mode.encode() in response.read()
                    break
                except (TimeoutError, URLError):
                    time.sleep(.03)
            else:
                raise AssertionError("Worker never answered")
        if fault in {"authority", "rollback"} and mode == "authority":
            raise RuntimeError("synthetic authority verification failure")
        if fault == "rollback":
            raise RuntimeError("synthetic rollback verification failure")

    def reopen(mode):
        assert_fenced()
        events.append("reopen-" + mode)

    def recover_unclaimed():
        assert not point.exists()
        events.append("reopen-unclaimed")

    plan = Plan(drain, snapshot, publish, restore, start, verify, reopen, recover_unclaimed)
    lock = tmp_path / "writer.lock"
    lock.touch(mode=0o600)
    try:
        with lock.open("rb") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if fault == "rollback":
                with pytest.raises(RuntimeError, match="rollback verification"):
                    execute(plan, lock, owner.fileno(), admin, endpoints)
                assert_fenced()
                assert not any(event.startswith("reopen-") for event in events)
            else:
                result = execute(plan, lock, owner.fileno(), admin, endpoints)
                expected = {None: "authority", "active-client": "unclaimed-legacy",
                            "snapshot": "rolled-back", "authority": "rolled-back",
                            "rogue-listener": "unclaimed-legacy", "named-client": "unclaimed-legacy"}
                assert result == expected[fault]
                assert accounts.get("user:synthetic-window") == (b"authority" if fault is None else b"legacy")
                assert_fenced() if fault is None else assert_default_restored(connect)
                assert ("restore" in events) is (fault == "authority")
    finally:
        if rogue is not None:
            rogue.close()
        if old_socket is not None:
            old_socket.close()
        for process in owned:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=8)
        current.close()


def ttl_floor(redis, key):
    with redis.pipeline(transaction=True) as pipe:
        (seconds, micros), remaining = pipe.time().pttl(key).execute()
    assert remaining > 0
    return seconds * 1000 + micros // 1000 + remaining


def assert_default_restored(connect):
    for number in (7, 17):
        with connect(number) as client:
            assert client.ping()


def test_cli_checks_private_plan_and_lock(tmp_path, monkeypatch):
    import json

    from scripts.account_window_fenced import main

    tmp_path.chmod(0o700)
    lock = tmp_path / "writer.lock"
    credential = tmp_path / "redis.uri"
    plan = tmp_path / "plan.json"
    for filename in (lock, credential, plan):
        filename.touch(mode=0o600)
    credential.write_text("unix:///synthetic/unused?username=synthetic-maintenance")
    plan.write_text(json.dumps({
        "redis_maintenance_uri_file": str(credential),
        "verified_snapshot_path_file": str(tmp_path / "point.path"),
        "commands": {}, "timeouts": {},
        "listeners": {"Flops": ["127.0.0.1", 9994]},
        "launches": {"authority": {"Flops": ["/bin/true"]}, "legacy": {"Flops": ["/bin/true"]}},
    }))
    with lock.open("rb") as owner:
        monkeypatch.setattr(sys, "argv", [
            "fenced", str(plan), "--writer-lock", str(lock), "--lock-fd", str(owner.fileno()), "--check",
        ])
        with pytest.raises(RuntimeError, match="has not acquired"):
            main()
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
        credential.chmod(0o644)
        with pytest.raises(RuntimeError, match="private file"):
            main()
