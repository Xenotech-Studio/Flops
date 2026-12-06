"""Account-scoped archives, committed with the canonical conversation rows."""

from sqlite3 import Connection
from typing import Any
from uuid import uuid4

from infra.sqlite import transaction

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS conversation_archive_revisions (
        user_id TEXT PRIMARY KEY,
        epoch TEXT NOT NULL,
        seq INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_archives (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL REFERENCES conversation_archive_revisions(user_id),
        archived_seq INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_archives_user_order
        ON conversation_archives(user_id, archived_seq DESC)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_member_insert
    AFTER INSERT ON conversation_archives
    BEGIN
        UPDATE conversation_archive_revisions SET seq = seq + 1 WHERE user_id = NEW.user_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_member_delete
    AFTER DELETE ON conversation_archives
    BEGIN
        UPDATE conversation_archive_revisions SET seq = seq + 1 WHERE user_id = OLD.user_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_owner_change
    BEFORE UPDATE OF user_id ON conversations
    WHEN OLD.user_id <> NEW.user_id
    BEGIN
        DELETE FROM conversation_archives WHERE conversation_id = OLD.id;
    END
    """,
)

Revision = tuple[str, int]
_EMPTY: Revision = ("0", 0)


def _revision(conn: Connection, user_id: str) -> Revision:
    row = conn.execute(
        "SELECT epoch, seq FROM conversation_archive_revisions WHERE user_id = ?", (user_id,),
    ).fetchone()
    return (str(row["epoch"]), int(row["seq"])) if row is not None else _EMPTY


def _snapshot(conn: Connection, user_id: str, revision: Revision) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT conversation_id FROM conversation_archives WHERE user_id = ? ORDER BY archived_seq DESC",
        (user_id,),
    )
    epoch, seq = revision
    return {"conversation_ids": [str(row["conversation_id"]) for row in rows], "epoch": epoch, "seq": seq}


def read(user_id: str, known: Revision | None = None) -> dict[str, Any] | None:
    with transaction() as conn:
        revision = _revision(conn, user_id)
        return None if revision == known else _snapshot(conn, user_id, revision)


def snapshot(user_id: str) -> dict[str, Any]:
    with transaction() as conn:
        return _snapshot(conn, user_id, _revision(conn, user_id))


def set_archived(user_id: str, conversation_id: str, archived: bool) -> bool | None:
    """Return None for an unowned archive target, else whether membership changed."""
    with transaction(immediate=True) as conn:
        revision = _revision(conn, user_id)
        if archived:
            owned = conn.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (conversation_id, user_id),
            ).fetchone()
            if owned is None:
                return None
            if revision == _EMPTY:
                revision = (uuid4().hex, 0)
                conn.execute(
                    "INSERT INTO conversation_archive_revisions (user_id, epoch, seq) VALUES (?, ?, ?)",
                    (user_id, *revision),
                )
            change = conn.execute(
                """INSERT INTO conversation_archives (conversation_id, user_id, archived_seq)
                   VALUES (?, ?, ?) ON CONFLICT(conversation_id) DO NOTHING""",
                (conversation_id, user_id, revision[1] + 1),
            )
        else:
            change = conn.execute(
                "DELETE FROM conversation_archives WHERE conversation_id = ? AND user_id = ?",
                (conversation_id, user_id),
            )
        return change.rowcount > 0
