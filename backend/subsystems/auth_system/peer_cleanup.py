"""Durable, post-commit cleanup for sibling-owned account resources."""
from collections.abc import Callable

from infra.sqlite import transaction

from .data.user_mutation import UserWriteConflict, mutate_user, read_user_revision


def stage_peer_deletion(service: str, user_id: str, revision: int) -> None:
    with transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT service, revision, finished FROM user_peer_cleanup WHERE user_id = ?", (user_id,),
        ).fetchone()
        if existing is not None:
            if existing["service"] == service and existing["revision"] == revision + 1:
                return
            if not existing["finished"]:
                raise UserWriteConflict("Account cleanup is pending")
        deleted = mutate_user(user_id, "delete", lambda _: None, expected_revision=revision)
        conn.execute("""
            INSERT INTO user_peer_cleanup(user_id, service, revision) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                service = excluded.service, revision = excluded.revision, finished = 0
        """, (user_id, service, deleted.revision))


def finish_peer_deletion(
    service: str, user_id: str, cleanup: Callable[[str, int], None],
) -> bool:
    """Run an idempotent hook only against a committed tombstone.

    Holding the SQLite write lock across the bounded hook prevents concurrent
    execution and recreation. If the process dies during cleanup, the row
    remains pending and the same cleanup can be retried.
    """
    with transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT revision FROM user_peer_cleanup WHERE service = ? AND user_id = ? AND finished = 0", (service, user_id),
        ).fetchone()
        if row is None:
            return False
        current = read_user_revision(user_id)
        if current.profile is not None or current.revision != row["revision"]:
            raise UserWriteConflict("Cleanup no longer refers to the committed tombstone")
        cleanup(user_id, current.revision)
        conn.execute(
            "UPDATE user_peer_cleanup SET finished = 1 WHERE service = ? AND user_id = ?", (service, user_id),
        )
        return True


def pending_peer_deletions(limit: int = 100) -> list[tuple[str, str]]:
    with transaction() as conn:
        return [
            (row["service"], row["user_id"])
            for row in conn.execute(
                "SELECT service, user_id FROM user_peer_cleanup WHERE finished = 0 ORDER BY rowid LIMIT ?",
                (limit,),
            )
        ]
