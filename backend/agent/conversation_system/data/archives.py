"""Account-scoped archives, committed with the canonical conversation rows."""

import time
from sqlite3 import Connection
from typing import Any
from uuid import uuid4

from infra.sqlite import transaction

_OP_TTL_SECONDS = 86400.0
_MAX_OPS_PER_USER = 200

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
    CREATE TABLE IF NOT EXISTS conversation_archive_ops (
        user_id TEXT NOT NULL,
        op_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        archived INTEGER NOT NULL,
        result_epoch TEXT NOT NULL,
        result_seq INTEGER NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (user_id, op_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_archive_ops_user_time
        ON conversation_archive_ops(user_id, created_at)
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


def _read_op_status(conn: Connection, user_id: str, op_id: str) -> dict[str, Any]:
    row = conn.execute(
        """SELECT conversation_id, archived, result_epoch, result_seq
           FROM conversation_archive_ops
           WHERE user_id = ? AND op_id = ?""",
        (user_id, op_id),
    ).fetchone()
    if row is None:
        return {"op_id": op_id, "status": "not_found"}
    return {
        "op_id": op_id,
        "status": "applied",
        "conversation_id": str(row["conversation_id"]),
        "archived": bool(row["archived"]),
        "epoch": str(row["result_epoch"]),
        "seq": int(row["result_seq"]),
    }


def _prune_old_ops(conn: Connection, user_id: str, now: float) -> None:
    conn.execute(
        "DELETE FROM conversation_archive_ops WHERE user_id = ? AND created_at < ?",
        (user_id, now - _OP_TTL_SECONDS),
    )
    conn.execute(
        """DELETE FROM conversation_archive_ops
           WHERE user_id = ? AND op_id NOT IN (
               SELECT op_id FROM conversation_archive_ops
               WHERE user_id = ?
               ORDER BY created_at DESC, rowid DESC
               LIMIT ?
           )""",
        (user_id, user_id, _MAX_OPS_PER_USER),
    )


def read(user_id: str, known: Revision | None = None) -> dict[str, Any] | None:
    with transaction() as conn:
        revision = _revision(conn, user_id)
        return None if revision == known else _snapshot(conn, user_id, revision)


def snapshot(user_id: str, op_id: str | None = None) -> dict[str, Any]:
    with transaction() as conn:
        snap = _snapshot(conn, user_id, _revision(conn, user_id))
        if op_id is not None:
            snap["op_status"] = _read_op_status(conn, user_id, op_id)
        return snap


def set_archived_with_snapshot(
    user_id: str,
    conversation_id: str,
    archived: bool,
    op_id: str | None = None,
) -> tuple[bool, dict[str, Any]] | None:
    """Atomically apply archive change (with optional idempotent op_id) and return (changed, snapshot).

    Returns None when archiving an unowned or missing conversation.
    Raises ValueError if an existing op_id is reused for a different (conversation_id, archived).
    """
    with transaction(immediate=True) as conn:
        if op_id is not None:
            existing = conn.execute(
                """SELECT conversation_id, archived, result_epoch, result_seq
                   FROM conversation_archive_ops
                   WHERE user_id = ? AND op_id = ?""",
                (user_id, op_id),
            ).fetchone()
            if existing is not None:
                if str(existing["conversation_id"]) != conversation_id or bool(existing["archived"]) != archived:
                    raise ValueError("op_id reused with different conversation or archive state")
                snap = _snapshot(conn, user_id, _revision(conn, user_id))
                snap["op_status"] = {
                    "op_id": op_id,
                    "status": "applied",
                    "conversation_id": conversation_id,
                    "archived": archived,
                    "epoch": str(existing["result_epoch"]),
                    "seq": int(existing["result_seq"]),
                    "replayed": True,
                }
                return False, snap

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

        changed = change.rowcount > 0
        post_revision = _revision(conn, user_id)
        snap = _snapshot(conn, user_id, post_revision)

        if op_id is not None:
            now = time.time()
            conn.execute(
                """INSERT INTO conversation_archive_ops
                       (user_id, op_id, conversation_id, archived, result_epoch, result_seq, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, op_id, conversation_id, 1 if archived else 0, post_revision[0], post_revision[1], now),
            )
            _prune_old_ops(conn, user_id, now)
            snap["op_status"] = {
                "op_id": op_id,
                "status": "applied",
                "conversation_id": conversation_id,
                "archived": archived,
                "epoch": post_revision[0],
                "seq": post_revision[1],
                "replayed": False,
            }
        return changed, snap


def set_archived(user_id: str, conversation_id: str, archived: bool) -> bool | None:
    """Return None for an unowned archive target, else whether membership changed."""
    res = set_archived_with_snapshot(user_id, conversation_id, archived)
    return None if res is None else res[0]
