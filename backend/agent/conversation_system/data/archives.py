"""Account-scoped archives, committed with the canonical conversation rows."""

import time
from sqlite3 import Connection
from typing import Any
from uuid import uuid4

from infra.sqlite import transaction

OP_TTL_SECONDS = 86400.0
MAX_OPS_PER_USER = 200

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
    CREATE TABLE IF NOT EXISTS conversation_archive_item_revisions (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL,
        rev INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_archive_item_revs_user
        ON conversation_archive_item_revisions(user_id)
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
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_item_rev_owner_change
    BEFORE UPDATE OF user_id ON conversations
    WHEN OLD.user_id <> NEW.user_id
    BEGIN
        DELETE FROM conversation_archive_item_revisions WHERE conversation_id = OLD.id;
    END
    """,
)

Revision = tuple[str, int]
_EMPTY: Revision = ("0", 0)


class ArchiveItemRevisionConflict(Exception):
    """Raised when a conditional PUT's expected_item_rev is older than the conversation's current rev."""

    def __init__(
        self,
        conversation_id: str,
        expected_item_rev: int,
        current_item_rev: int,
        snapshot_data: dict[str, Any],
    ) -> None:
        super().__init__(
            f"Archive item revision conflict for {conversation_id}: "
            f"expected {expected_item_rev}, current {current_item_rev}"
        )
        self.conversation_id = conversation_id
        self.expected_item_rev = expected_item_rev
        self.current_item_rev = current_item_rev
        self.snapshot = snapshot_data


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


def _item_rev(conn: Connection, user_id: str, conversation_id: str) -> int:
    row = conn.execute(
        "SELECT rev FROM conversation_archive_item_revisions WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
    ).fetchone()
    return int(row["rev"]) if row is not None else 0


def _item_revs(conn: Connection, user_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT conversation_id, rev FROM conversation_archive_item_revisions WHERE user_id = ?",
        (user_id,),
    )
    return {str(row["conversation_id"]): int(row["rev"]) for row in rows}


def _read_op_status(conn: Connection, user_id: str, op_id: str) -> dict[str, Any]:
    row = conn.execute(
        """SELECT conversation_id, archived, result_epoch, result_seq
           FROM conversation_archive_ops
           WHERE user_id = ? AND op_id = ?""",
        (user_id, op_id),
    ).fetchone()
    if row is None:
        return {
            "op_id": op_id,
            "status": "not_found",
            "retention_seconds": int(OP_TTL_SECONDS),
            "retention_max_ops": MAX_OPS_PER_USER,
        }
    return {
        "op_id": op_id,
        "status": "applied",
        "conversation_id": str(row["conversation_id"]),
        "archived": bool(row["archived"]),
        "epoch": str(row["result_epoch"]),
        "seq": int(row["result_seq"]),
        "retention_seconds": int(OP_TTL_SECONDS),
        "retention_max_ops": MAX_OPS_PER_USER,
    }


def _prune_old_ops(conn: Connection, user_id: str, now: float) -> None:
    conn.execute(
        "DELETE FROM conversation_archive_ops WHERE user_id = ? AND created_at < ?",
        (user_id, now - OP_TTL_SECONDS),
    )
    conn.execute(
        """DELETE FROM conversation_archive_ops
           WHERE user_id = ? AND op_id NOT IN (
               SELECT op_id FROM conversation_archive_ops
               WHERE user_id = ?
               ORDER BY created_at DESC, rowid DESC
               LIMIT ?
           )""",
        (user_id, user_id, MAX_OPS_PER_USER),
    )


def read(user_id: str, known: Revision | None = None) -> dict[str, Any] | None:
    with transaction() as conn:
        revision = _revision(conn, user_id)
        return None if revision == known else _snapshot(conn, user_id, revision)


def snapshot(
    user_id: str,
    op_id: str | None = None,
    include_item_revs: bool = False,
) -> dict[str, Any]:
    with transaction() as conn:
        snap = _snapshot(conn, user_id, _revision(conn, user_id))
        if include_item_revs or op_id is not None:
            snap["item_revs"] = _item_revs(conn, user_id)
        if op_id is not None:
            snap["op_status"] = _read_op_status(conn, user_id, op_id)
        return snap


def set_archived_with_snapshot(
    user_id: str,
    conversation_id: str,
    archived: bool,
    op_id: str | None = None,
    expected_item_rev: int | None = None,
) -> tuple[bool, dict[str, Any]] | None:
    """Atomically apply archive change and return (changed, snapshot) in ONE SQLite transaction.

    - Every owned PUT (including same-state writes) monotonically increments the conversation's
      per-item revision in `conversation_archive_item_revisions`.
    - When `expected_item_rev` is supplied and differs from the conversation's current item_rev
      (and `op_id` is not an in-window replay), raises `ArchiveItemRevisionConflict` (HTTP 409)
      so neither a delayed first PUT nor a post-eviction replay can overwrite a newer write
      (including writes from old clients that omit `expected_item_rev`).
    - When both `op_id` and `expected_item_rev` are omitted (legacy clients), returns exact
      3-key `{conversation_ids, epoch, seq}` for full backward compatibility.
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
                snap["item_rev"] = _item_rev(conn, user_id, conversation_id)
                snap["item_revs"] = _item_revs(conn, user_id)
                snap["op_status"] = {
                    "op_id": op_id,
                    "status": "applied",
                    "conversation_id": conversation_id,
                    "archived": archived,
                    "epoch": str(existing["result_epoch"]),
                    "seq": int(existing["result_seq"]),
                    "replayed": True,
                    "retention_seconds": int(OP_TTL_SECONDS),
                    "retention_max_ops": MAX_OPS_PER_USER,
                }
                return False, snap

        owned = (
            conn.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, user_id),
            ).fetchone()
            is not None
        )
        if archived and not owned:
            return None

        current_item_rev = _item_rev(conn, user_id, conversation_id)
        if expected_item_rev is not None and expected_item_rev != current_item_rev:
            conflict_snap = _snapshot(conn, user_id, _revision(conn, user_id))
            conflict_snap["item_revs"] = _item_revs(conn, user_id)
            raise ArchiveItemRevisionConflict(
                conversation_id=conversation_id,
                expected_item_rev=expected_item_rev,
                current_item_rev=current_item_rev,
                snapshot_data=conflict_snap,
            )

        revision = _revision(conn, user_id)
        if archived:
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
        if owned:
            conn.execute(
                """INSERT INTO conversation_archive_item_revisions (conversation_id, user_id, rev)
                   VALUES (?, ?, 1)
                   ON CONFLICT(conversation_id) DO UPDATE SET rev = rev + 1""",
                (conversation_id, user_id),
            )
            post_item_rev = current_item_rev + 1
        else:
            post_item_rev = 0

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
                "item_rev": post_item_rev,
                "replayed": False,
                "retention_seconds": int(OP_TTL_SECONDS),
                "retention_max_ops": MAX_OPS_PER_USER,
            }

        if op_id is not None or expected_item_rev is not None:
            snap["item_rev"] = post_item_rev
            snap["item_revs"] = _item_revs(conn, user_id)

        return changed, snap


def set_archived(user_id: str, conversation_id: str, archived: bool) -> bool | None:
    """Return None for an unowned archive target, else whether membership changed."""
    res = set_archived_with_snapshot(user_id, conversation_id, archived)
    return None if res is None else res[0]
