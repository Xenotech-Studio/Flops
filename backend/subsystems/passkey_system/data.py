"""SQLite persistence for Flops Passkeys E2EE vault, trusted devices, and encrypted records.

The server stores ONLY public keys, signed device approvals, opaque X25519-wrapped
vault key envelopes, and opaque AES-256-GCM encrypted passkey ciphertexts/tombstones.
Plaintext passkey private keys and vault keys NEVER enter this layer.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from infra.sqlite import get_conn, transaction

_SCHEMA: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS passkey_vault (
        user_id     TEXT PRIMARY KEY,
        vault_id    TEXT NOT NULL,
        key_epoch   INTEGER NOT NULL DEFAULT 1,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS passkey_device (
        user_id               TEXT NOT NULL,
        device_id             TEXT NOT NULL,
        device_name           TEXT NOT NULL DEFAULT '',
        platform              TEXT NOT NULL DEFAULT '',
        sign_pub_key          TEXT NOT NULL,
        enc_pub_key           TEXT NOT NULL,
        key_fingerprint       TEXT NOT NULL,
        status                TEXT NOT NULL,
        vault_id              TEXT NOT NULL DEFAULT '',
        pairing_code          TEXT NOT NULL DEFAULT '',
        pairing_expires_at    REAL,
        approved_by_device_id TEXT NOT NULL DEFAULT '',
        approval_signature    TEXT NOT NULL DEFAULT '',
        approved_at           REAL,
        revoked_by_device_id  TEXT NOT NULL DEFAULT '',
        revoked_at            REAL,
        created_at            REAL NOT NULL,
        updated_at            REAL NOT NULL,
        PRIMARY KEY (user_id, device_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_passkey_device_user_status
        ON passkey_device (user_id, status, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS passkey_device_envelope (
        user_id              TEXT NOT NULL,
        device_id            TEXT NOT NULL,
        vault_id             TEXT NOT NULL,
        key_epoch            INTEGER NOT NULL,
        ephemeral_pub_key    TEXT NOT NULL,
        nonce                TEXT NOT NULL,
        ciphertext           TEXT NOT NULL,
        tag                  TEXT NOT NULL,
        wrapped_by_device_id TEXT NOT NULL,
        signature            TEXT NOT NULL,
        created_at           REAL NOT NULL,
        PRIMARY KEY (user_id, device_id, key_epoch)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS passkey_record (
        user_id              TEXT NOT NULL,
        credential_id        TEXT NOT NULL,
        vault_id             TEXT NOT NULL,
        key_epoch            INTEGER NOT NULL,
        revision             INTEGER NOT NULL DEFAULT 1,
        deleted              INTEGER NOT NULL DEFAULT 0,
        nonce                TEXT NOT NULL,
        ciphertext           TEXT NOT NULL,
        tag                  TEXT NOT NULL,
        updated_by_device_id TEXT NOT NULL,
        created_at           REAL NOT NULL,
        updated_at           REAL NOT NULL,
        PRIMARY KEY (user_id, credential_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_passkey_record_user_updated
        ON passkey_record (user_id, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS passkey_auth_nonce (
        user_id    TEXT NOT NULL,
        device_id  TEXT NOT NULL,
        nonce      TEXT NOT NULL,
        expires_at REAL NOT NULL,
        PRIMARY KEY (user_id, device_id, nonce)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_passkey_auth_nonce_expires
        ON passkey_auth_nonce (expires_at)
    """,
)


def init_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    target = conn or get_conn()
    for stmt in _SCHEMA:
        target.execute(stmt)


