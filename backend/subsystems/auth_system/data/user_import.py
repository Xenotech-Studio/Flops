"""Apply an explicitly adjudicated account snapshot under a SQLite write lock."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence

from infra.sqlite import transaction
from .user_mutation import (
    ContactChannel, ContactConflict, UserWriteConflict, contact_owner,
    mutate_user, read_user_revision,
)


@dataclass(frozen=True)
class ApprovedProfile:
    user_id: str
    expected_profile: dict[str, Any] | None
    target_profile: dict[str, Any]
    expected_revision: int = 0


@dataclass(frozen=True)
class ApprovedContact:
    channel: ContactChannel
    address: str
    expected_owner: str | None
    target_owner: str | None


@dataclass(frozen=True)
class ApprovedArchive:
    user_id: str
    expected_archive: dict[str, Any] | None
    target_archive: dict[str, Any]


def import_approved_accounts(
    profiles: Sequence[ApprovedProfile],
    contacts: Sequence[ApprovedContact],
    archives: Sequence[ApprovedArchive] = (),
) -> None:
    """Stage exact approved profiles and reservations for later publication.

    Caller supplies a decision for each record and verifies the source
    snapshots separately. A stale expectation rolls back the entire batch.
    Contact reservations may intentionally outlive a live account.
    """
    with transaction(immediate=True) as conn:
        for decision in profiles:
            current = read_user_revision(decision.user_id)
            if current.revision != decision.expected_revision or current.profile != decision.expected_profile:
                raise UserWriteConflict("Account changed after reconciliation")

            def target(_: dict[str, Any] | None) -> dict[str, Any]:
                return decision.target_profile

            mutate_user(
                decision.user_id, "create" if current.profile is None else "update", target,
                expected_revision=current.revision,
            )

        for claim in contacts:
            if not claim.address or claim.target_owner == "":
                raise ValueError("Invalid contact decision")
            if contact_owner(claim.channel, claim.address) != claim.expected_owner:
                raise ContactConflict(claim.channel)
            conn.execute("""
                INSERT INTO user_contact_owners VALUES (?, ?, ?, 1)
                ON CONFLICT(channel, address) DO UPDATE SET user_id = excluded.user_id, pending = 1
            """, (claim.channel, claim.address, claim.target_owner))

        for archive in archives:
            if not archive.user_id or archive.target_archive.get("id", archive.user_id) != archive.user_id:
                raise ValueError("Deletion archive ID mismatch")
            current = read_user_revision(archive.user_id)
            if current.deletion_archive != archive.expected_archive:
                raise UserWriteConflict("Deletion archive changed after reconciliation")
            profile_payload = (
                json.dumps(current.profile, ensure_ascii=False, allow_nan=False)
                if current.profile is not None else None
            )
            archive_payload = json.dumps(archive.target_archive, ensure_ascii=False, allow_nan=False)
            conn.execute("""
                INSERT INTO user_revisions(user_id, revision, profile_json, deletion_archive_json, pending)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    revision = excluded.revision,
                    deletion_archive_json = excluded.deletion_archive_json,
                    pending = 1
            """, (archive.user_id, current.revision + 1, profile_payload, archive_payload))
