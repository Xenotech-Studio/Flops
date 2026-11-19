"""Atomic context-generation persistence; canonical message rows are never written.

The existing conversation meta field holds projection decisions, and compactions
holds summaries. Both and the old active-summary field change in one SQLite CAS
transaction. Redis is a disposable cache, never the generation's source of truth.
"""
from __future__ import annotations

import json
import time
from typing import Any

from flops_agent.engine.stable_compaction import STATE_KEY
from flops_agent.seams.compaction_store import CompactionRecord
from infra.sqlite import get_conn, transaction
from .hybrid_store import invalidate_conversation_meta_cache


def load(user_id: str, conversation_id: str) -> tuple[dict[str, Any] | None, CompactionRecord | None]:
    row = get_conn().execute(
        """SELECT c.meta_json, c.active_context_summary_id, s.id AS summary_id,
                  s.summary_text, s.covers_exclusive_end, s.supersedes, s.created_at
           FROM conversations c LEFT JOIN compactions s
             ON s.conversation_id=c.id AND s.id=COALESCE(
                json_extract(c.meta_json, '$.context_projection_state_v1.active_summary_id'),
                c.active_context_summary_id)
           WHERE c.id=? AND c.user_id=?""", (conversation_id, user_id),
    ).fetchone()
    if row is None:
        raise ValueError("context_policy_conversation_not_owned_or_missing")
    meta = json.loads(row["meta_json"] or "{}")
    state = meta.get(STATE_KEY)
    active = CompactionRecord(id=row["summary_id"], summary_text=row["summary_text"],
        covers_exclusive_end=row["covers_exclusive_end"], created_at=row["created_at"],
        supersedes=row["supersedes"]) if row["summary_id"] else None
    if state is not None and state.get("active_summary_id") != (active.id if active else None):
        raise ValueError("context_policy_missing_active_summary")
    return state, active


def compare_and_swap(user_id: str, conversation_id: str, expected_projection_id: str | None,
                     state: dict[str, Any], record: CompactionRecord | None = None,
                     expected_latest_run_id: str | None = None) -> bool:
    with transaction() as conn:
        # Acquire SQLite's writer lock before reading the version (BEGIN is deferred).
        conn.execute("UPDATE conversations SET id=id WHERE id=? AND user_id=?", (conversation_id, user_id))
        row = conn.execute("SELECT meta_json FROM conversations WHERE id=? AND user_id=?",
                           (conversation_id, user_id)).fetchone()
        if row is None:
            raise ValueError("context_policy_conversation_not_owned_or_missing")
        meta = json.loads(row["meta_json"] or "{}")
        previous: dict[str, Any] = meta.get(STATE_KEY) or {}
        if previous.get("projection_id") != expected_projection_id:
            return False
        if expected_latest_run_id is not None:
            latest_run = conn.execute(
                """SELECT run_id FROM conversation_run_boundaries
                     WHERE user_id=? AND conversation_id=?
                     ORDER BY created_at DESC, run_id DESC LIMIT 1""",
                (user_id, conversation_id),
            ).fetchone()
            if latest_run is None or latest_run["run_id"] != expected_latest_run_id:
                return False
        if record is not None:
            if record.id != state["active_summary_id"] or record.covers_exclusive_end != state["tail_start"]:
                raise ValueError("context_policy_record_mismatch")
            conn.execute(
                "INSERT INTO compactions(id, conversation_id, summary_text, covers_exclusive_end, supersedes, created_at) VALUES(?,?,?,?,?,?)",
                (record.id, conversation_id, record.summary_text, record.covers_exclusive_end, record.supersedes, time.time()),
            )
        active = state.get("active_summary_id")
        if active and not conn.execute("SELECT 1 FROM compactions WHERE conversation_id=? AND id=?",
                                       (conversation_id, active)).fetchone():
            raise ValueError("context_policy_missing_active_summary")
        meta[STATE_KEY] = state
        conn.execute("UPDATE conversations SET meta_json=?, active_context_summary_id=? WHERE id=? AND user_id=?",
                     (json.dumps(meta, ensure_ascii=False), active, conversation_id, user_id))
    try:
        invalidate_conversation_meta_cache(conversation_id)
    except Exception:
        # SQLite has committed. Request restoration always reads that authority;
        # a disposable cache outage cannot turn this into a half-generation.
        pass
    return True