def _row_to_vault(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "user_id": str(row["user_id"]),
        "vault_id": str(row["vault_id"]),
        "key_epoch": int(row["key_epoch"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _row_to_device(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "user_id": str(row["user_id"]),
        "device_id": str(row["device_id"]),
        "device_name": str(row["device_name"] or ""),
        "platform": str(row["platform"] or ""),
        "sign_pub_key": str(row["sign_pub_key"]),
        "enc_pub_key": str(row["enc_pub_key"]),
        "key_fingerprint": str(row["key_fingerprint"]),
        "status": str(row["status"]),
        "vault_id": str(row["vault_id"] or ""),
        "pairing_code": str(row["pairing_code"] or ""),
        "pairing_expires_at": (
            float(row["pairing_expires_at"]) if row["pairing_expires_at"] is not None else None
        ),
        "approved_by_device_id": str(row["approved_by_device_id"] or ""),
        "approval_signature": str(row["approval_signature"] or ""),
        "approved_at": float(row["approved_at"]) if row["approved_at"] is not None else None,
        "revoked_by_device_id": str(row["revoked_by_device_id"] or ""),
        "revoked_at": float(row["revoked_at"]) if row["revoked_at"] is not None else None,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _row_to_envelope(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "user_id": str(row["user_id"]),
        "device_id": str(row["device_id"]),
        "vault_id": str(row["vault_id"]),
        "key_epoch": int(row["key_epoch"]),
        "ephemeral_pub_key": str(row["ephemeral_pub_key"]),
        "nonce": str(row["nonce"]),
        "ciphertext": str(row["ciphertext"]),
        "tag": str(row["tag"]),
        "wrapped_by_device_id": str(row["wrapped_by_device_id"]),
        "signature": str(row["signature"]),
        "created_at": float(row["created_at"]),
    }


def _row_to_record(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "credential_id": str(row["credential_id"]),
        "vault_id": str(row["vault_id"]),
        "key_epoch": int(row["key_epoch"]),
        "revision": int(row["revision"]),
        "deleted": bool(int(row["deleted"])),
        "nonce": str(row["nonce"]),
        "ciphertext": str(row["ciphertext"]),
        "tag": str(row["tag"]),
        "updated_by_device_id": str(row["updated_by_device_id"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def get_vault(user_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        "SELECT * FROM passkey_vault WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return _row_to_vault(row) if row is not None else None


def get_device(user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        "SELECT * FROM passkey_device WHERE user_id = ? AND device_id = ?",
        (user_id, device_id),
    ).fetchone()
    return _row_to_device(row) if row is not None else None


def list_devices(user_id: str) -> List[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT * FROM passkey_device
         WHERE user_id = ?
         ORDER BY
           CASE status WHEN 'trusted' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
           updated_at DESC,
           device_id ASC
        """,
        (user_id,),
    ).fetchall()
    return [_row_to_device(r) for r in rows]


def count_records(user_id: str, *, include_deleted: bool = False) -> int:
    conn = get_conn()
    init_schema(conn)
    if include_deleted:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM passkey_record WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM passkey_record WHERE user_id = ? AND deleted = 0",
            (user_id,),
        ).fetchone()
    return int(row["cnt"]) if row else 0


def consume_nonce(user_id: str, device_id: str, nonce: str, *, ttl_seconds: float = 600.0) -> bool:
    """Atomically record a request nonce; returns False if already used (replay)."""
    now = time.time()
    expires_at = now + ttl_seconds
    init_schema()
    with transaction(immediate=True) as conn:
        conn.execute("DELETE FROM passkey_auth_nonce WHERE expires_at <= ?", (now,))
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO passkey_auth_nonce (user_id, device_id, nonce, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, device_id, nonce, expires_at),
        )
        return cur.rowcount == 1


def bootstrap_vault_and_device(
    *,
    user_id: str,
    vault_id: str,
    device_id: str,
    device_name: str,
    platform: str,
    sign_pub_key: str,
    enc_pub_key: str,
    key_fingerprint: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Atomically bootstrap a new user vault with its first trusted device.

    Returns (vault, device), or (None, None) if a vault with a trusted device already exists.
    """
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        existing_vault = conn.execute(
            "SELECT * FROM passkey_vault WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        trusted_cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM passkey_device WHERE user_id = ? AND status = 'trusted'",
            (user_id,),
        ).fetchone()
        trusted_cnt = int(trusted_cnt_row["cnt"]) if trusted_cnt_row else 0
        if existing_vault is not None and trusted_cnt > 0:
            return None, None
        if existing_vault is None:
            conn.execute(
                """
                INSERT INTO passkey_vault (user_id, vault_id, key_epoch, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                (user_id, vault_id, now, now),
            )
        else:
            vault_id = str(existing_vault["vault_id"])
            conn.execute(
                "UPDATE passkey_vault SET updated_at = ? WHERE user_id = ?",
                (now, user_id),
            )
        conn.execute(
            """
            INSERT INTO passkey_device (
                user_id, device_id, device_name, platform, sign_pub_key, enc_pub_key,
                key_fingerprint, status, vault_id, pairing_code, pairing_expires_at,
                approved_by_device_id, approval_signature, approved_at,
                revoked_by_device_id, revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'trusted', ?, '', NULL, ?, 'bootstrap', ?, '', NULL, ?, ?)
            ON CONFLICT(user_id, device_id) DO UPDATE SET
                device_name = excluded.device_name,
                platform = excluded.platform,
                sign_pub_key = excluded.sign_pub_key,
                enc_pub_key = excluded.enc_pub_key,
                key_fingerprint = excluded.key_fingerprint,
                status = 'trusted',
                vault_id = excluded.vault_id,
                pairing_code = '',
                pairing_expires_at = NULL,
                approved_by_device_id = excluded.approved_by_device_id,
                approval_signature = excluded.approval_signature,
                approved_at = excluded.approved_at,
                revoked_by_device_id = '',
                revoked_at = NULL,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                device_id,
                device_name,
                platform,
                sign_pub_key,
                enc_pub_key,
                key_fingerprint,
                vault_id,
                device_id,
                now,
                now,
                now,
            ),
        )
    return get_vault(user_id), get_device(user_id, device_id)


def upsert_pending_device(
    *,
    user_id: str,
    vault_id: str,
    device_id: str,
    device_name: str,
    platform: str,
    sign_pub_key: str,
    enc_pub_key: str,
    key_fingerprint: str,
    pairing_code: str,
    pairing_expires_at: float,
) -> Dict[str, Any]:
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO passkey_device (
                user_id, device_id, device_name, platform, sign_pub_key, enc_pub_key,
                key_fingerprint, status, vault_id, pairing_code, pairing_expires_at,
                approved_by_device_id, approval_signature, approved_at,
                revoked_by_device_id, revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, '', '', NULL, '', NULL, ?, ?)
            ON CONFLICT(user_id, device_id) DO UPDATE SET
                device_name = excluded.device_name,
                platform = excluded.platform,
                sign_pub_key = excluded.sign_pub_key,
                enc_pub_key = excluded.enc_pub_key,
                key_fingerprint = excluded.key_fingerprint,
                status = 'pending',
                vault_id = excluded.vault_id,
                pairing_code = excluded.pairing_code,
                pairing_expires_at = excluded.pairing_expires_at,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                device_id,
                device_name,
                platform,
                sign_pub_key,
                enc_pub_key,
                key_fingerprint,
                vault_id,
                pairing_code,
                pairing_expires_at,
                now,
                now,
            ),
        )
    dev = get_device(user_id, device_id)
    assert dev is not None
    return dev


def approve_pending_device(
    *,
    user_id: str,
    vault_id: str,
    key_epoch: int,
    target_device_id: str,
    approver_device_id: str,
    ephemeral_pub_key: str,
    nonce: str,
    ciphertext: str,
    tag: str,
    signature: str,
) -> Optional[Dict[str, Any]]:
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        cur = conn.execute(
            """
            UPDATE passkey_device
               SET status = 'trusted',
                   vault_id = ?,
                   pairing_code = '',
                   pairing_expires_at = NULL,
                   approved_by_device_id = ?,
                   approval_signature = ?,
                   approved_at = ?,
                   revoked_by_device_id = '',
                   revoked_at = NULL,
                   updated_at = ?
             WHERE user_id = ? AND device_id = ? AND status = 'pending'
            """,
            (vault_id, approver_device_id, signature, now, now, user_id, target_device_id),
        )
        if cur.rowcount == 0:
            return None
        conn.execute(
            """
            INSERT INTO passkey_device_envelope (
                user_id, device_id, vault_id, key_epoch, ephemeral_pub_key,
                nonce, ciphertext, tag, wrapped_by_device_id, signature, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, device_id, key_epoch) DO UPDATE SET
                vault_id = excluded.vault_id,
                ephemeral_pub_key = excluded.ephemeral_pub_key,
                nonce = excluded.nonce,
                ciphertext = excluded.ciphertext,
                tag = excluded.tag,
                wrapped_by_device_id = excluded.wrapped_by_device_id,
                signature = excluded.signature,
                created_at = excluded.created_at
            """,
            (
                user_id,
                target_device_id,
                vault_id,
                key_epoch,
                ephemeral_pub_key,
                nonce,
                ciphertext,
                tag,
                approver_device_id,
                signature,
                now,
            ),
        )
    return get_device(user_id, target_device_id)


def get_latest_device_envelope(user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        """
        SELECT * FROM passkey_device_envelope
         WHERE user_id = ? AND device_id = ?
         ORDER BY key_epoch DESC
         LIMIT 1
        """,
        (user_id, device_id),
    ).fetchone()
    return _row_to_envelope(row) if row is not None else None


def revoke_device_atomic(
    *,
    user_id: str,
    target_device_id: str,
    revoker_device_id: str,
    expected_vault_id: str,
    expected_key_epoch: int,
    new_key_epoch: Optional[int],
    envelopes: List[Dict[str, Any]],
    reencrypted_records: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Atomically revoke target_device_id and optionally rotate key_epoch + re-encrypt records."""
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        vrow = conn.execute(
            "SELECT * FROM passkey_vault WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if vrow is None:
            return None, None
        if str(vrow["vault_id"]) != expected_vault_id or int(vrow["key_epoch"]) != expected_key_epoch:
            return None, None
        drow = conn.execute(
            "SELECT * FROM passkey_device WHERE user_id = ? AND device_id = ?",
            (user_id, target_device_id),
        ).fetchone()
        if drow is None:
            return None, None
        conn.execute(
            """
            UPDATE passkey_device
               SET status = 'revoked',
                   pairing_code = '',
                   pairing_expires_at = NULL,
                   revoked_by_device_id = ?,
                   revoked_at = ?,
                   updated_at = ?
             WHERE user_id = ? AND device_id = ?
            """,
            (revoker_device_id, now, now, user_id, target_device_id),
        )
        conn.execute(
            "DELETE FROM passkey_device_envelope WHERE user_id = ? AND device_id = ?",
            (user_id, target_device_id),
        )
        if new_key_epoch is not None:
            conn.execute(
                """
                UPDATE passkey_vault
                   SET key_epoch = ?, updated_at = ?
                 WHERE user_id = ?
                """,
                (new_key_epoch, now, user_id),
            )
            conn.execute(
                "DELETE FROM passkey_device_envelope WHERE user_id = ? AND key_epoch < ?",
                (user_id, new_key_epoch),
            )
            for env in envelopes:
                conn.execute(
                    """
                    INSERT INTO passkey_device_envelope (
                        user_id, device_id, vault_id, key_epoch, ephemeral_pub_key,
                        nonce, ciphertext, tag, wrapped_by_device_id, signature, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, device_id, key_epoch) DO UPDATE SET
                        ephemeral_pub_key = excluded.ephemeral_pub_key,
                        nonce = excluded.nonce,
                        ciphertext = excluded.ciphertext,
                        tag = excluded.tag,
                        wrapped_by_device_id = excluded.wrapped_by_device_id,
                        signature = excluded.signature,
                        created_at = excluded.created_at
                    """,
                    (
                        user_id,
                        str(env["device_id"]),
                        expected_vault_id,
                        new_key_epoch,
                        str(env["ephemeral_pub_key"]),
                        str(env["nonce"]),
                        str(env["ciphertext"]),
                        str(env["tag"]),
                        revoker_device_id,
                        str(env["signature"]),
                        now,
                    ),
                )
            for rec in reencrypted_records:
                conn.execute(
                    """
                    UPDATE passkey_record
                       SET key_epoch = ?,
                           revision = revision + 1,
                           deleted = ?,
                           nonce = ?,
                           ciphertext = ?,
                           tag = ?,
                           updated_by_device_id = ?,
                           updated_at = ?
                     WHERE user_id = ? AND credential_id = ? AND vault_id = ?
                    """,
                    (
                        new_key_epoch,
                        1 if rec.get("deleted") else 0,
                        str(rec["nonce"]),
                        str(rec["ciphertext"]),
                        str(rec["tag"]),
                        revoker_device_id,
                        now,
                        user_id,
                        str(rec["credential_id"]),
                        expected_vault_id,
                    ),
                )
    return get_vault(user_id), get_device(user_id, target_device_id)


def list_records(user_id: str) -> List[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    rows = conn.execute(
        """
        SELECT * FROM passkey_record
         WHERE user_id = ?
         ORDER BY updated_at DESC, credential_id ASC
        """,
        (user_id,),
    ).fetchall()
    return [_row_to_record(r) for r in rows]


def get_record(user_id: str, credential_id: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    init_schema(conn)
    row = conn.execute(
        "SELECT * FROM passkey_record WHERE user_id = ? AND credential_id = ?",
        (user_id, credential_id),
    ).fetchone()
    return _row_to_record(row) if row is not None else None


def put_record_cas(
    *,
    user_id: str,
    credential_id: str,
    vault_id: str,
    key_epoch: int,
    expected_revision: int,
    deleted: bool,
    nonce: str,
    ciphertext: str,
    tag: str,
    device_id: str,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """CAS upsert an encrypted passkey record.

    Returns ("ok", record), ("epoch_mismatch", None), or ("revision_conflict", current_record).
    """
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        vrow = conn.execute(
            "SELECT vault_id, key_epoch FROM passkey_vault WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if vrow is None or str(vrow["vault_id"]) != vault_id or int(vrow["key_epoch"]) != key_epoch:
            return "epoch_mismatch", None
        existing = conn.execute(
            "SELECT * FROM passkey_record WHERE user_id = ? AND credential_id = ?",
            (user_id, credential_id),
        ).fetchone()
        if existing is None:
            if expected_revision != 0:
                return "revision_conflict", None
            conn.execute(
                """
                INSERT INTO passkey_record (
                    user_id, credential_id, vault_id, key_epoch, revision, deleted,
                    nonce, ciphertext, tag, updated_by_device_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    credential_id,
                    vault_id,
                    key_epoch,
                    1 if deleted else 0,
                    nonce,
                    ciphertext,
                    tag,
                    device_id,
                    now,
                    now,
                ),
            )
        else:
            cur_rev = int(existing["revision"])
            if cur_rev != expected_revision:
                return "revision_conflict", _row_to_record(existing)
            conn.execute(
                """
                UPDATE passkey_record
                   SET key_epoch = ?,
                       revision = revision + 1,
                       deleted = ?,
                       nonce = ?,
                       ciphertext = ?,
                       tag = ?,
                       updated_by_device_id = ?,
                       updated_at = ?
                 WHERE user_id = ? AND credential_id = ?
                """,
                (
                    key_epoch,
                    1 if deleted else 0,
                    nonce,
                    ciphertext,
                    tag,
                    device_id,
                    now,
                    user_id,
                    credential_id,
                ),
            )
    saved = get_record(user_id, credential_id)
    assert saved is not None
    return "ok", saved


def reset_vault_atomic(
    *,
    user_id: str,
    new_vault_id: str,
    device_id: str,
    device_name: str,
    platform: str,
    sign_pub_key: str,
    enc_pub_key: str,
    key_fingerprint: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Lost-recovery escape hatch: wipe old unreadable E2EE vault and start fresh on one device."""
    now = time.time()
    init_schema()
    with transaction(immediate=True) as conn:
        conn.execute("DELETE FROM passkey_record WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM passkey_device_envelope WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM passkey_device WHERE user_id = ?", (user_id,))
        conn.execute(
            """
            INSERT INTO passkey_vault (user_id, vault_id, key_epoch, created_at, updated_at)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                vault_id = excluded.vault_id,
                key_epoch = 1,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (user_id, new_vault_id, now, now),
        )
        conn.execute(
            """
            INSERT INTO passkey_device (
                user_id, device_id, device_name, platform, sign_pub_key, enc_pub_key,
                key_fingerprint, status, vault_id, pairing_code, pairing_expires_at,
                approved_by_device_id, approval_signature, approved_at,
                revoked_by_device_id, revoked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'trusted', ?, '', NULL, ?, 'vault-reset', ?, '', NULL, ?, ?)
            """,
            (
                user_id,
                device_id,
                device_name,
                platform,
                sign_pub_key,
                enc_pub_key,
                key_fingerprint,
                new_vault_id,
                device_id,
                now,
                now,
                now,
            ),
        )
    vault = get_vault(user_id)
    dev = get_device(user_id, device_id)
    assert vault is not None and dev is not None
    return vault, dev
