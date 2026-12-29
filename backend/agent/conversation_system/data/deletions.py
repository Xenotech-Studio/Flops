"""Durable SQLite deletion-intent state machine (tombstone & fencing) for conversations.

Guarantees cross-store recoverability between Flops SQLite/Redis and FlowDoc:
- A deletion batch (`primary_cid` + optional cascaded children) is committed into
  `pending_conversation_deletions` in a SINGLE atomic SQLite transaction BEFORE any
  FlowDoc mutation happens.
- Once committed, every conversation in the batch is durably fenced in `deleting`
  state (no new chat_v2 runs, no new send_queue, no new subagent children, no new
  draft folder/doc writes, no fork, immediately excluded from other conversations'
  draft visibility, and explicitly surfaced as `deleting=True` in conversation APIs).
- Each conversation records `flowdoc_cleaned = 1` only after its FlowDoc draft area
  is verified empty/removed via atomic WATCH+MULTI/EXEC chunked `batch-delete`.
- Rows are removed from `pending_conversation_deletions` only after final SQLite +
  Redis purge succeeds; crashes, cancellations, network errors, or SQLite failures
  are automatically converged by the background recovery worker and remain idempotently
  resumable on user retry or server restart.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Set

from infra.sqlite import _ensure_columns, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包数据层共用列迁移

TABLE_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS pending_conversation_deletions (
        conversation_id  TEXT PRIMARY KEY,
        batch_id         TEXT NOT NULL,
        primary_cid      TEXT NOT NULL,
        user_id          TEXT NOT NULL,
        delete_drafts    INTEGER NOT NULL DEFAULT 1,
        flowdoc_cleaned  INTEGER NOT NULL DEFAULT 0,
        attempts         INTEGER NOT NULL DEFAULT 0,
        next_retry_at    REAL NOT NULL DEFAULT 0,
        last_error       TEXT,
        lease_owner      TEXT,
        lease_until      REAL NOT NULL DEFAULT 0,
        created_at       REAL NOT NULL,
        updated_at       REAL NOT NULL
    )
    """,
)

# Indexes referencing columns migrated by `ensure_columns` MUST only be created AFTER
# `ensure_columns(conn)` runs; otherwise an older pre-existing SQLite table missing
# `next_retry_at` crashes startup with `OperationalError: no such column: next_retry_at`.
INDEX_SCHEMA: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_pending_conv_del_batch ON pending_conversation_deletions(batch_id)",
    "CREATE INDEX IF NOT EXISTS idx_pending_conv_del_user ON pending_conversation_deletions(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_pending_conv_del_retry ON pending_conversation_deletions(next_retry_at)",
)

SCHEMA: tuple[str, ...] = TABLE_SCHEMA

_EXTRA_COLUMNS: dict[str, str] = {
    "attempts": "INTEGER NOT NULL DEFAULT 0",
    "next_retry_at": "REAL NOT NULL DEFAULT 0",
    "lease_owner": "TEXT",
    "lease_until": "REAL NOT NULL DEFAULT 0",
}


class DeletionBatchConflictError(RuntimeError):
    """Raised when a cascaded target is already owned by another active deletion batch."""

    def __init__(self, message: str, *, conflicting_cids: Optional[List[str]] = None) -> None:
        super().__init__(message)
        self.conflicting_cids: List[str] = list(conflicting_cids or [])

_schema_lock = threading.Lock()
_initialized_conn_ids: Set[int] = set()


def ensure_columns(conn: Any) -> None:
    _ensure_columns(conn, "pending_conversation_deletions", _EXTRA_COLUMNS)
    for stmt in INDEX_SCHEMA:
        conn.execute(stmt)


def init_schema() -> None:
    conn = get_conn()
    with _schema_lock:
        for stmt in TABLE_SCHEMA:
            conn.execute(stmt)
        ensure_columns(conn)
        conn.commit()
        _initialized_conn_ids.add(id(conn))


def _ensure_schema() -> None:
    conn = get_conn()
    cid = id(conn)
    if cid in _initialized_conn_ids:
        return
    init_schema()


