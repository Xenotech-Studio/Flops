"""Transactional SQL primitives for the user-storage cutover.

Only callers migrated to the common write entry point should use this API.
A pending revision is committed with its user record and can be retried
after a process or Redis failure.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Literal

from infra.sqlite import transaction
from . import user

ContactChannel = Literal["email", "phone"]

WriteMode = Literal["create", "update", "delete"]


class ContactConflict(Exception):
    """The normalized address is already reserved by another account."""


class UserWriteConflict(Exception):
    """The account or expected revision changed before the write."""


@dataclass(frozen=True)
class UserRevision:
    user_id: str
    revision: int
    profile: dict[str, Any] | None
    deletion_archive: dict[str, Any] | None = None


def init_schema() -> None:
    """Install or upgrade the revision schema under the shared SQLite write lock."""
    with transaction(immediate=True) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_mutation_schema (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                version INTEGER NOT NULL
            )
        """)
        row = conn.execute("SELECT version FROM user_mutation_schema").fetchone()
        if row is not None:
            if row["version"] == 1:
                _upgrade_contacts(conn)
                _upgrade_cleanup(conn)
            elif row["version"] == 2:
                _upgrade_cleanup(conn)
            elif row["version"] != 3:
                raise RuntimeError("Unsupported user mutation schema version")
            return
        conn.execute("""
            CREATE TABLE user_revisions (
                user_id TEXT PRIMARY KEY,
                revision INTEGER NOT NULL,
                profile_json TEXT,
                deletion_archive_json TEXT,
                pending INTEGER NOT NULL CHECK (pending IN (0, 1))
            )
        """)
        conn.execute("CREATE INDEX user_revisions_pending ON user_revisions(user_id) WHERE pending = 1")
        conn.execute("INSERT INTO user_mutation_schema VALUES (1, 1)")
        _upgrade_contacts(conn)
        _upgrade_cleanup(conn)


def _upgrade_cleanup(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE user_peer_cleanup (
            user_id TEXT PRIMARY KEY,
            service TEXT NOT NULL,
            revision INTEGER NOT NULL,
            finished INTEGER NOT NULL DEFAULT 0 CHECK(finished IN (0, 1))
        )
    """)
    conn.execute("UPDATE user_mutation_schema SET version = 3")


def _upgrade_contacts(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE user_contact_owners (
            channel TEXT NOT NULL CHECK (channel IN ('email', 'phone')),
            address TEXT NOT NULL,
            user_id TEXT,
            pending INTEGER NOT NULL CHECK (pending IN (0, 1)),
            PRIMARY KEY(channel, address)
        )
    """)
    conn.execute("UPDATE user_mutation_schema SET version = 2")


def contact_owner(channel: ContactChannel, address: str) -> str | None:
    with transaction() as conn:
        row = conn.execute(
            "SELECT user_id FROM user_contact_owners WHERE channel = ? AND address = ?",
            (channel, address),
        ).fetchone()
        return row["user_id"] if row else None


def _claim_contact(
    conn: sqlite3.Connection,
    user_id: str,
    channel: ContactChannel,
    address: str,
    previous_address: str | None,
    *,
    creating: bool,
) -> None:
    owner = contact_owner(channel, address)
    if owner is not None and (owner != user_id or creating):
        raise ContactConflict(channel)
    if previous_address and previous_address != address:
        conn.execute("""
            UPDATE user_contact_owners SET user_id = NULL, pending = 1
            WHERE channel = ? AND address = ? AND user_id = ?
        """, (channel, previous_address, user_id))
    conn.execute("""
        INSERT INTO user_contact_owners VALUES (?, ?, ?, 1)
        ON CONFLICT(channel, address) DO UPDATE SET user_id = excluded.user_id, pending = 1
    """, (channel, address, user_id))


