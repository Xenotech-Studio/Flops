"""Durable, content-free canonical-history boundary for each conversation run.

Schema v2 records an O(1) atomic DB-anchored proof ``(start_exclusive_end,
prefix_last_msg_id, prefix_last_storage_index, recorded_prefix_epoch)`` without
scanning the historical prefix. Verification combines ``conversations.prefix_epoch``
with ``conversation_prefix_cuts`` (per-epoch minimum mutated storage slot) and an
O(1) PK slot check, handling pure appends, position gaps, post-boundary edits,
mid-prefix rewrites/truncations, and concurrent writers cleanly.

Legacy schema v1 rows remain readable on ``resolve_latest`` for safe upgrades,
but v2 never writes or trusts the old role-only ``history_digest`` as a whole-
prefix identity proof.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, Callable, Sequence, cast

from flops_agent.engine.stable_compaction import digest as _stable_digest, history_digest
from infra.sqlite import _ensure_columns, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
from . import message as message_data

TABLE_NAME = "conversation_run_boundaries"
SCHEMA_VERSION = 2
_schema_lock = threading.Lock()
_schema_ready = False


def init_schema() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversation_run_boundaries (
                run_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                start_exclusive_end INTEGER NOT NULL,
                prefix_last_msg_id TEXT,
                prefix_history_sha256 TEXT NOT NULL,
                trigger_kind TEXT NOT NULL,
                created_at REAL NOT NULL,
                prefix_last_storage_index INTEGER,
                recorded_prefix_epoch INTEGER
            )
        """)
        # Additive nullable columns on the small run-boundary table: metadata-only O(1) in SQLite.
        _ensure_columns(conn, TABLE_NAME, {
            "prefix_last_storage_index": "INTEGER",
            "recorded_prefix_epoch": "INTEGER",
        })
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_run_boundary_latest "
            "ON conversation_run_boundaries(user_id, conversation_id, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_run_boundary_latest_v2 "
            "ON conversation_run_boundaries(user_id, conversation_id, created_at DESC, run_id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_run_boundary_conv_id "
            "ON conversation_run_boundaries(conversation_id)"
        )
        _schema_ready = True


def _identity_prefix(
    messages: Sequence[dict[str, Any]],
    end: int,
    *,
    user_id: str = "",
    conversation_id: str = "",
) -> list[dict[str, Any]]:
    """Cold-path identity metadata prefix used ONLY for legacy schema v1 compatibility."""
    if end <= 0:
        return []
    win_start = int(getattr(messages, "window_start", 0) or 0)
    if win_start > 0 and conversation_id:
        prefix_end = min(end, win_start)
        identities: list[dict[str, Any]] = []
        for batch in message_data.iter_canonical_boundary_identities(
            conversation_id,
            end_count=prefix_end,
            owner_id=user_id,
        ):
            identities.extend(batch)
        if end > win_start:
            raw_at = getattr(messages, "raw_at", None)
            for idx in range(win_start, end):
                m: dict[str, Any] = cast(dict[str, Any], raw_at(idx)) if callable(raw_at) else messages[idx]
                identities.append({
                    "_msg_id": m.get("_msg_id"),
                    "_msg_index": m.get("_msg_index"),
                    "role": m.get("role"),
                    "run_id": m.get("run_id"),
                })
        return identities
    return [
        {
            "_msg_id": m.get("_msg_id"),
            "_msg_index": m.get("_msg_index"),
            "role": m.get("role"),
            "run_id": m.get("run_id"),
        }
        for m in messages[:end]
    ]


def _exact_identity_digest(messages: Sequence[dict[str, Any]], end: int) -> str:
    """True identity/order digest for unpersisted in-memory sequences (includes _msg_id, _msg_index, role, run_id)."""
    if end <= 0:
        return _stable_digest([])
    return _stable_digest([
        [m.get("_msg_id"), m.get("_msg_index"), m.get("role"), m.get("run_id")]
        for m in messages[:end]
    ])