def _row_to_item(row: Any) -> Dict[str, Any]:
    return {
        "conversation_id": str(row["conversation_id"]),
        "batch_id": str(row["batch_id"]),
        "primary_cid": str(row["primary_cid"]),
        "user_id": str(row["user_id"]),
        "delete_drafts": bool(row["delete_drafts"]),
        "flowdoc_cleaned": bool(row["flowdoc_cleaned"]),
        "attempts": int(row["attempts"] or 0),
        "next_retry_at": float(row["next_retry_at"] or 0.0),
        "last_error": str(row["last_error"]) if row["last_error"] is not None else None,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _pack_batch(rows: List[Any]) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    items = [_row_to_item(r) for r in rows]
    # Order children before primary_cid so final purge removes children first.
    primary_cid = items[0]["primary_cid"]
    items.sort(key=lambda x: (1 if x["conversation_id"] == primary_cid else 0, x["conversation_id"]))
    return {
        "batch_id": items[0]["batch_id"],
        "primary_cid": primary_cid,
        "user_id": items[0]["user_id"],
        "delete_drafts": any(x["delete_drafts"] for x in items),
        "items": items,
    }


def is_conversation_deleting(conversation_id: str, *, user_id: Optional[str] = None) -> bool:
    cid = str(conversation_id or "").strip()
    if not cid:
        return False
    _ensure_schema()
    conn = get_conn()
    if user_id is None:
        row = conn.execute(
            "SELECT 1 FROM pending_conversation_deletions WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM pending_conversation_deletions WHERE conversation_id = ? AND user_id = ?",
            (cid, str(user_id).strip()),
        ).fetchone()
    return row is not None


def get_deleting_info(user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    uid = str(user_id or "").strip()
    cid = str(conversation_id or "").strip()
    if not uid or not cid:
        return None
    _ensure_schema()
    row = get_conn().execute(
        "SELECT * FROM pending_conversation_deletions WHERE conversation_id = ? AND user_id = ?",
        (cid, uid),
    ).fetchone()
    return _row_to_item(row) if row is not None else None


def list_deleting_map(user_id: str) -> Dict[str, Dict[str, Any]]:
    uid = str(user_id or "").strip()
    if not uid:
        return {}
    _ensure_schema()
    rows = get_conn().execute(
        "SELECT * FROM pending_conversation_deletions WHERE user_id = ?",
        (uid,),
    ).fetchall()
    return {str(r["conversation_id"]): _row_to_item(r) for r in rows}


def list_deleting_conversation_ids(user_id: str) -> Set[str]:
    uid = str(user_id or "").strip()
    if not uid:
        return set()
    _ensure_schema()
    rows = get_conn().execute(
        "SELECT conversation_id FROM pending_conversation_deletions WHERE user_id = ?",
        (uid,),
    ).fetchall()
    return {str(r["conversation_id"]) for r in rows}


def get_pending_batch_for_conversation(
    user_id: str, conversation_id: str
) -> Optional[Dict[str, Any]]:
    uid = str(user_id or "").strip()
    cid = str(conversation_id or "").strip()
    if not uid or not cid:
        return None
    _ensure_schema()
    conn = get_conn()
    row = conn.execute(
        "SELECT batch_id FROM pending_conversation_deletions WHERE conversation_id = ? AND user_id = ?",
        (cid, uid),
    ).fetchone()
    if row is None:
        return None
    batch_id = str(row["batch_id"])
    rows = conn.execute(
        "SELECT * FROM pending_conversation_deletions WHERE batch_id = ? AND user_id = ?",
        (batch_id, uid),
    ).fetchall()
    return _pack_batch(list(rows))


def begin_deletion_batch(
    user_id: str,
    primary_cid: str,
    target_cids: Iterable[str],
    *,
    delete_drafts: bool = True,
) -> Dict[str, Any]:
    """Atomically commit a durable `deleting` tombstone batch in SQLite.

    Idempotent: if `primary_cid` is already part of an active deletion batch for `user_id`,
    returns that existing batch (preserving any already-cleaned flags).
    """
    uid = str(user_id or "").strip()
    prim = str(primary_cid or "").strip()
    if not uid or not prim:
        raise ValueError("user_id and primary_cid are required")
    ordered: List[str] = []
    seen: Set[str] = set()
    for raw in (prim, *target_cids):
        cid = str(raw or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            ordered.append(cid)

    _ensure_schema()
    now = time.time()
    new_batch_id = uuid.uuid4().hex
    # Reserve the writer before reading: a stale WAL snapshot cannot upgrade on INSERT.
    with transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT batch_id, user_id FROM pending_conversation_deletions WHERE conversation_id = ?",
            (prim,),
        ).fetchone()
        if existing is not None:
            if str(existing["user_id"]) != uid:
                raise PermissionError("Conversation deletion belongs to another user")
            rows = conn.execute(
                "SELECT * FROM pending_conversation_deletions WHERE batch_id = ? AND user_id = ?",
                (str(existing["batch_id"]), uid),
            ).fetchall()
            packed = _pack_batch(list(rows))
            assert packed is not None
            return packed

        del_flag = 1 if delete_drafts else 0
        cleaned_init = 0 if delete_drafts else 1
        for cid in ordered:
            other = conn.execute(
                "SELECT user_id, batch_id FROM pending_conversation_deletions WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
            if other is not None:
                if str(other["user_id"]) != uid:
                    raise PermissionError("Target conversation deletion belongs to another user")
                if str(other["batch_id"]) != new_batch_id:
                    raise DeletionBatchConflictError(
                        f"Target conversation {cid} is already being deleted in another batch",
                        conflicting_cids=[cid],
                    )
                continue
            conn.execute(
                """
                INSERT INTO pending_conversation_deletions (
                    conversation_id, batch_id, primary_cid, user_id,
                    delete_drafts, flowdoc_cleaned, attempts, next_retry_at,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, NULL, ?, ?)
                """,
                (cid, new_batch_id, prim, uid, del_flag, cleaned_init, now, now),
            )
        rows = conn.execute(
            "SELECT * FROM pending_conversation_deletions WHERE batch_id = ? AND user_id = ?",
            (new_batch_id, uid),
        ).fetchall()
        packed = _pack_batch(list(rows))
        assert packed is not None
        return packed


def enroll_additional_targets(
    user_id: str,
    batch_id: str,
    primary_cid: str,
    extra_cids: Iterable[str],
    *,
    delete_drafts: bool = True,
) -> Dict[str, Any]:
    """Enroll late-discovered cascaded children into an already-frozen batch BEFORE FlowDoc cleanup."""
    uid = str(user_id or "").strip()
    bid = str(batch_id or "").strip()
    prim = str(primary_cid or "").strip()
    _ensure_schema()
    now = time.time()
    del_flag = 1 if delete_drafts else 0
    cleaned_init = 0 if delete_drafts else 1
    with transaction() as conn:
        for raw in extra_cids:
            cid = str(raw or "").strip()
            if not cid:
                continue
            existing = conn.execute(
                "SELECT user_id, batch_id FROM pending_conversation_deletions WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
            if existing is not None:
                if str(existing["user_id"]) != uid:
                    raise PermissionError("Target conversation deletion belongs to another user")
                if str(existing["batch_id"]) != bid:
                    raise DeletionBatchConflictError(
                        f"Target conversation {cid} is already being deleted in another batch",
                        conflicting_cids=[cid],
                    )
                continue
            conn.execute(
                """
                INSERT INTO pending_conversation_deletions (
                    conversation_id, batch_id, primary_cid, user_id,
                    delete_drafts, flowdoc_cleaned, attempts, next_retry_at,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, NULL, ?, ?)
                """,
                (cid, bid, prim, uid, del_flag, cleaned_init, now, now),
            )
        rows = conn.execute(
            "SELECT * FROM pending_conversation_deletions WHERE batch_id = ? AND user_id = ?",
            (bid, uid),
        ).fetchall()
        packed = _pack_batch(list(rows))
        assert packed is not None
        return packed


def abort_unstarted_batch(user_id: str, batch_id: str) -> bool:
    """Abort a freshly-created tombstone batch ONLY if zero items have started/completed FlowDoc cleanup.

    Used strictly when post-fence Redis re-check discovers a late unupgraded encrypted child
    under `cascade=False` BEFORE any FlowDoc mutation occurs.
    """
    uid = str(user_id or "").strip()
    bid = str(batch_id or "").strip()
    if not uid or not bid:
        return False
    _ensure_schema()
    with transaction() as conn:
        cleaned_row = conn.execute(
            """
            SELECT 1 FROM pending_conversation_deletions
             WHERE batch_id = ? AND user_id = ? AND delete_drafts = 1 AND flowdoc_cleaned = 1
            """,
            (bid, uid),
        ).fetchone()
        if cleaned_row is not None:
            return False
        cur = conn.execute(
            "DELETE FROM pending_conversation_deletions WHERE batch_id = ? AND user_id = ?",
            (bid, uid),
        )
        return cur.rowcount > 0


def mark_flowdoc_cleaned(user_id: str, conversation_id: str) -> None:
    uid = str(user_id or "").strip()
    cid = str(conversation_id or "").strip()
    if not uid or not cid:
        return
    _ensure_schema()
    now = time.time()
    with transaction() as conn:
        conn.execute(
            """
            UPDATE pending_conversation_deletions
               SET flowdoc_cleaned = 1, last_error = NULL, next_retry_at = 0, updated_at = ?
             WHERE conversation_id = ? AND user_id = ?
            """,
            (now, cid, uid),
        )


def record_deletion_error(
    user_id: str,
    conversation_id: str,
    error: str,
    *,
    backoff_sec: Optional[float] = None,
) -> None:
    uid = str(user_id or "").strip()
    cid = str(conversation_id or "").strip()
    if not uid or not cid:
        return
    _ensure_schema()
    now = time.time()
    msg = str(error or "")[:1000]
    with transaction() as conn:
        row = conn.execute(
            "SELECT attempts FROM pending_conversation_deletions WHERE conversation_id = ? AND user_id = ?",
            (cid, uid),
        ).fetchone()
        prev_attempts = int(row["attempts"] or 0) if row is not None else 0
        next_attempts = prev_attempts + 1
        delay = float(backoff_sec) if backoff_sec is not None else float(min(300, 5 * (2 ** min(next_attempts - 1, 6))))
        conn.execute(
            """
            UPDATE pending_conversation_deletions
               SET attempts = ?, next_retry_at = ?, last_error = ?, updated_at = ?
             WHERE conversation_id = ? AND user_id = ?
            """,
            (next_attempts, now + max(0.0, delay), msg, now, cid, uid),
        )


def complete_deletion_item(user_id: str, conversation_id: str) -> None:
    uid = str(user_id or "").strip()
    cid = str(conversation_id or "").strip()
    if not uid or not cid:
        return
    _ensure_schema()
    with transaction() as conn:
        conn.execute(
            "DELETE FROM pending_conversation_deletions WHERE conversation_id = ? AND user_id = ?",
            (cid, uid),
        )


def try_acquire_batch_lease(
    user_id: str,
    batch_id: str,
    owner_id: str,
    *,
    ttl_sec: float = 60.0,
    now: Optional[float] = None,
) -> bool:
    """Cross-process SQLite lease for a deletion batch (prevents multi-worker duplicate execution).

    Returns True iff this worker now holds the lease for all remaining rows in `batch_id`.
    If another OS process holds a live lease (`lease_until > now`), returns False immediately.
    """
    uid = str(user_id or "").strip()
    bid = str(batch_id or "").strip()
    oid = str(owner_id or "").strip()
    if not uid or not bid or not oid:
        return False
    _ensure_schema()
    # Reserve the writer before checking ownership; lock wait must not consume the lease.
    with transaction(immediate=True) as conn:
        ts = float(now) if now is not None else time.time()
        lease_until = ts + max(1.0, float(ttl_sec))
        busy = conn.execute(
            """
            SELECT 1 FROM pending_conversation_deletions
             WHERE batch_id = ? AND user_id = ?
               AND lease_owner IS NOT NULL AND lease_owner != ?
               AND lease_until > ?
             LIMIT 1
            """,
            (bid, uid, oid, ts),
        ).fetchone()
        if busy is not None:
            return False
        cur = conn.execute(
            """
            UPDATE pending_conversation_deletions
               SET lease_owner = ?, lease_until = ?
             WHERE batch_id = ? AND user_id = ?
            """,
            (oid, lease_until, bid, uid),
        )
        return cur.rowcount > 0


def release_batch_lease(user_id: str, batch_id: str, owner_id: str) -> None:
    uid = str(user_id or "").strip()
    bid = str(batch_id or "").strip()
    oid = str(owner_id or "").strip()
    if not uid or not bid or not oid:
        return
    _ensure_schema()
    with transaction() as conn:
        conn.execute(
            """
            UPDATE pending_conversation_deletions
               SET lease_owner = NULL, lease_until = 0
             WHERE batch_id = ? AND user_id = ? AND lease_owner = ?
            """,
            (bid, uid, oid),
        )


def list_all_pending_batches(
    *, due_only: bool = False, now: Optional[float] = None
) -> List[Dict[str, Any]]:
    _ensure_schema()
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM pending_conversation_deletions ORDER BY created_at ASC, conversation_id ASC"
    ).fetchall()
    by_batch: Dict[str, List[Any]] = {}
    order: List[str] = []
    for r in rows:
        bid = str(r["batch_id"])
        if bid not in by_batch:
            by_batch[bid] = []
            order.append(bid)
        by_batch[bid].append(r)
    ts = float(now) if now is not None else time.time()
    out: List[Dict[str, Any]] = []
    for bid in order:
        packed = _pack_batch(by_batch[bid])
        if packed is None:
            continue
        if due_only:
            # Batch is due if all unfinished items have next_retry_at <= ts
            if any(float(it["next_retry_at"]) > ts for it in packed["items"]):
                continue
        out.append(packed)
    return out
