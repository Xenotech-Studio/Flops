"""Capture a frozen SQLite WAL and named Redis sources with the reviewed restore tools."""
from __future__ import annotations

import argparse
from contextlib import closing, redirect_stdout
import json
import os
from pathlib import Path
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile

from redis import Redis
from redis.connection import parse_url

from scripts.account_window_admission import require_writer_lock


def snapshot_sqlite(source: Path, target: Path) -> None:
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as live:
        live.execute("PRAGMA query_only=ON")
        live.execute("BEGIN")
        live.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        with closing(sqlite3.connect(target)) as saved:
            live.backup(saved)
            saved.execute("PRAGMA journal_mode=DELETE")
    with target.open("rb") as saved:
        os.fsync(saved.fileno())
    with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as read_only:
        if read_only.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite snapshot cannot be restored")


def safe_uri(filename: Path) -> str:
    info = filename.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError("Snapshot Redis URI must be in a private regular file")
    uri = filename.read_text().strip()
    try:
        options = parse_url(uri)
    except (TypeError, ValueError):
        raise RuntimeError("Invalid snapshot Redis source") from None
    if not options.get("username") or options["username"] == "default" or options.get("db", 0) != 0:
        raise RuntimeError("Snapshot source must be a named connection without a target DB override")
    return uri


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-sqlite", type=Path, required=True)
    parser.add_argument("--named-redis-uri-file", type=Path, required=True)
    parser.add_argument("--redis-restore-tool", type=Path, required=True)
    parser.add_argument("--catalog-verifier", type=Path, required=True)
    parser.add_argument("--point-file", type=Path, required=True)
    args = parser.parse_args()
    require_writer_lock(Path(os.environ["ACCOUNT_WINDOW_WRITER_LOCK"]), int(os.environ["ACCOUNT_WINDOW_LOCK_FD"]))
    os.umask(0o077)
    parent = args.point_file.parent
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError("Snapshot directory must be private")
    point = Path(tempfile.mkdtemp(prefix="common-point.", dir=parent))
    uri = safe_uri(args.named_redis_uri_file)
    reviewed = runpy.run_path(str(args.redis_restore_tool))
    for db in (7, 17):
        with Redis.from_url(uri, db=db, socket_timeout=10) as source:
            rows = reviewed["capture"](source, db)
        with (point / f"redis-db{db}.json").open("x") as archive:
            json.dump(rows, archive, separators=(",", ":"))
            archive.flush()
            os.fsync(archive.fileno())
    snapshot_sqlite(args.source_sqlite, point / "flops-preflight.sqlite")
    (point / "sqlite-restore.log").write_text("SQLite WAL immutable integrity check passed\n")
    with (point / "redis-restore.log").open("x") as log:
        with redirect_stdout(log):
            reviewed["verify"](point)
    local_verifier = point / "verify-snapshot-catalog.py"
    local_verifier.write_bytes(args.catalog_verifier.read_bytes())
    with (point / "catalog-verification.log").open("x") as log:
        subprocess.run([sys.executable, str(local_verifier)], stdout=log, check=True)
    fd = os.open(point, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    with args.point_file.open("x") as verified:
        verified.write(str(point) + "\n")
        verified.flush()
        os.fsync(verified.fileno())
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