def _is_bound_sequence(messages: Sequence[dict[str, Any]], conversation_id: str, user_id: str) -> bool:
    checker = getattr(messages, "is_bound_to", None)
    if callable(checker):
        return bool(checker(conversation_id, user_id))
    return False


def _seq_msg_id_at_if_loaded(messages: Sequence[dict[str, Any]], idx: int) -> tuple[bool, str | None]:
    """Return ``(is_loaded, msg_id)`` without triggering cache-miss I/O on windowed sequences."""
    if idx < 0:
        return True, None
    win_start = int(getattr(messages, "window_start", 0) or 0)
    raw_at = getattr(messages, "raw_at", None)
    if win_start > 0 and callable(raw_at):
        point_indices = cast(Sequence[int], getattr(messages, "point_cache_indices", ()) or ())
        if idx >= win_start or idx in point_indices:
            msg = cast(dict[str, Any], raw_at(idx))
            return True, str(msg.get("_msg_id") or "")
        return False, None
    msg = cast(dict[str, Any], raw_at(idx)) if callable(raw_at) else messages[idx]
    return True, str(msg.get("_msg_id") or "")


def _resolve_db_anchor_in_tx(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    conversation_id: str,
    messages: Sequence[dict[str, Any]],
    end: int,
) -> tuple[bool, str | None, int | None, int | None]:
    """Resolve an O(1) DB-anchored boundary ``(db_anchored, last_id, last_storage_index, prefix_epoch)``."""
    head = message_data.load_head_state(conversation_id, owner_id=user_id, connection=conn)
    if head is None or end > head.canonical_count:
        return False, None, None, None

    is_bound = _is_bound_sequence(messages, conversation_id, user_id)
    if end == 0:
        return True, None, -1, head.prefix_epoch

    if end == head.canonical_count and head.leaf_msg_id is not None:
        slot_id = head.leaf_msg_id
        slot_pos = head.leaf_storage_index
    else:
        slot = message_data.canonical_slot_at_logical_index(
            conversation_id,
            end - 1,
            owner_id=user_id,
            canonical_count=head.canonical_count,
            connection=conn,
        )
        if slot is None:
            return False, None, None, None
        slot_id, slot_pos = slot

    if is_bound:
        delta_fn = cast(Callable[[], Any] | None, getattr(messages, "delta", None))
        if callable(delta_fn):
            delta = delta_fn()
            if int(delta.tail_cut) < end or any(int(i) < end for i in delta.overlay_indices):
                raise ValueError("run_boundary_unpersisted_prefix")
        base_head = cast(message_data.HistoryHead | None, getattr(messages, "base_head", None))
        if base_head is not None and not message_data.is_prefix_intact_since(
            conversation_id,
            from_prefix_epoch=base_head.prefix_epoch,
            to_prefix_epoch=head.prefix_epoch,
            last_storage_index=slot_pos,
            connection=conn,
        ):
            raise ValueError("run_boundary_prefix_diverged")
        loaded, mem_last_id = _seq_msg_id_at_if_loaded(messages, end - 1)
        if loaded and mem_last_id != slot_id:
            raise ValueError("run_boundary_prefix_diverged")
        return True, slot_id, slot_pos, head.prefix_epoch

    # Unbound plain sequence: treat as DB-anchored only when it matches persisted history's
    # boundary identity; otherwise fall back to exact in-memory identity digest (e.g., unit tests).
    loaded, mem_last_id = _seq_msg_id_at_if_loaded(messages, end - 1)
    if loaded and mem_last_id == slot_id:
        return True, slot_id, slot_pos, head.prefix_epoch
    return False, None, None, None


