"""Conversation DAO — SQLite-backed.

SQLite owns the canonical conversation row. The hot in-memory dict carries
an open-ended ``meta`` sub-dict (opened_tool_packages, usage_runs, …) which
round-trips through the ``meta_json`` TEXT column so new keys don't require
a schema change.

Promoted columns are the ones we filter or sort on (user_id, updated_at,
fork lineage). Foreign keys from messages / compactions tables (added in
sibling modules) will reference ``conversations(id)`` with ON DELETE CASCADE.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

from database._sqlite import _ensure_columns, _now_ts, get_conn, transaction

# meta_json 解析是会话列表的热点：GET /api/conversations 全量一次要解 900+ 条 / 11.6MB，
# stdlib json 实测 139ms、orjson 70ms（2.0×）。orjson 不在硬依赖里，缺了就退回 stdlib。
# 现网全表 3482 条 meta_json 两个解析器逐条同解、orjson 零失败，但 orjson 比 stdlib 严格
# （拒收 stdlib json.dumps 会写出的裸 NaN/Infinity），所以解析失败时再退回 stdlib 兜一次：
# 只快、不改变任何一条能被 stdlib 解开的数据的行为。
try:  # pragma: no cover - 取决于部署环境是否装了 orjson
    import orjson as _orjson

    def _loads(raw: Any) -> Any:
        try:
            return _orjson.loads(raw)
        except ValueError:
            return json.loads(raw)

except ImportError:  # pragma: no cover
    _loads = json.loads

TABLE_NAME = "conversations"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id                         TEXT PRIMARY KEY,
        user_id                    TEXT NOT NULL,
        title                      TEXT,
        title_ciphertext           TEXT,
        encrypted                  INTEGER NOT NULL DEFAULT 0,
        k_conv_blob                TEXT,
        model                      TEXT,
        message_count              INTEGER NOT NULL DEFAULT 0,
        active_context_summary_id  TEXT,
        forked_from_conv_id        TEXT,
        forked_from_msg_id         TEXT,
        lineage_root_id            TEXT,
        meta_json                  TEXT,
        created_at                 REAL NOT NULL,
        updated_at                 REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conv_user_updated ON conversations(user_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conv_updated      ON conversations(updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conv_forked_from  ON conversations(forked_from_conv_id)",
)

# Hard ceiling on page_size to reject pathological requests.
_LIST_MAX = 500

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent table + index bootstrap.

    Called automatically at module import; also exposed so tests / scripts
    can re-bootstrap after pointing ``_sqlite.DB_PATH`` at a fresh file.
    Safe to call concurrently — double-checked locking guards the CREATE.
    """
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in _SCHEMA:
            conn.execute(stmt)
        # Extension point for forward-compat column additions on existing
        # DB files. Empty until the schema grows.
        _ensure_columns(conn, TABLE_NAME, {})
        _schema_ready = True


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    raw = row["meta_json"]
    if raw:
        try:
            loaded = _loads(raw)
        except ValueError:  # json / orjson 的 JSONDecodeError 都是 ValueError 子类
            loaded = None
        if isinstance(loaded, dict):
            meta = loaded
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "title": row["title"],
        "title_ciphertext": row["title_ciphertext"],
        "encrypted": bool(row["encrypted"]),
        "k_conv_blob": row["k_conv_blob"],
        "model": row["model"],
        "message_count": int(row["message_count"]),
        "active_context_summary_id": row["active_context_summary_id"],
        "forked_from_conv_id": row["forked_from_conv_id"],
        "forked_from_msg_id": row["forked_from_msg_id"],
        "lineage_root_id": row["lineage_root_id"],
        "meta": meta,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def save_conversation(conv: dict[str, Any]) -> None:
    """Full-row upsert. Matches Redis SET semantics: caller passes the
    complete merged dict; partial updates must be merged client-side first.

    ``meta`` (dict, optional) is serialized into ``meta_json``.
    ``created_at`` / ``updated_at`` default to now if absent or non-numeric.
    Raises ``TypeError`` / ``ValueError`` on bad input — never silently
    swallows.
    """
    if not isinstance(conv, dict):
        raise TypeError(f"conv must be dict, got {type(conv).__name__}")
    cid = _require_nonempty_str(conv.get("id"), "conv['id']")
    uid = _require_nonempty_str(conv.get("user_id"), "conv['user_id']")

    now = _now_ts()
    created_at = conv.get("created_at")
    updated_at = conv.get("updated_at")
    created_at_f = float(created_at) if isinstance(created_at, (int, float)) else now
    updated_at_f = float(updated_at) if isinstance(updated_at, (int, float)) else now

    meta = conv.get("meta")
    if meta is not None and not isinstance(meta, dict):
        raise TypeError(f"conv['meta'] must be dict or None, got {type(meta).__name__}")
    meta_json = json.dumps(meta, ensure_ascii=False) if meta else None

    mc_raw = conv.get("message_count", 0)
    try:
        message_count = int(mc_raw) if mc_raw is not None else 0
    except (TypeError, ValueError) as e:
        raise ValueError(f"conv['message_count'] must be int-coercible: {mc_raw!r}") from e

    with transaction() as conn:
        # UPSERT (not INSERT OR REPLACE). SQLite REPLACE deletes the existing
        # row before inserting, which fires ON DELETE CASCADE on the messages
        # and compactions FKs — wiping out all child rows. The UPSERT form
        # below updates columns in-place without ever deleting the parent row.
        # `created_at` is preserved from the existing row to keep the original
        # creation timestamp stable across re-saves.
        conn.execute(
            """
            INSERT INTO conversations (
                id, user_id, title, title_ciphertext, encrypted, k_conv_blob,
                model, message_count, active_context_summary_id,
                forked_from_conv_id, forked_from_msg_id, lineage_root_id,
                meta_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                user_id = excluded.user_id,
                title = excluded.title,
                title_ciphertext = excluded.title_ciphertext,
                encrypted = excluded.encrypted,
                k_conv_blob = excluded.k_conv_blob,
                model = excluded.model,
                message_count = excluded.message_count,
                active_context_summary_id = excluded.active_context_summary_id,
                forked_from_conv_id = excluded.forked_from_conv_id,
                forked_from_msg_id = excluded.forked_from_msg_id,
                lineage_root_id = excluded.lineage_root_id,
                meta_json = excluded.meta_json,
                created_at = conversations.created_at,
                updated_at = excluded.updated_at
            """,
            (
                cid,
                uid,
                conv.get("title"),
                conv.get("title_ciphertext"),
                1 if conv.get("encrypted") else 0,
                conv.get("k_conv_blob"),
                conv.get("model"),
                message_count,
                conv.get("active_context_summary_id"),
                conv.get("forked_from_conv_id"),
                conv.get("forked_from_msg_id"),
                conv.get("lineage_root_id"),
                meta_json,
                created_at_f,
                updated_at_f,
            ),
        )


