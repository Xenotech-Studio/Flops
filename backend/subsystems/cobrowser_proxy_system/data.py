"""SQLite persistence for cobrowser online Auto proxy preference schemes.

Tables:
  - ``cobrowser_proxy_preference``: named Auto schemes (default_route + sources + rules).
    ``owner_user_id`` is written from auth and enforced immutable via SQLite trigger.
    Runtime mode (auto/direct/proxy) is NEVER stored here.
  - ``cobrowser_proxy_preference_token``: multiple independently issued/revoked high-entropy
    share tokens per scheme, stored strictly as SHA-256 hex digests.
  - ``cobrowser_proxy_preference_activation``: per-user single active scheme binding,
    separate from the scheme itself and tied to the specific ``share_token_id`` when shared.
"""
from __future__ import annotations

import hmac
import json
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple, cast

from infra.sqlite import get_conn, transaction

_SCHEMA: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS cobrowser_proxy_preference (
        id                TEXT PRIMARY KEY,
        owner_user_id     TEXT NOT NULL,
        name              TEXT NOT NULL,
        default_route     TEXT NOT NULL,
        sources_json      TEXT NOT NULL,
        rules_json        TEXT NOT NULL,
        revision          INTEGER NOT NULL DEFAULT 1,
        created_at        REAL NOT NULL,
        updated_at        REAL NOT NULL,
        updated_by_device TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cobrowser_proxy_pref_owner
        ON cobrowser_proxy_preference (owner_user_id, updated_at DESC)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_cobrowser_proxy_pref_owner_immutable
    BEFORE UPDATE ON cobrowser_proxy_preference
    WHEN NEW.owner_user_id <> OLD.owner_user_id
    BEGIN
        SELECT RAISE(ABORT, 'owner_user_id is immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS cobrowser_proxy_preference_token (
        id            TEXT PRIMARY KEY,
        preference_id TEXT NOT NULL REFERENCES cobrowser_proxy_preference(id) ON DELETE CASCADE,
        owner_user_id TEXT NOT NULL,
        label         TEXT NOT NULL DEFAULT '',
        token_hash    TEXT NOT NULL UNIQUE,
        created_at    REAL NOT NULL,
        revoked_at    REAL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cobrowser_proxy_token_pref
        ON cobrowser_proxy_preference_token (preference_id, revoked_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS cobrowser_proxy_preference_activation (
        user_id                 TEXT PRIMARY KEY,
        preference_id           TEXT NOT NULL,
        share_token_id          TEXT,
        approved_addresses_json TEXT,
        activated_at            REAL NOT NULL,
        updated_at              REAL NOT NULL,
        updated_by_device       TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cobrowser_proxy_act_pref
        ON cobrowser_proxy_preference_activation (preference_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cobrowser_proxy_act_token
        ON cobrowser_proxy_preference_activation (share_token_id)
    """,
)


def init_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    target = conn or get_conn()
    for stmt in _SCHEMA:
        target.execute(stmt)
    existing = {
        str(row["name"])
        for row in target.execute("PRAGMA table_info(cobrowser_proxy_preference_activation)").fetchall()
    }
    if "approved_addresses_json" not in existing:
        target.execute("ALTER TABLE cobrowser_proxy_preference_activation ADD COLUMN approved_addresses_json TEXT")


def _row_to_preference(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "owner_user_id": str(row["owner_user_id"]),
        "name": str(row["name"]),
        "default_route": str(row["default_route"]),
        "sources": json.loads(str(row["sources_json"])),
        "rules": json.loads(str(row["rules_json"])),
        "revision": int(row["revision"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "updated_by_device": str(row["updated_by_device"] or ""),
    }


def _row_to_token(row: sqlite3.Row) -> Dict[str, Any]:
    revoked_at = row["revoked_at"]
    return {
        "id": str(row["id"]),
        "preference_id": str(row["preference_id"]),
        "owner_user_id": str(row["owner_user_id"]),
        "label": str(row["label"] or ""),
        "created_at": float(row["created_at"]),
        "revoked_at": float(revoked_at) if revoked_at is not None else None,
        "active": revoked_at is None,
    }


def count_owned_preferences(owner_user_id: str) -> int:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM cobrowser_proxy_preference WHERE owner_user_id = ?",
        (owner_user_id,),
    ).fetchone()
    return int(row["cnt"]) if row else 0


def list_owned_preferences(owner_user_id: str) -> List[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT p.*,
               (SELECT COUNT(*) FROM cobrowser_proxy_preference_token t
                 WHERE t.preference_id = p.id AND t.revoked_at IS NULL) AS active_token_count
          FROM cobrowser_proxy_preference p
         WHERE p.owner_user_id = ?
         ORDER BY p.updated_at DESC, p.id ASC
        """,
        (owner_user_id,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        item = _row_to_preference(row)
        item["active_token_count"] = int(row["active_token_count"] or 0)
        out.append(item)
    return out


def get_preference(preference_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        """
        SELECT p.*,
               (SELECT COUNT(*) FROM cobrowser_proxy_preference_token t
                 WHERE t.preference_id = p.id AND t.revoked_at IS NULL) AS active_token_count
          FROM cobrowser_proxy_preference p
         WHERE p.id = ?
        """,
        (preference_id,),
    ).fetchone()
    if row is None:
        return None
    item = _row_to_preference(row)
    item["active_token_count"] = int(row["active_token_count"] or 0)
    return item


def create_preference(
    *,
    preference_id: str,
    owner_user_id: str,
    name: str,
    default_route: str,
    sources: List[Dict[str, Any]],
    rules: List[Dict[str, Any]],
    device_id: str = "",
) -> Dict[str, Any]:
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO cobrowser_proxy_preference (
                id, owner_user_id, name, default_route, sources_json, rules_json,
                revision, created_at, updated_at, updated_by_device
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                preference_id,
                owner_user_id,
                name,
                default_route,
                json.dumps(sources, ensure_ascii=False, separators=(",", ":")),
                json.dumps(rules, ensure_ascii=False, separators=(",", ":")),
                now,
                now,
                device_id,
            ),
        )
    created = get_preference(preference_id)
    assert created is not None
    return created


def update_preference(
    *,
    preference_id: str,
    owner_user_id: str,
    name: str,
    default_route: str,
    sources: List[Dict[str, Any]],
    rules: List[Dict[str, Any]],
    device_id: str = "",
) -> Optional[Dict[str, Any]]:
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        cur = conn.execute(
            """
            UPDATE cobrowser_proxy_preference
               SET name = ?,
                   default_route = ?,
                   sources_json = ?,
                   rules_json = ?,
                   revision = revision + 1,
                   updated_at = ?,
                   updated_by_device = ?
             WHERE id = ? AND owner_user_id = ?
            """,
            (
                name,
                default_route,
                json.dumps(sources, ensure_ascii=False, separators=(",", ":")),
                json.dumps(rules, ensure_ascii=False, separators=(",", ":")),
                now,
                device_id,
                preference_id,
                owner_user_id,
            ),
        )
        if cur.rowcount == 0:
            return None
    return get_preference(preference_id)


def delete_preference(*, preference_id: str, owner_user_id: str) -> Tuple[bool, List[str]]:
    """Delete an owned preference and return (deleted, affected_other_user_ids).

    The owner's own activation pointing to this preference is cleared to 'none'.
    Other users' activations are intentionally retained so they resolve as 'deleted'
    (fail-closed recovery notice, never silently switching to direct).
    """
    init_schema()
    with transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT owner_user_id FROM cobrowser_proxy_preference WHERE id = ?",
            (preference_id,),
        ).fetchone()
        if row is None or str(row["owner_user_id"]) != owner_user_id:
            return False, []
        affected_rows = conn.execute(
            """
            SELECT a.user_id
              FROM cobrowser_proxy_preference_activation a
              LEFT JOIN cobrowser_proxy_preference_token t ON t.id = a.share_token_id
             WHERE a.preference_id = ?
               AND a.user_id <> ?
               AND (a.share_token_id IS NOT NULL AND t.id IS NOT NULL AND t.revoked_at IS NULL)
            """,
            (preference_id, owner_user_id),
        ).fetchall()
        affected_users = [str(r["user_id"]) for r in affected_rows]
        now = time.time()
        conn.execute(
            """
            UPDATE cobrowser_proxy_preference_activation
               SET preference_id = '',
                   share_token_id = NULL,
                   approved_addresses_json = NULL,
                   updated_at = ?
             WHERE user_id = ? AND preference_id = ?
            """,
            (now, owner_user_id, preference_id),
        )
        conn.execute(
            "DELETE FROM cobrowser_proxy_preference WHERE id = ? AND owner_user_id = ?",
            (preference_id, owner_user_id),
        )
    return True, affected_users


def list_tokens(preference_id: str, owner_user_id: str) -> List[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT id, preference_id, owner_user_id, label, created_at, revoked_at
          FROM cobrowser_proxy_preference_token
         WHERE preference_id = ? AND owner_user_id = ?
         ORDER BY created_at DESC, id ASC
        """,
        (preference_id, owner_user_id),
    ).fetchall()
    return [_row_to_token(r) for r in rows]


def count_active_tokens(preference_id: str) -> int:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
          FROM cobrowser_proxy_preference_token
         WHERE preference_id = ? AND revoked_at IS NULL
        """,
        (preference_id,),
    ).fetchone()
    return int(row["cnt"]) if row else 0


def create_token(
    *,
    token_id: str,
    preference_id: str,
    owner_user_id: str,
    label: str,
    token_hash: str,
) -> Dict[str, Any]:
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO cobrowser_proxy_preference_token (
                id, preference_id, owner_user_id, label, token_hash, created_at, revoked_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL)
            """,
            (token_id, preference_id, owner_user_id, label, token_hash, now),
        )
    return {
        "id": token_id,
        "preference_id": preference_id,
        "owner_user_id": owner_user_id,
        "label": label,
        "created_at": now,
        "revoked_at": None,
        "active": True,
    }


def revoke_token(
    *,
    preference_id: str,
    token_id: str,
    owner_user_id: str,
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Revoke one specific share token; return (token_meta, affected_user_ids)."""
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        row = conn.execute(
            """
            SELECT id, preference_id, owner_user_id, label, created_at, revoked_at
              FROM cobrowser_proxy_preference_token
             WHERE id = ? AND preference_id = ? AND owner_user_id = ?
            """,
            (token_id, preference_id, owner_user_id),
        ).fetchone()
        if row is None:
            return None, []
        affected_rows = conn.execute(
            """
            SELECT user_id
              FROM cobrowser_proxy_preference_activation
             WHERE preference_id = ? AND share_token_id = ?
            """,
            (preference_id, token_id),
        ).fetchall()
        affected_users = [str(r["user_id"]) for r in affected_rows]
        if row["revoked_at"] is None:
            conn.execute(
                """
                UPDATE cobrowser_proxy_preference_token
                   SET revoked_at = ?
                 WHERE id = ? AND preference_id = ? AND owner_user_id = ?
                """,
                (now, token_id, preference_id, owner_user_id),
            )
            revoked_at = now
        else:
            revoked_at = float(row["revoked_at"])
        meta = {
            "id": str(row["id"]),
            "preference_id": str(row["preference_id"]),
            "owner_user_id": str(row["owner_user_id"]),
            "label": str(row["label"] or ""),
            "created_at": float(row["created_at"]),
            "revoked_at": revoked_at,
            "active": False,
        }
    return meta, affected_users


def match_active_token(preference_id: str, token_hash: str) -> Optional[Dict[str, Any]]:
    """Match a hashed share token against all currently unrevoked tokens of ``preference_id``."""
    conn = get_conn()
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT id, preference_id, owner_user_id, label, token_hash, created_at, revoked_at
          FROM cobrowser_proxy_preference_token
         WHERE preference_id = ? AND revoked_at IS NULL
        """,
        (preference_id,),
    ).fetchall()
    matched: Optional[sqlite3.Row] = None
    for row in rows:
        if hmac.compare_digest(str(row["token_hash"]), token_hash):
            matched = row
    if matched is None:
        return None
    return _row_to_token(matched)


def get_token_by_id(token_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        """
        SELECT id, preference_id, owner_user_id, label, created_at, revoked_at
          FROM cobrowser_proxy_preference_token
         WHERE id = ?
        """,
        (token_id,),
    ).fetchone()
    return _row_to_token(row) if row is not None else None


def get_activation(user_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        """
        SELECT user_id, preference_id, share_token_id, approved_addresses_json,
               activated_at, updated_at, updated_by_device
          FROM cobrowser_proxy_preference_activation
         WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    raw_approved = row["approved_addresses_json"]
    approved: Optional[List[str]] = None
    if raw_approved is not None:
        try:
            parsed = json.loads(str(raw_approved))
            if isinstance(parsed, list):
                approved = [str(x) for x in cast(List[Any], parsed)]
        except Exception:
            approved = []
    return {
        "user_id": str(row["user_id"]),
        "preference_id": str(row["preference_id"]),
        "share_token_id": str(row["share_token_id"]) if row["share_token_id"] is not None else None,
        "approved_addresses": approved,
        "activated_at": float(row["activated_at"]),
        "updated_at": float(row["updated_at"]),
        "updated_by_device": str(row["updated_by_device"] or ""),
    }


def set_activation(
    *,
    user_id: str,
    preference_id: str,
    share_token_id: Optional[str],
    approved_addresses: Optional[List[str]] = None,
    device_id: str = "",
) -> Dict[str, Any]:
    now = time.time()
    approved_json = (
        json.dumps(sorted(set(approved_addresses)), ensure_ascii=False, separators=(",", ":"))
        if approved_addresses is not None
        else None
    )
    init_schema()
    with transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO cobrowser_proxy_preference_activation (
                user_id, preference_id, share_token_id, approved_addresses_json,
                activated_at, updated_at, updated_by_device
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                preference_id = excluded.preference_id,
                share_token_id = excluded.share_token_id,
                approved_addresses_json = excluded.approved_addresses_json,
                activated_at = excluded.activated_at,
                updated_at = excluded.updated_at,
                updated_by_device = excluded.updated_by_device
            """,
            (user_id, preference_id, share_token_id, approved_json, now, now, device_id),
        )
    act = get_activation(user_id)
    assert act is not None
    return act


def update_activation_approved_addresses(
    *,
    user_id: str,
    preference_id: str,
    approved_addresses: List[str],
    device_id: str = "",
) -> Optional[Dict[str, Any]]:
    now = time.time()
    approved_json = json.dumps(sorted(set(approved_addresses)), ensure_ascii=False, separators=(",", ":"))
    init_schema()
    with transaction(immediate=True) as conn:
        cur = conn.execute(
            """
            UPDATE cobrowser_proxy_preference_activation
               SET approved_addresses_json = ?,
                   updated_at = ?,
                   updated_by_device = ?
             WHERE user_id = ? AND preference_id = ?
            """,
            (approved_json, now, device_id, user_id, preference_id),
        )
        if cur.rowcount == 0:
            return None
    return get_activation(user_id)


def clear_activation(user_id: str, *, device_id: str = "") -> bool:
    """Record an explicit user-level deactivation tombstone (preference_id='') so Auto never treats it as first-time."""
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        prev = conn.execute(
            "SELECT preference_id FROM cobrowser_proxy_preference_activation WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        had_active = prev is not None and bool(str(prev["preference_id"] or ""))
        conn.execute(
            """
            INSERT INTO cobrowser_proxy_preference_activation (
                user_id, preference_id, share_token_id, approved_addresses_json,
                activated_at, updated_at, updated_by_device
            ) VALUES (?, '', NULL, NULL, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                preference_id = '',
                share_token_id = NULL,
                approved_addresses_json = NULL,
                updated_at = excluded.updated_at,
                updated_by_device = excluded.updated_by_device
            """,
            (user_id, now, now, device_id),
        )
        return had_active


def ensure_first_auto_activation(
    *,
    user_id: str,
    new_preference_id: str,
    default_name: str = "默认方案",
    device_id: str = "",
) -> Tuple[Optional[str], bool]:
    """Atomically initialize an account's first-ever active scheme when entering Auto mode.

    Runs inside a single ``BEGIN IMMEDIATE`` write transaction so concurrent clients for
    the same account can never create duplicate empty schemes or overwrite an existing
    selection/deactivation/revocation/deletion/approval-required state.

    Returns ``(activated_preference_id_or_None, created_new_empty_scheme)``.
    """
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        existing_act = conn.execute(
            "SELECT preference_id FROM cobrowser_proxy_preference_activation WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if existing_act is not None:
            return None, False

        first_owned = conn.execute(
            """
            SELECT id
              FROM cobrowser_proxy_preference
             WHERE owner_user_id = ?
             ORDER BY updated_at DESC, id ASC
             LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        if first_owned is not None:
            pref_id = str(first_owned["id"])
            created_new = False
        else:
            pref_id = new_preference_id
            conn.execute(
                """
                INSERT INTO cobrowser_proxy_preference (
                    id, owner_user_id, name, default_route, sources_json, rules_json,
                    revision, created_at, updated_at, updated_by_device
                ) VALUES (?, ?, ?, 'direct', '[]', '[]', 1, ?, ?, ?)
                """,
                (pref_id, user_id, default_name, now, now, device_id),
            )
            created_new = True

        conn.execute(
            """
            INSERT INTO cobrowser_proxy_preference_activation (
                user_id, preference_id, share_token_id, approved_addresses_json,
                activated_at, updated_at, updated_by_device
            ) VALUES (?, ?, NULL, NULL, ?, ?, ?)
            """,
            (user_id, pref_id, now, now, device_id),
        )
        return pref_id, created_new


def list_authorized_active_user_ids(preference_id: str) -> List[str]:
    """Return user_ids currently authorized and active on ``preference_id`` (for live update fan-out)."""
    conn = get_conn()
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT a.user_id
          FROM cobrowser_proxy_preference_activation a
          JOIN cobrowser_proxy_preference p ON p.id = a.preference_id
          LEFT JOIN cobrowser_proxy_preference_token t
                 ON t.id = a.share_token_id AND t.preference_id = p.id
         WHERE a.preference_id = ?
           AND (
                 a.user_id = p.owner_user_id
                 OR (a.share_token_id IS NOT NULL AND t.id IS NOT NULL AND t.revoked_at IS NULL)
               )
        """,
        (preference_id,),
    ).fetchall()
    return [str(r["user_id"]) for r in rows]
