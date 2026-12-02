"""Durable, content-free canonical-history boundary for each conversation run."""
from __future__ import annotations

import threading
import time
from typing import Any, Sequence, cast

from flops_agent.engine.stable_compaction import history_digest
from infra.sqlite import get_conn, transaction

TABLE_NAME = "conversation_run_boundaries"
SCHEMA_VERSION = 1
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
                created_at REAL NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_boundary_latest ON conversation_run_boundaries(user_id, conversation_id, created_at DESC)")
        _schema_ready = True


def _identity_prefix(
    messages: Sequence[dict[str, Any]],
    end: int,
    *,
    user_id: str = "",
    conversation_id: str = "",
) -> list[dict[str, Any]]:
    """Hash identities/order only; no body is persisted or returned."""
    if end <= 0:
        return []
    win_start = int(getattr(messages, "window_start", 0) or 0)
    if win_start > 0 and conversation_id:
        from . import message as message_data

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
    return [{"_msg_id": m.get("_msg_id"), "_msg_index": m.get("_msg_index"),
             "role": m.get("role"), "run_id": m.get("run_id")} for m in messages[:end]]


def record(*, user_id: str, conversation_id: str, run_id: str,
           messages: Sequence[dict[str, Any]], start_exclusive_end: int,
           trigger_kind: str) -> dict[str, Any]:
    init_schema()
    end = int(start_exclusive_end)
    if end < 0 or end > len(messages):
        raise ValueError("run_boundary_out_of_range")
    prefix = _identity_prefix(messages, end, user_id=user_id, conversation_id=conversation_id)
    last_id = str(prefix[-1].get("_msg_id") or "") if prefix else None
    digest = history_digest(prefix)
    with transaction() as conn:
        existing = conn.execute("SELECT * FROM conversation_run_boundaries WHERE run_id=?", (run_id,)).fetchone()
        if existing is not None:
            row = dict(existing)
            if (row["user_id"] != user_id or row["conversation_id"] != conversation_id
                    or int(row["start_exclusive_end"]) != end
                    or row["prefix_history_sha256"] != digest):
                raise ValueError("run_boundary_identity_conflict")
            return row
        conn.execute("""
            INSERT INTO conversation_run_boundaries(
                run_id,schema_version,user_id,conversation_id,start_exclusive_end,
                prefix_last_msg_id,prefix_history_sha256,trigger_kind,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
        """, (run_id, SCHEMA_VERSION, user_id, conversation_id, end, last_id,
              digest, trigger_kind, time.time()))
    return get(run_id, user_id=user_id, conversation_id=conversation_id) or {}


def get(run_id: str, *, user_id: str, conversation_id: str) -> dict[str, Any] | None:
    init_schema()
    row = get_conn().execute(
        "SELECT * FROM conversation_run_boundaries WHERE run_id=? AND user_id=? AND conversation_id=?",
        (run_id, user_id, conversation_id),
    ).fetchone()
    return dict(row) if row is not None else None


def latest(*, user_id: str, conversation_id: str) -> dict[str, Any] | None:
    init_schema()
    row = get_conn().execute("""
        SELECT * FROM conversation_run_boundaries
         WHERE user_id=? AND conversation_id=?
         ORDER BY created_at DESC, run_id DESC LIMIT 1
    """, (user_id, conversation_id)).fetchone()
    return dict(row) if row is not None else None


class BoundaryUnavailable(ValueError):
    """A fixed reason why the latest run's boundary cannot be used."""


def resolve_latest(*, user_id: str, conversation_id: str,
                   messages: Sequence[dict[str, Any]]) -> dict[str, Any]:
    row = latest(user_id=user_id, conversation_id=conversation_id)
    if row is None:
        raise BoundaryUnavailable("extreme_run_boundary_unavailable")
    end = int(row["start_exclusive_end"])
    if end < 0 or end > len(messages):
        raise BoundaryUnavailable("extreme_run_boundary_stale")
    prefix = _identity_prefix(messages, end, user_id=user_id, conversation_id=conversation_id)
    last_id = str(prefix[-1].get("_msg_id") or "") if prefix else None
    if last_id != row["prefix_last_msg_id"] or history_digest(prefix) != row["prefix_history_sha256"]:
        raise BoundaryUnavailable("extreme_run_boundary_stale")
    return row