def record(
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
    messages: Sequence[dict[str, Any]],
    start_exclusive_end: int,
    trigger_kind: str,
) -> dict[str, Any]:
    init_schema()
    end = int(start_exclusive_end)
    if end < 0 or end > len(messages):
        raise ValueError("run_boundary_out_of_range")

    with transaction(immediate=True) as conn:
        db_anchored, last_id, last_storage_index, recorded_epoch = _resolve_db_anchor_in_tx(
            conn,
            user_id=user_id,
            conversation_id=conversation_id,
            messages=messages,
            end=end,
        )
        if db_anchored:
            stored_digest = ""
        else:
            last_id = str(messages[end - 1].get("_msg_id") or "") if end > 0 else None
            last_storage_index = None
            recorded_epoch = None
            stored_digest = _exact_identity_digest(messages, end)

        existing = conn.execute(
            "SELECT * FROM conversation_run_boundaries WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if existing is not None:
            row = dict(existing)
            if (
                row["user_id"] != user_id
                or row["conversation_id"] != conversation_id
                or int(row["start_exclusive_end"]) != end
                or row["prefix_last_msg_id"] != last_id
            ):
                raise ValueError("run_boundary_identity_conflict")
            existing_ver = int(row.get("schema_version") or 1)
            if existing_ver == 1:
                prefix = _identity_prefix(messages, end, user_id=user_id, conversation_id=conversation_id)
                if history_digest(prefix) != row["prefix_history_sha256"]:
                    raise ValueError("run_boundary_identity_conflict")
                return row
            if row.get("recorded_prefix_epoch") is not None:
                ex_pos = row.get("prefix_last_storage_index")
                if (
                    not db_anchored
                    or recorded_epoch is None
                    or last_storage_index is None
                    or ex_pos is None
                    or int(ex_pos) != last_storage_index
                ):
                    raise ValueError("run_boundary_identity_conflict")
                ex_epoch = int(row["recorded_prefix_epoch"])
                lo_ep, hi_ep = (ex_epoch, recorded_epoch) if ex_epoch <= recorded_epoch else (recorded_epoch, ex_epoch)
                if not message_data.is_prefix_intact_since(
                    conversation_id,
                    from_prefix_epoch=lo_ep,
                    to_prefix_epoch=hi_ep,
                    last_storage_index=last_storage_index,
                    connection=conn,
                ):
                    raise ValueError("run_boundary_identity_conflict")
                return row
            if db_anchored or row["prefix_history_sha256"] != stored_digest:
                raise ValueError("run_boundary_identity_conflict")
            return row

        created_at = time.time()
        conn.execute(
            """
            INSERT INTO conversation_run_boundaries(
                run_id, schema_version, user_id, conversation_id, start_exclusive_end,
                prefix_last_msg_id, prefix_history_sha256, trigger_kind, created_at,
                prefix_last_storage_index, recorded_prefix_epoch
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                SCHEMA_VERSION,
                user_id,
                conversation_id,
                end,
                last_id,
                stored_digest,
                trigger_kind,
                created_at,
                last_storage_index,
                recorded_epoch,
            ),
        )
        return {
            "run_id": run_id,
            "schema_version": SCHEMA_VERSION,
            "user_id": user_id,
            "conversation_id": conversation_id,
            "start_exclusive_end": end,
            "prefix_last_msg_id": last_id,
            "prefix_history_sha256": stored_digest,
            "trigger_kind": trigger_kind,
            "created_at": created_at,
            "prefix_last_storage_index": last_storage_index,
            "recorded_prefix_epoch": recorded_epoch,
        }


def get(run_id: str, *, user_id: str, conversation_id: str) -> dict[str, Any] | None:
    init_schema()
    row = get_conn().execute(
        "SELECT * FROM conversation_run_boundaries WHERE run_id=? AND user_id=? AND conversation_id=?",
        (run_id, user_id, conversation_id),
    ).fetchone()
    return dict(row) if row is not None else None


def latest(*, user_id: str, conversation_id: str) -> dict[str, Any] | None:
    init_schema()
    row = get_conn().execute(
        """
        SELECT * FROM conversation_run_boundaries
         WHERE user_id=? AND conversation_id=?
         ORDER BY created_at DESC, run_id DESC LIMIT 1
        """,
        (user_id, conversation_id),
    ).fetchone()
    return dict(row) if row is not None else None


class BoundaryUnavailable(ValueError):
    """A fixed reason why the latest run's boundary cannot be used."""


def resolve_latest(
    *,
    user_id: str,
    conversation_id: str,
    messages: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    row = latest(user_id=user_id, conversation_id=conversation_id)
    if row is None:
        raise BoundaryUnavailable("extreme_run_boundary_unavailable")
    end = int(row["start_exclusive_end"])
    if end < 0 or end > len(messages):
        raise BoundaryUnavailable("extreme_run_boundary_stale")

    schema_ver = int(row.get("schema_version") or 1)
    expected_last_id = row.get("prefix_last_msg_id")

    # Schema v2 DB-anchored fast path: O(1) head + cut-watermark + PK slot check (zero prefix scan).
    if schema_ver >= 2 and row.get("recorded_prefix_epoch") is not None:
        head = message_data.load_head_state(conversation_id, owner_id=user_id)
        if head is None or head.canonical_count < end:
            raise BoundaryUnavailable("extreme_run_boundary_stale")
        rec_epoch = int(row["recorded_prefix_epoch"])
        raw_pos = row.get("prefix_last_storage_index")
        last_pos = int(raw_pos) if raw_pos is not None else -1
        if end > 0:
            if last_pos < 0 or not isinstance(expected_last_id, str) or not expected_last_id:
                raise BoundaryUnavailable("extreme_run_boundary_stale")
            if not message_data.is_prefix_intact_since(
                conversation_id,
                from_prefix_epoch=rec_epoch,
                to_prefix_epoch=head.prefix_epoch,
                last_storage_index=last_pos,
            ):
                raise BoundaryUnavailable("extreme_run_boundary_stale")
            actual_pos = message_data.canonical_message_slot(
                conversation_id, expected_last_id, owner_id=user_id,
            )
            if actual_pos != last_pos:
                raise BoundaryUnavailable("extreme_run_boundary_stale")
            # Cross-check caller's sequence in O(1) without scanning unloaded prefix.
            if _is_bound_sequence(messages, conversation_id, user_id):
                delta_fn = cast(Callable[[], Any] | None, getattr(messages, "delta", None))
                if callable(delta_fn):
                    delta = delta_fn()
                    if int(delta.tail_cut) < end or any(int(i) < end for i in delta.overlay_indices):
                        raise BoundaryUnavailable("extreme_run_boundary_stale")
                base_head = cast(message_data.HistoryHead | None, getattr(messages, "base_head", None))
                if base_head is not None:
                    lo_ep = min(rec_epoch, base_head.prefix_epoch)
                    hi_ep = max(rec_epoch, base_head.prefix_epoch)
                    if not message_data.is_prefix_intact_since(
                        conversation_id,
                        from_prefix_epoch=lo_ep,
                        to_prefix_epoch=hi_ep,
                        last_storage_index=last_pos,
                    ):
                        raise BoundaryUnavailable("extreme_run_boundary_stale")
            loaded, mem_last_id = _seq_msg_id_at_if_loaded(messages, end - 1)
            if loaded and mem_last_id != expected_last_id:
                raise BoundaryUnavailable("extreme_run_boundary_stale")
        return row

    # Schema v2 unbound in-memory path (unit tests with unpersisted message lists): exact identity digest.
    if schema_ver >= 2:
        last_id = str(messages[end - 1].get("_msg_id") or "") if end > 0 else None
        if last_id != expected_last_id or _exact_identity_digest(messages, end) != row["prefix_history_sha256"]:
            raise BoundaryUnavailable("extreme_run_boundary_stale")
        return row

    # Legacy schema v1 read-only compatibility (pre-upgrade rows only; never written by v2).
    prefix = _identity_prefix(messages, end, user_id=user_id, conversation_id=conversation_id)
    last_id = str(prefix[-1].get("_msg_id") or "") if prefix else None
    if last_id != expected_last_id or history_digest(prefix) != row["prefix_history_sha256"]:
        raise BoundaryUnavailable("extreme_run_boundary_stale")
    if end > 0 and isinstance(last_id, str) and last_id:
        head = message_data.load_head_state(conversation_id, owner_id=user_id)
        if head is not None and head.canonical_count > 0:
            if message_data.canonical_message_slot(conversation_id, last_id, owner_id=user_id) is None:
                raise BoundaryUnavailable("extreme_run_boundary_stale")
    return row
