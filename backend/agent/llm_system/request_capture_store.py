"""Bounded independent diagnostic archive; never writes the product database.

Existing ciphertext remains readable. Only owners with explicit plaintext consent
use plaintext storage, and a live per-conversation capture control is still required.
"""
from __future__ import annotations

import json
import base64
from contextlib import contextmanager, closing
import os
from pathlib import Path
import sqlite3
import stat
from threading import Lock
import time
from typing import Any, Generator
from urllib.parse import quote
import uuid

from infra.paths import DATA_DIR

SCHEMA_VERSION = 3
ENCRYPTED_ENCODING = "aes256gcm-kconv-v1"
AGENT_ENCODING = "aes256gcm-agent-run-v1"
PLAINTEXT_ENCODING = "plaintext-http-v1"
# Explicit consent for this diagnostic feature, not permission to enable scopes.
# Keep other owners' existing encrypted persistence unchanged.
PLAINTEXT_CAPTURE_OWNERS = frozenset({"steven", "zyt"})
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_DISK_BYTES = 2 * MAX_ARCHIVE_BYTES


def archive_path() -> Path:
    return DATA_DIR / "llm-request-capture" / "requests.sqlite3"


def capture_encoding(user: str) -> str:
    return PLAINTEXT_ENCODING if user in PLAINTEXT_CAPTURE_OWNERS else ENCRYPTED_ENCODING


def user_wrapped_key_envelope(value: Any) -> str | None:
    """Existing base64 AES-GCM(K_conv, K_user), never a transport wire/key."""
    if not isinstance(value, str) or len(value) != 80:
        return None
    try:
        return value if len(base64.b64decode(value, validate=True)) == 60 else None
    except ValueError:
        return None


