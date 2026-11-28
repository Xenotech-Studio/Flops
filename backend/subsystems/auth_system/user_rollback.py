"""Verify the legacy Redis rollback image after normal mirror replay."""
from __future__ import annotations

import json

from infra.redis_types import SyncRedisLike
from infra.sqlite import transaction

from .code_store import EMAIL_INDEX_PREFIX, PHONE_INDEX_PREFIX


class RollbackImageMismatch(RuntimeError):
    """Redis cannot safely take over from the current SQLite account state."""


def verify_rollback_image(redis: SyncRedisLike) -> int:
    """Check versioned account data before ownership returns to Redis.

    Deployment must already have quiesced account writes. This operation is
    read-only in both stores and leaves session keys and expiries untouched.
    """
    count = 0
    live: set[str] = set()
    archived: set[str] = set()
    contacts: set[str] = set()
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM user_peer_cleanup WHERE finished = 0 LIMIT 1").fetchone():
            raise RollbackImageMismatch("Account resource cleanup has not converged")
        for row in conn.execute("SELECT * FROM user_revisions"):
            uid = row["user_id"]
            version = redis.get(f"user_mirror_revision:{uid}")
            if row["pending"] or version is None:
                raise RollbackImageMismatch("Account publication has not converged")
            try:
                matches_revision = int(version) == row["revision"]
            except (TypeError, ValueError):
                matches_revision = False
            if not matches_revision:
                raise RollbackImageMismatch("Account publication has not converged")
            profile_raw = redis.get(f"user:{uid}")
            profile = json.loads(profile_raw) if profile_raw is not None else None
            expected = json.loads(row["profile_json"]) if row["profile_json"] is not None else None
            if profile != expected or (profile_raw is None) != (expected is None):
                raise RollbackImageMismatch("Redis account image differs from SQLite")
            if expected is not None:
                live.add(uid)
            archive_raw = redis.get(f"user_deleted:{uid}")
            archive = json.loads(archive_raw) if archive_raw is not None else None
            expected_archive = (
                json.loads(row["deletion_archive_json"]) if row["deletion_archive_json"] is not None else None
            )
            if archive != expected_archive or (archive_raw is None) != (expected_archive is None):
                raise RollbackImageMismatch("Redis deletion archive differs from SQLite")
            if expected_archive is not None:
                archived.add(f"user_deleted:{uid}")
            count += 1
        for row in conn.execute("SELECT * FROM user_contact_owners"):
            prefix = EMAIL_INDEX_PREFIX if row["channel"] == "email" else PHONE_INDEX_PREFIX
            key = prefix + row["address"]
            owner = redis.get(key)
            if isinstance(owner, bytes):
                owner = owner.decode()
            if row["pending"] or owner != row["user_id"]:
                raise RollbackImageMismatch("Redis contact index differs from SQLite")
            if owner is not None:
                contacts.add(key)
        if live != {str(row["id"]) for row in conn.execute("SELECT id FROM users")}:
            raise RollbackImageMismatch("SQLite contains accounts outside the reconciled catalog")
        if live != {_text(member) for member in redis.smembers("users:index")}:
            raise RollbackImageMismatch("Redis user-list index differs from SQLite")
        if {f"user:{uid}" for uid in live} != _keys(redis, "user:*"):
            raise RollbackImageMismatch("Redis contains profiles outside the reconciled catalog")
        if archived != _keys(redis, "user_deleted:*"):
            raise RollbackImageMismatch("Redis contains archives outside the reconciled catalog")
        if contacts != _keys(redis, EMAIL_INDEX_PREFIX + "*") | _keys(redis, PHONE_INDEX_PREFIX + "*"):
            raise RollbackImageMismatch("Redis contains contact indexes outside the reconciled catalog")
    return count


def _keys(redis: SyncRedisLike, pattern: str) -> set[str]:
    return {_text(key) for key in redis.scan_iter(match=pattern)}


def _text(raw: bytes | str) -> str:
    return raw.decode() if isinstance(raw, bytes) else raw
