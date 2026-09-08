"""Compaction DAO — SQLite-backed.

Compactions are conversation-scoped context-window archives: each row
records that messages with ``msg_index < covers_exclusive_end`` have been
summarized into ``summary_text``. A new compaction can ``supersede`` an
older one (chained replacements).

PK is composite ``(conversation_id, id)``: the ``id`` (format
``cs-<hex>``) is only unique *within* a conversation — when a conversation
is forked, the child inherits its parent's compaction ids, so the same
``cs-...`` value appears in every fork descendant. (conv, id) lookups hit
the PK index.

FK on ``conversation_id`` references ``conversations(id)`` with ON DELETE
CASCADE, so deleting a conversation removes its compactions atomically.

There's no ``user_id`` column on purpose — owner is reachable via JOIN
through ``conversations`` and storing it here would duplicate truth.

Init-order dependency: ``conversations`` table must exist before any
INSERT here, or the FK check fails. The migration script / app bootstrap
is responsible for calling ``conversation_data.init_schema()`` first.
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any, cast

from database._sqlite import _ensure_columns, _now_ts, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用

TABLE_NAME = "compactions"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS compactions (
        id                    TEXT NOT NULL,
        conversation_id       TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        summary_text          TEXT NOT NULL,
        covers_exclusive_end  INTEGER NOT NULL,
        supersedes            TEXT,
        created_at            REAL NOT NULL,
        PRIMARY KEY (conversation_id, id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_comp_conv ON compactions(conversation_id, covers_exclusive_end)",
)

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent table + index bootstrap; safe under concurrent callers."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in _SCHEMA:
            conn.execute(stmt)
        # Forward-compat extension point for ALTER ADD COLUMN. Empty today.
        _ensure_columns(conn, TABLE_NAME, {})
        _schema_ready = True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _is_real_number(v: Any) -> bool:
    """Numeric but not bool — bool is an int subclass in Python."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "summary_text": row["summary_text"],
        "covers_exclusive_end": int(row["covers_exclusive_end"]),
        "supersedes": row["supersedes"],
        "created_at": float(row["created_at"]),
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def save_compaction(comp: dict[str, Any]) -> None:
    """Full-row upsert. ``comp`` must include:

      - ``id`` (non-empty str)
      - ``conversation_id`` (non-empty str) — not in the Redis blob;
        caller injects from the parsed compaction key.
      - ``summary_text`` (non-empty str)
      - ``covers_exclusive_end`` (int, non-negative — anything below 0 is
        meaningless since msg_index starts at 0)

    Optional:
      - ``supersedes`` (str or None)
      - ``created_at`` (numeric) — defaults to now if absent / non-numeric

    Raises TypeError / ValueError on bad input.
    """
    if not isinstance(comp, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"comp must be dict, got {type(comp).__name__}")
    cid = _require_nonempty_str(comp.get("id"), "comp['id']")
    conv_id = _require_nonempty_str(comp.get("conversation_id"), "comp['conversation_id']")
    summary = _require_nonempty_str(comp.get("summary_text"), "comp['summary_text']")

    cee_raw = comp.get("covers_exclusive_end")
    if not isinstance(cee_raw, int) or isinstance(cee_raw, bool):
        raise TypeError(
            f"comp['covers_exclusive_end'] must be int, got {type(cee_raw).__name__}"
        )
    if cee_raw < 0:
        raise ValueError(f"comp['covers_exclusive_end'] must be >= 0, got {cee_raw}")

    supersedes = comp.get("supersedes")
    if supersedes is not None and not isinstance(supersedes, str):
        raise TypeError(
            f"comp['supersedes'] must be str or None, got {type(supersedes).__name__}"
        )

    created_at_raw = comp.get("created_at")
    created_at = float(cast(Any, created_at_raw)) if _is_real_number(created_at_raw) else _now_ts()

    with transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO compactions (
                id, conversation_id, summary_text, covers_exclusive_end,
                supersedes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cid, conv_id, summary, cee_raw, supersedes, created_at),
        )


def get_compaction(conv_id: str, comp_id: str) -> dict[str, Any] | None:
    """Look up one compaction by its (conversation_id, id) composite key.

    Both args are required: ``id`` alone is not unique because forks copy
    the parent's compaction ids verbatim.
    """
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(comp_id, "comp_id")
    row = get_conn().execute(
        "SELECT * FROM compactions WHERE conversation_id = ? AND id = ?",
        (conv_id, comp_id),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def list_conv_compactions(conv_id: str) -> list[dict[str, Any]]:
    """All compactions for a conversation, oldest-first by coverage extent.

    No pagination: a single conversation has at most a handful of
    compactions in practice, so full scan is fine and the natural
    ordering matters more than slicing.
    """
    _require_nonempty_str(conv_id, "conv_id")
    rows = get_conn().execute(
        """
        SELECT * FROM compactions
        WHERE conversation_id = ?
        ORDER BY covers_exclusive_end ASC
        """,
        (conv_id,),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def get_latest_compaction(conv_id: str) -> dict[str, Any] | None:
    """The compaction covering the most messages (largest
    ``covers_exclusive_end``). Returns None if the conversation has none.
    """
    _require_nonempty_str(conv_id, "conv_id")
    row = get_conn().execute(
        """
        SELECT * FROM compactions
        WHERE conversation_id = ?
        ORDER BY covers_exclusive_end DESC
        LIMIT 1
        """,
        (conv_id,),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def delete_compaction(conv_id: str, comp_id: str) -> bool:
    """Delete one compaction by its (conversation_id, id) composite key.
    Returns True iff a row was removed.

    Both args are required: ``id`` alone is not unique across forks.
    """
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(comp_id, "comp_id")
    with transaction() as conn:
        cur = conn.execute(
            "DELETE FROM compactions WHERE conversation_id = ? AND id = ?",
            (conv_id, comp_id),
        )
        return cur.rowcount > 0


def delete_conversation_compactions(conv_id: str) -> int:
    """Bulk-delete every compaction in a conversation. Returns row count.

    Largely redundant with the FK CASCADE that fires when the parent
    conversation row is deleted; useful when clearing compactions while
    keeping the conversation row (e.g. forced re-compaction).
    """
    _require_nonempty_str(conv_id, "conv_id")
    with transaction() as conn:
        cur = conn.execute(
            "DELETE FROM compactions WHERE conversation_id = ?", (conv_id,)
        )
        return cur.rowcount


def count_conv_compactions(conv_id: str) -> int:
    _require_nonempty_str(conv_id, "conv_id")
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM compactions WHERE conversation_id = ?",
        (conv_id,),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def count_all_compactions() -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM compactions"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


init_schema()
