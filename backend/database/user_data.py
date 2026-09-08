"""User DAO — SQLite-backed.

Promoted columns are the auth-critical fields (SRP salt/verifier, k_user
envelopes / blobs) used by the login + crypto pipeline; the rest of the
in-memory user dict round-trips through ``meta_json`` so adding a new
profile field doesn't need a schema migration.

Note: this DAO does NOT replace ``user_system.user_apis`` — the legacy
``user:{user_id}`` Redis key is still the primary write target. SQLite
is populated either by the one-shot migration script or by a dual-write
hook (added later if/when we want SQLite-side queries on user data).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, cast

from database._sqlite import _ensure_columns, _now_ts, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用

TABLE_NAME = "users"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id                    TEXT PRIMARY KEY,
        nickname              TEXT,
        avatar_url            TEXT,
        srp_salt              TEXT,
        srp_verifier          TEXT,
        password_envelope     TEXT,
        k_user_blob           TEXT,
        k_user_envelope       TEXT,
        k_user_recovery_blob  TEXT,
        meta_json             TEXT,
        created_at            REAL NOT NULL,
        updated_at            REAL NOT NULL
    )
    """,
)

# Promoted columns mirror the Redis user blob's auth-critical fields.
# Everything else lands in meta_json.
_PROMOTED_COLUMNS: tuple[str, ...] = (
    "id",
    "nickname",
    "avatar_url",
    "srp_salt",
    "srp_verifier",
    "password_envelope",
    "k_user_blob",
    "k_user_envelope",
    "k_user_recovery_blob",
    "created_at",
    "updated_at",
)

# Redis blob spells `avatarUrl` (camelCase); SQLite column uses snake_case.
_API_TO_COLUMN = {"avatarUrl": "avatar_url"}
_COLUMN_TO_API = {v: k for k, v in _API_TO_COLUMN.items()}

_LIST_MAX = 500

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent table bootstrap; safe under concurrent callers."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in _SCHEMA:
            conn.execute(stmt)
        # Extension point for ALTER ADD COLUMN. Empty today.
        _ensure_columns(conn, TABLE_NAME, {})
        _schema_ready = True


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """SQLite row → user dict with camelCase keys restored (matches the
    Redis blob shape that the legacy API surfaces)."""
    meta_raw = row["meta_json"]
    meta: dict[str, Any] = {}
    if meta_raw:
        try:
            loaded = json.loads(meta_raw)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            meta = cast(dict[str, Any], loaded)
    out: dict[str, Any] = dict(meta)
    out["id"] = row["id"]
    out["nickname"] = row["nickname"]
    out["avatarUrl"] = row["avatar_url"]
    out["srp_salt"] = row["srp_salt"]
    out["srp_verifier"] = row["srp_verifier"]
    out["password_envelope"] = row["password_envelope"]
    out["k_user_blob"] = row["k_user_blob"]
    out["k_user_envelope"] = row["k_user_envelope"]
    out["k_user_recovery_blob"] = row["k_user_recovery_blob"]
    out["created_at"] = float(row["created_at"])
    out["updated_at"] = float(row["updated_at"])
    return out


def save_user(user: dict[str, Any]) -> None:
    """UPSERT (INSERT ... ON CONFLICT(id) DO UPDATE).

    Caller may pass either the Redis-style camelCase key (``avatarUrl``)
    or the SQLite snake_case column (``avatar_url``). Non-promoted keys
    are JSON-encoded into ``meta_json``. ``created_at`` is preserved on
    conflict to keep the original signup timestamp stable across re-saves.
    """
    if not isinstance(user, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"user must be dict, got {type(user).__name__}")
    uid = _require_nonempty_str(user.get("id"), "user['id']")

    now = _now_ts()
    created_at = user.get("created_at")
    updated_at = user.get("updated_at")
    created_at_f = float(created_at) if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) else now
    updated_at_f = float(updated_at) if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool) else now

    # Build promoted-column values + collect leftovers into meta_json.
    # Accept both camelCase (legacy Redis) and snake_case (DAO-native).
    normalized: dict[str, Any] = {}
    extras: dict[str, Any] = {}
    skip = {"created_at", "updated_at"}
    for k, v in user.items():
        if k in skip:
            continue
        col = _API_TO_COLUMN.get(k, k)
        if col in _PROMOTED_COLUMNS:
            normalized[col] = v
        else:
            extras[k] = v
    meta_json = json.dumps(extras, ensure_ascii=False) if extras else None

    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO users (
                id, nickname, avatar_url, srp_salt, srp_verifier,
                password_envelope, k_user_blob, k_user_envelope,
                k_user_recovery_blob, meta_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                nickname = excluded.nickname,
                avatar_url = excluded.avatar_url,
                srp_salt = excluded.srp_salt,
                srp_verifier = excluded.srp_verifier,
                password_envelope = excluded.password_envelope,
                k_user_blob = excluded.k_user_blob,
                k_user_envelope = excluded.k_user_envelope,
                k_user_recovery_blob = excluded.k_user_recovery_blob,
                meta_json = excluded.meta_json,
                created_at = users.created_at,
                updated_at = excluded.updated_at
            """,
            (
                uid,
                normalized.get("nickname"),
                normalized.get("avatar_url"),
                normalized.get("srp_salt"),
                normalized.get("srp_verifier"),
                normalized.get("password_envelope"),
                normalized.get("k_user_blob"),
                normalized.get("k_user_envelope"),
                normalized.get("k_user_recovery_blob"),
                meta_json,
                created_at_f,
                updated_at_f,
            ),
        )


def get_user(user_id: str) -> dict[str, Any] | None:
    _require_nonempty_str(user_id, "user_id")
    row = get_conn().execute(
        "SELECT * FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def delete_user(user_id: str) -> bool:
    """Delete a user by id. Returns True iff a row was removed.

    Does NOT cascade to ``conversations`` / ``access_tokens`` (those FK
    columns don't reference users); caller is responsible for any cleanup
    of conversation rows owned by this user.
    """
    _require_nonempty_str(user_id, "user_id")
    with transaction() as conn:
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return cur.rowcount > 0


def _clamp_page(page: int, page_size: int) -> tuple[int, int]:
    if not isinstance(page, int) or page < 1:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        page = 1
    if not isinstance(page_size, int) or page_size <= 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return 0, 0
    return min(page_size, _LIST_MAX), (page - 1) * min(page_size, _LIST_MAX)


def list_users(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    """Newest-first paged listing — admin surface."""
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        "SELECT * FROM users ORDER BY updated_at DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_users() -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM users"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


init_schema()