def get_conversation(conv_id: str) -> dict[str, Any] | None:
    _require_nonempty_str(conv_id, "conv_id")
    row = get_conn().execute(
        "SELECT * FROM conversations WHERE id = ?", (conv_id,)
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def delete_conversation(conv_id: str) -> bool:
    """Delete by id. Returns True iff a row was removed.

    Sibling messages / compactions rows go away via their FK ON DELETE
    CASCADE (declared in the respective modules).
    """
    _require_nonempty_str(conv_id, "conv_id")
    with transaction() as conn:
        cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        return cur.rowcount > 0


def _clamp_page(page: int, page_size: int) -> tuple[int, int]:
    """Return (limit, offset). page is 1-indexed; page_size clamped to _LIST_MAX."""
    if not isinstance(page, int) or page < 1:
        page = 1
    if not isinstance(page_size, int) or page_size <= 0:
        return 0, 0
    limit = min(page_size, _LIST_MAX)
    return limit, (page - 1) * limit


def list_user_conversations(
    user_id: str, page: int = 1, page_size: int = 50
) -> list[dict[str, Any]]:
    """Newest-first page of one user's conversations."""
    _require_nonempty_str(user_id, "user_id")
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        """
        SELECT * FROM conversations
        WHERE user_id = ?
        ORDER BY updated_at DESC
        LIMIT ? OFFSET ?
        """,
        (user_id, limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_user_conversations_slice(
    user_id: str, limit: int, offset: int = 0
) -> list[dict[str, Any]]:
    """Newest-first window of one user's conversations, by explicit limit/offset.

    Same rows and same ordering as ``list_user_conversations``; exists because
    ``GET /api/conversations`` pages by (limit, offset) rather than page number,
    and an offset that isn't a multiple of the page size can't be expressed as
    a page. ``limit`` is clamped to ``_LIST_MAX``.
    """
    _require_nonempty_str(user_id, "user_id")
    if not isinstance(limit, int) or limit <= 0:
        return []
    if not isinstance(offset, int) or offset < 0:
        offset = 0
    rows = get_conn().execute(
        """
        SELECT * FROM conversations
        WHERE user_id = ?
        ORDER BY updated_at DESC
        LIMIT ? OFFSET ?
        """,
        (user_id, min(limit, _LIST_MAX), offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_all_conversations(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    """Newest-first page across all users — admin / debug surface."""
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        """
        SELECT * FROM conversations
        ORDER BY updated_at DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_user_conversations(user_id: str) -> int:
    _require_nonempty_str(user_id, "user_id")
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM conversations WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def count_all_conversations() -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM conversations"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


init_schema()