def _read_revision(row: sqlite3.Row) -> UserRevision:
    payload = row["profile_json"]
    archive = row["deletion_archive_json"]
    return UserRevision(
        row["user_id"],
        row["revision"],
        json.loads(payload) if payload is not None else None,
        json.loads(archive) if archive is not None else None,
    )


def read_user_revision(user_id: str) -> UserRevision:
    """Read the exact versioned profile or its legacy SQLite projection."""
    with transaction() as conn:
        row = conn.execute("SELECT * FROM user_revisions WHERE user_id = ?", (user_id,)).fetchone()
        if row is not None:
            return _read_revision(row)
        return UserRevision(user_id, 0, user.get_user(user_id))


def mutate_user(
    user_id: str,
    mode: WriteMode,
    transform: Callable[[dict[str, Any] | None], dict[str, Any] | None],
    *,
    expected_revision: int | None = None,
    required_contact: tuple[ContactChannel, str] | None = None,
    verified_contact: tuple[ContactChannel, str, str | None] | None = None,
) -> UserRevision:
    """Apply a pure transformation under the write lock.

    An existing legacy row starts at revision zero. A deletion keeps its
    revision, so a delayed update cannot cross a delete/recreate boundary.
    """
    if not user_id or mode not in ("create", "update", "delete"):
        raise ValueError("Invalid user mutation")
    with transaction(immediate=True) as conn:
        previous = read_user_revision(user_id)
        if mode == "create" and conn.execute(
            "SELECT 1 FROM user_peer_cleanup WHERE user_id = ? AND finished = 0", (user_id,),
        ).fetchone():
            raise UserWriteConflict("Account cleanup is pending")
        if required_contact is not None and contact_owner(*required_contact) != user_id:
            raise ContactConflict(required_contact[0])
        if expected_revision is not None and previous.revision != expected_revision:
            raise UserWriteConflict("Account revision changed")
        if (mode == "create") != (previous.profile is None):
            raise UserWriteConflict("Account existence changed")
        deletion_archive = previous.profile if mode == "delete" else previous.deletion_archive
        archive_payload = (
            json.dumps(deletion_archive, allow_nan=False, ensure_ascii=False)
            if deletion_archive is not None else None
        )
        profile = transform(previous.profile)
        if mode == "delete":
            if profile is not None:
                raise ValueError("Deletion must return no live profile")
            user.delete_user(user_id)
        else:
            if profile is None or profile.get("id") != user_id:
                raise ValueError("Profile ID must match the account ID")
            if verified_contact is not None:
                channel, address, previous_address = verified_contact
                if not address or profile.get(channel) != address:
                    raise ValueError("Verified contact must match profile")
                _claim_contact(conn, user_id, channel, address, previous_address, creating=mode == "create")
            user.save_user(profile)
        revision = previous.revision + 1
        payload = json.dumps(profile, allow_nan=False, ensure_ascii=False) if profile is not None else None
        conn.execute("""
            INSERT INTO user_revisions(user_id, revision, profile_json, deletion_archive_json, pending)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                revision = excluded.revision,
                profile_json = excluded.profile_json,
                deletion_archive_json = excluded.deletion_archive_json,
                pending = 1
        """, (user_id, revision, payload, archive_payload))
        return UserRevision(user_id, revision, profile, json.loads(archive_payload) if archive_payload else None)


def pending_users(*, limit: int = 100) -> list[UserRevision]:
    if limit < 1:
        raise ValueError("Publication limit must be positive")
    with transaction() as conn:
        return [_read_revision(row) for row in conn.execute(
            "SELECT * FROM user_revisions WHERE pending = 1 ORDER BY user_id LIMIT ?", (limit,)
        )]


def acknowledge_publication(user_id: str, revision: int) -> bool:
    """Clear only the version the Redis publisher successfully applied."""
    with transaction(immediate=True) as conn:
        return conn.execute(
            "UPDATE user_revisions SET pending = 0 WHERE user_id = ? AND revision = ? AND pending = 1",
            (user_id, revision),
        ).rowcount == 1
