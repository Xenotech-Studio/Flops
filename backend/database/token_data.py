"""Access token DAO — SQLite-backed.

One row per ``(user_id, token)`` pair; ``token`` is the PK (token strings
are globally unique by construction). ``device_name`` and ``is_manual``
mirror what user_apis.py stores in the legacy Redis pair (main key value
= device_name, side key ``access_token_meta:*`` = JSON with is_manual /
created_at). ``expires_at`` is reserved for future expiry support — the
current Redis storage doesn't carry it, migrations leave it NULL.

No FK to ``users``: the legacy auth path tolerates tokens for users that
exist only in Redis (during migration windows). Tokens for non-existent
users are caller's problem to clean up.
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any

from database._sqlite import _ensure_columns, _now_ts, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用

TABLE_NAME = "access_tokens"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS access_tokens (
        token       TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL,
        device_name TEXT,
        is_manual   INTEGER NOT NULL DEFAULT 0,
        created_at  REAL NOT NULL,
        expires_at  REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_token_user ON access_tokens(user_id)",
)

_LIST_MAX = 500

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
        _ensure_columns(conn, TABLE_NAME, {})
        _schema_ready = True


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "token": row["token"],
        "user_id": row["user_id"],
        "device_name": row["device_name"],
        "is_manual": bool(row["is_manual"]),
        "created_at": float(row["created_at"]),
        "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
    }


def save_token(token_row: dict[str, Any]) -> None:
    """UPSERT a token row. ``token`` and ``user_id`` required."""
    if not isinstance(token_row, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"token_row must be dict, got {type(token_row).__name__}")
    tok = _require_nonempty_str(token_row.get("token"), "token_row['token']")
    uid = _require_nonempty_str(token_row.get("user_id"), "token_row['user_id']")

    now = _now_ts()
    created_at = token_row.get("created_at")
    created_at_f = float(created_at) if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) else now

    expires_at = token_row.get("expires_at")
    expires_at_f: float | None
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        expires_at_f = float(expires_at)
    else:
        expires_at_f = None

    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO access_tokens (
                token, user_id, device_name, is_manual, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(token) DO UPDATE SET
                user_id = excluded.user_id,
                device_name = excluded.device_name,
                is_manual = excluded.is_manual,
                created_at = access_tokens.created_at,
                expires_at = excluded.expires_at
            """,
            (
                tok,
                uid,
                token_row.get("device_name"),
                1 if token_row.get("is_manual") else 0,
                created_at_f,
                expires_at_f,
            ),
        )


def get_token(token: str) -> dict[str, Any] | None:
    _require_nonempty_str(token, "token")
    row = get_conn().execute(
        "SELECT * FROM access_tokens WHERE token = ?", (token,)
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def delete_token(token: str) -> bool:
    """Delete one token. Returns True iff a row was removed."""
    _require_nonempty_str(token, "token")
    with transaction() as conn:
        cur = conn.execute("DELETE FROM access_tokens WHERE token = ?", (token,))
        return cur.rowcount > 0


def list_user_tokens(user_id: str) -> list[dict[str, Any]]:
    """All tokens for a user, newest-first. No pagination — token sets per
    user are bounded (one per device, ~handful of devices in practice)."""
    _require_nonempty_str(user_id, "user_id")
    rows = get_conn().execute(
        """
        SELECT * FROM access_tokens
        WHERE user_id = ?
        ORDER BY created_at DESC
        """,
        (user_id,),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _clamp_page(page: int, page_size: int) -> tuple[int, int]:
    if not isinstance(page, int) or page < 1:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        page = 1
    if not isinstance(page_size, int) or page_size <= 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return 0, 0
    return min(page_size, _LIST_MAX), (page - 1) * min(page_size, _LIST_MAX)


def list_all_tokens(page: int = 1, page_size: int = 100) -> list[dict[str, Any]]:
    """Newest-first global list — admin surface."""
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        "SELECT * FROM access_tokens ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_user_tokens(user_id: str) -> int:
    _require_nonempty_str(user_id, "user_id")
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM access_tokens WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def count_all_tokens() -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM access_tokens"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


init_schema()