class CaptureStore:
    def __init__(self, path: Path | None = None):
        self.path = path if path is not None else archive_path()

    def _private(self, *, create: bool = False) -> os.stat_result:
        if create:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = self.path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError("capture directory must be owned by this user with mode 0700")
        if create:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("capture database must be an owned private regular file")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                try:
                    item = sidecar.lstat()
                except FileNotFoundError:
                    continue  # Last SQLite connection may remove WAL/SHM concurrently.
                if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or item.st_uid != os.getuid() or item.st_mode & 0o077:
                    raise ValueError("unsafe capture SQLite sidecar")
        return info

    @contextmanager
    def connect(self, *, write: bool = False, timeout: float | None = None) -> Generator[sqlite3.Connection, None, None]:
        self._private()
        uri = "file:" + quote(str(self.path.resolve()), safe="/") + ("?mode=rw" if write else "?mode=ro")
        conn = sqlite3.connect(uri, uri=True, timeout=timeout if timeout is not None else (0.025 if write else 0.005))
        conn.row_factory = sqlite3.Row
        if not write:
            conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA user_version").fetchone()[0] not in (1, 2, SCHEMA_VERSION):
            conn.close()
            raise ValueError("unsupported capture schema version")
        if write:
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA wal_autocheckpoint=64")
            conn.execute(f"PRAGMA max_page_count={MAX_ARCHIVE_BYTES // 4096}")
        try:
            if write:
                self._migrate(conn)
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            CaptureStore._migrate_locked(conn)

    @staticmethod
    def _migrate_locked(conn: sqlite3.Connection) -> None:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version not in (1, 2):
            raise ValueError("unsupported capture schema version")
        # Additive and atomic: do not rewrite old ciphertext, controls or AAD.
        if version == 1:
            conn.execute(f"ALTER TABLE attempts ADD COLUMN encoding TEXT NOT NULL DEFAULT '{ENCRYPTED_ENCODING}'")
            conn.execute("ALTER TABLE attempts ADD COLUMN payload_plaintext BLOB")
            conn.execute("ALTER TABLE attempts ADD COLUMN context_plaintext BLOB")
            conn.execute("ALTER TABLE attempts ADD COLUMN body_sha256 TEXT")
            conn.execute("ALTER TABLE attempts ADD COLUMN stored_bytes INTEGER")
            conn.execute("ALTER TABLE controls ADD COLUMN skip_counts_json TEXT NOT NULL DEFAULT '{}'")
        conn.execute("ALTER TABLE attempts ADD COLUMN agent_scope TEXT")
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def initialize(self) -> None:
        self._private(create=True)
        uri = "file:" + quote(str(self.path.resolve()), safe="/") + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return
            # SQLite may fail a journal-mode change immediately during another
            # process's initialization. Retry that lock race with a bounded wait.
            deadline = time.monotonic() + 5
            while True:
                try:
                    conn.execute("PRAGMA journal_mode=WAL").fetchone()
                    break
                except sqlite3.OperationalError as error:
                    if not any(term in str(error).lower() for term in ("locked", "busy")) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    schema = """
                CREATE TABLE IF NOT EXISTS controls (
                    user_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                    capture_id TEXT NOT NULL, enabled INTEGER NOT NULL,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL,
                    max_requests INTEGER NOT NULL, max_bytes INTEGER NOT NULL,
                    recorded INTEGER NOT NULL DEFAULT 0, stored_bytes INTEGER NOT NULL DEFAULT 0,
                    last_reason TEXT, key_envelope TEXT, PRIMARY KEY(user_id, conversation_id)
                );
                CREATE TABLE IF NOT EXISTS builds (
                    build_id TEXT PRIMARY KEY, metadata_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    seq INTEGER PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE, capture_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                    run_id TEXT, request_id TEXT, step INTEGER, runner_attempt INTEGER, retry INTEGER,
                    operation_id TEXT NOT NULL, http_attempt INTEGER NOT NULL,
                    purpose TEXT NOT NULL, model TEXT NOT NULL, backend TEXT NOT NULL,
                    build_id TEXT NOT NULL, observed_at REAL NOT NULL, finished_at REAL,
                    duration_ms REAL, first_event_ms REAL, headers_ms REAL, http_status INTEGER,
                    send_ready_at REAL, capture_overhead_ms REAL,
                    outcome TEXT NOT NULL, terminal TEXT, usage_json TEXT,
                    input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
                    body_bytes INTEGER NOT NULL, body_hmac TEXT NOT NULL,
                    payload_ciphertext BLOB NOT NULL, context_ciphertext BLOB NOT NULL,
                    encrypted_bytes INTEGER NOT NULL, key_envelope TEXT
                );
                CREATE INDEX IF NOT EXISTS capture_conversation_time
                    ON attempts(user_id, conversation_id, observed_at, attempt_id);
                CREATE INDEX IF NOT EXISTS capture_run_step
                    ON attempts(user_id, conversation_id, run_id, step, observed_at);
                CREATE INDEX IF NOT EXISTS capture_generation ON attempts(capture_id);
            """
                    for statement in schema.split(";"):
                        if statement.strip():
                            conn.execute(statement)
                    conn.execute("PRAGMA user_version=1")
                self._migrate_locked(conn)

    def enable(self, user: str, conversation: str, *, seconds: int = 86400,
               max_requests: int = 200, max_bytes: int = 128 * 1024 * 1024,
               key_envelope: str | None = None) -> dict[str, Any]:
        """Explicitly start a window, defaulting to 24h; existing expiry is never extended on read."""
        if not user or not conversation or len(user) > 256 or len(conversation) > 256:
            raise ValueError("invalid capture owner")
        if not 1 <= seconds <= 86400 or not 1 <= max_requests <= 2000 or not 1024 <= max_bytes <= 512 * 1024 * 1024:
            raise ValueError("capture limits exceeded")
        key_envelope = user_wrapped_key_envelope(key_envelope)
        self.initialize()
        with self.connect(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute("SELECT 1 FROM controls WHERE user_id=? AND conversation_id=?", (user, conversation)).fetchone()
            if not exists and conn.execute("SELECT count(*) FROM controls").fetchone()[0] >= 128:
                raise ValueError("capture scope limit reached; purge an old scope first")
            now = time.time()
            conn.execute("""INSERT INTO controls
                (user_id,conversation_id,capture_id,enabled,created_at,expires_at,max_requests,max_bytes,key_envelope)
                VALUES (?,?,?,1,?,?,?,?,?) ON CONFLICT(user_id,conversation_id) DO UPDATE SET
                capture_id=excluded.capture_id,enabled=1,created_at=excluded.created_at,
                expires_at=excluded.expires_at,max_requests=excluded.max_requests,max_bytes=excluded.max_bytes,
                recorded=0,stored_bytes=0,last_reason=NULL,skip_counts_json='{}',key_envelope=excluded.key_envelope""",
                (user, conversation, uuid.uuid4().hex, now, now + seconds, max_requests, max_bytes, key_envelope))
        return self.status(user, conversation)

    def control(self, user: str, conversation: str) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM controls WHERE user_id=? AND conversation_id=?", (user, conversation)).fetchone()
            return dict(row) if row else None

    def active_control(self, user: str, conversation: str) -> dict[str, Any] | None:
        """Fresh, read-only admission lookup. Inactive rows stay in SQLite."""
        return _active_reader.lookup(self, user, conversation)

    @staticmethod
    def active(row: dict[str, Any] | None) -> bool:
        return bool(row and row["enabled"] and row["expires_at"] > time.time()
                    and row["recorded"] < row["max_requests"] and row["stored_bytes"] < row["max_bytes"])

    def status(self, user: str, conversation: str) -> dict[str, Any]:
        row = self.control(user, conversation)
        encoding = capture_encoding(user)
        version = SCHEMA_VERSION
        if row:
            with self.connect() as conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
        result: dict[str, Any] = {"enabled": self.active(row), "database_path": str(self.path),
                                  "schema_version": version, "storage_encoding": encoding,
                                  "requires_conversation_key": encoding == ENCRYPTED_ENCODING,
                                  "encryption": "none" if encoding == PLAINTEXT_ENCODING else "AES-256-GCM/K_conv",
                                  "max_body_bytes": MAX_BODY_BYTES}
        if row:
            result.update(row)
            result["enabled"] = self.active(row)
            result["has_user_wrapped_key_envelope"] = bool(result.pop("key_envelope", None))
            result["persistent_skip_counts"] = json.loads(result.pop("skip_counts_json", "{}"))
        return result

    def note_skip(self, capture_id: str, reason: str) -> None:
        """Best effort counters for this generation; never store payload or errors."""
        if reason not in {"missing_conversation_key", "body_too_large", "credential_bearing_payload",
                          "credential_bearing_context", "uninspectable_payload", "uninspectable_context", "capture_error"}:
            return
        with self.connect(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT skip_counts_json FROM controls WHERE capture_id=?", (capture_id,)).fetchone()
            if row is not None:
                counts = json.loads(row[0])
                counts[reason] = int(counts.get(reason, 0)) + 1
                conn.execute("UPDATE controls SET skip_counts_json=? WHERE capture_id=?", (json.dumps(counts), capture_id))

    def disable(self, user: str, conversation: str, *, purge: bool = False) -> dict[str, Any]:
        if not self.path.exists():
            return self.status(user, conversation)
        with self.connect(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE controls SET enabled=0,last_reason='disabled' WHERE user_id=? AND conversation_id=?", (user, conversation))
            if purge:
                conn.execute("DELETE FROM attempts WHERE user_id=? AND conversation_id=?", (user, conversation))
                conn.execute("DELETE FROM controls WHERE user_id=? AND conversation_id=?", (user, conversation))
        return self.status(user, conversation)

    def disk_bytes(self) -> int:
        total = 0
        for path in (self.path, Path(str(self.path) + "-wal"), Path(str(self.path) + "-shm")):
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                pass
        return total

    def start(self, record: dict[str, Any], build: dict[str, Any]) -> str:
        """Writer-thread admission; recheck limits/expiry/disable after queuing."""
        with self.connect(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM controls WHERE user_id=? AND conversation_id=?",
                               (record["user_id"], record["conversation_id"])).fetchone()
            control = dict(row) if row else None
            if not self.active(control) or control is None or control["capture_id"] != record["capture_id"]:
                return "disabled_or_expired"
            if record.get("encoding", ENCRYPTED_ENCODING) == PLAINTEXT_ENCODING and capture_encoding(record["user_id"]) != PLAINTEXT_ENCODING:
                return "plaintext_not_authorized"
            size = record.get("stored_bytes") or record["encrypted_bytes"]
            total = conn.execute("SELECT coalesce(sum(coalesce(stored_bytes,encrypted_bytes)),0),count(*) FROM attempts").fetchone()
            if control["stored_bytes"] + size > control["max_bytes"] or total[0] + size > MAX_ARCHIVE_BYTES or total[1] >= 10000 or self.disk_bytes() >= MAX_DISK_BYTES:
                conn.execute("UPDATE controls SET enabled=0,last_reason='capacity' WHERE user_id=? AND conversation_id=?",
                             (record["user_id"], record["conversation_id"]))
                return "capacity"
            conn.execute("INSERT OR IGNORE INTO builds VALUES (?,?)", (record["build_id"], json.dumps(build, separators=(",", ":"))))
            columns = tuple(record)
            conn.execute("INSERT INTO attempts (" + ",".join(columns) + ") VALUES (" + ",".join("?" for _ in columns) + ")", tuple(record.values()))
            conn.execute("UPDATE controls SET recorded=recorded+1,stored_bytes=stored_bytes+?,last_reason=NULL WHERE user_id=? AND conversation_id=?",
                         (size, record["user_id"], record["conversation_id"]))
        return "recorded"

    def finish(self, attempt_id: str, result: dict[str, Any], *, require_active: bool = False) -> None:
        # Finalization can update diagnostics only and never create or replace a body.
        fields = {"finished_at", "duration_ms", "first_event_ms", "headers_ms", "http_status",
                  "send_ready_at", "capture_overhead_ms", "outcome", "terminal", "usage_json",
                  "input_tokens", "cached_tokens", "output_tokens"}
        if not result or result.keys() - fields:
            raise ValueError("Invalid capture completion fields")
        with self.connect(write=True) as conn:
            assignments = ",".join(name + "=?" for name in result)
            sql = "UPDATE attempts SET " + assignments + " WHERE attempt_id=?"
            params = (*result.values(), attempt_id)
            if require_active:
                sql += """ AND EXISTS (
                    SELECT 1 FROM controls c WHERE c.capture_id=attempts.capture_id
                    AND c.enabled=1 AND c.expires_at>?
                )"""
                params += (time.time(),)
            conn.execute(sql, params)

    def rows(self, user: str, conversation: str, *, after: int = 0, limit: int = 5) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM attempts WHERE user_id=? AND conversation_id=? AND seq>? ORDER BY seq LIMIT ?",
                (user, conversation, after, min(max(1, limit), 5)))]


    def add_auxiliary(self, rows: list[tuple[Any, ...]]) -> None:
        self.initialize()
        with self.connect(write=True, timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS auxiliary_requests (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL, conversation_id TEXT NOT NULL, run_id TEXT NOT NULL,
                request_id TEXT, batch_id TEXT NOT NULL, stage TEXT NOT NULL, step INTEGER, attempt INTEGER,
                http_attempt INTEGER, operation_id TEXT NOT NULL, capture_attempt_id TEXT,
                capture_requested INTEGER NOT NULL,
                model TEXT NOT NULL, backend TEXT, observed_at REAL NOT NULL, finished_at REAL NOT NULL,
                http_status INTEGER, outcome TEXT NOT NULL, operation_outcome TEXT,
                input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER, agent_scope TEXT,
                send_evidence TEXT NOT NULL DEFAULT 'unconfirmed', capture_checked_at REAL
            )""")
            columns = {column[1] for column in conn.execute("PRAGMA table_info(auxiliary_requests)")}
            if "send_evidence" not in columns:
                conn.execute("ALTER TABLE auxiliary_requests ADD COLUMN send_evidence TEXT NOT NULL DEFAULT 'unconfirmed'")
            if "capture_checked_at" not in columns:
                conn.execute("ALTER TABLE auxiliary_requests ADD COLUMN capture_checked_at REAL")
            conn.execute("""CREATE INDEX IF NOT EXISTS auxiliary_requests_owner
                ON auxiliary_requests(user_id, conversation_id, seq)""")
            conn.executemany("""INSERT INTO auxiliary_requests (
                user_id, conversation_id, run_id, request_id, batch_id, stage, step, attempt, http_attempt,
                operation_id, capture_attempt_id, capture_requested, model, backend, observed_at, finished_at, http_status,
                outcome, operation_outcome, input_tokens, output_tokens, cached_tokens, agent_scope, send_evidence, capture_checked_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)

    def auxiliary_rows(self, user: str, conversation: str, *, after: int, limit: int) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='auxiliary_requests'").fetchone() is None:
                return []
            return [dict(row) for row in conn.execute(
                """SELECT aux.*, raw.attempt_id AS archived_attempt_id FROM auxiliary_requests aux
                   LEFT JOIN attempts raw ON raw.attempt_id=aux.capture_attempt_id
                     AND raw.user_id=aux.user_id AND raw.conversation_id=aux.conversation_id
                   WHERE aux.user_id=? AND aux.conversation_id=? AND aux.seq>? ORDER BY aux.seq LIMIT ?""",
                (user, conversation, after, min(max(1, limit), 100)))]


class _ActiveControlReader:
    """Reuse a private, read-only connection, never an admission decision."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.identity: tuple[Path, int, int] | None = None
        self.connection: sqlite3.Connection | None = None

    def lookup(self, store: CaptureStore, user: str, conversation: str) -> dict[str, Any] | None:
        with self.lock:
            try:
                info = store._private()  # pyright: ignore[reportPrivateUsage]
            except FileNotFoundError:
                self._close()
                return None
            identity = (store.path, info.st_dev, info.st_ino)
            if self.identity != identity or self.connection is None:
                self._close()
                uri = "file:" + quote(str(store.path.resolve()), safe="/") + "?mode=ro"
                self.connection = sqlite3.connect(
                    uri, uri=True, timeout=0.005, isolation_level=None, check_same_thread=False,
                )
                self.connection.row_factory = sqlite3.Row
                self.identity = identity
            try:
                conn = self.connection
                if conn.execute("PRAGMA user_version").fetchone()[0] not in (1, 2, SCHEMA_VERSION):
                    raise ValueError("unsupported capture schema version")
                row = conn.execute(
                    """SELECT * FROM controls WHERE user_id=? AND conversation_id=?
                       AND enabled=1 AND expires_at>? AND recorded<max_requests AND stored_bytes<max_bytes""",
                    (user, conversation, time.time()),
                ).fetchone()
                return dict(row) if row else None
            except (ValueError, sqlite3.Error):
                self._close()
                raise

    def _close(self) -> None:
        if self.connection is not None:
            self.connection.close()
        self.connection = None
        self.identity = None


_active_reader = _ActiveControlReader()


def _reset_active_reader() -> None:
    global _active_reader
    # Fork is serialized with the reader. Start with a new connection in the child.
    _active_reader = _ActiveControlReader()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=lambda: _active_reader.lock.acquire(),
        after_in_parent=lambda: _active_reader.lock.release(),
        after_in_child=_reset_active_reader,
    )
