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
from infra.sqlite import after_commit, get_conn, transaction
from .hybrid_store import invalidate_conversation_meta_cache
from .message import canonical_identity_prefix


class InheritedProtectedSummary(ValueError):
    def __init__(self, state: dict[str, Any] | None) -> None:
        super().__init__("inherited_protected_summary")
        self.state = state


def _inherited_protected_summary(text: str, user_id: str, conversation_id: str) -> bool:
    from ..agent_run_crypto import protected_summary_run_id
    from . import run_boundary

    run_id = protected_summary_run_id(text)
    if run_id is None:
        return False
    run_boundary.init_schema()
    return get_conn().execute(
        "SELECT 1 FROM conversation_run_boundaries WHERE run_id=? AND user_id=? AND conversation_id<>?",
        (run_id, user_id, conversation_id),
    ).fetchone() is not None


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
    from ..agent_run_crypto import open_summary

    if row["summary_id"] and _inherited_protected_summary(row["summary_text"], user_id, conversation_id):
        raise InheritedProtectedSummary(state)
    active = CompactionRecord(id=row["summary_id"],
        summary_text=open_summary(row["summary_text"], user_id, conversation_id, row["summary_id"]),
        covers_exclusive_end=row["covers_exclusive_end"], created_at=row["created_at"],
        supersedes=row["supersedes"]) if row["summary_id"] else None
    if state is not None and state.get("active_summary_id") != (active.id if active else None):
        raise ValueError("context_policy_missing_active_summary")
    return state, active


def load_record(user_id: str, conversation_id: str, summary_id: str) -> CompactionRecord | None:
    """An archived summary of an owned conversation (fallback checkpoints)."""
    row = get_conn().execute(
        """SELECT s.id, s.summary_text, s.covers_exclusive_end, s.supersedes, s.created_at
           FROM compactions s JOIN conversations c ON c.id=s.conversation_id
           WHERE s.id=? AND s.conversation_id=? AND c.user_id=?""",
        (summary_id, conversation_id, user_id),
    ).fetchone()
    if row is None or _inherited_protected_summary(row["summary_text"], user_id, conversation_id):
        return None
    from ..agent_run_crypto import open_summary

    return CompactionRecord(id=row["id"],
        summary_text=open_summary(row["summary_text"], user_id, conversation_id, row["id"]),
        covers_exclusive_end=row["covers_exclusive_end"], created_at=row["created_at"],
        supersedes=row["supersedes"])


def canonical_rows(conversation_id: str) -> tuple[int, ...]:
    """Ordered row versions. Canonical body writes replace the SQLite row."""
    rows = get_conn().execute(
        "SELECT rowid FROM messages WHERE conversation_id=? AND is_canonical=1 ORDER BY msg_index",
        (conversation_id,),
    )
    return tuple(int(row[0]) for row in rows)


def compare_and_swap(user_id: str, conversation_id: str, expected_projection_id: str | None,
                     state: dict[str, Any], record: CompactionRecord | None = None,
                     expected_latest_run_id: str | None = None,
                     expected_history_rows: tuple[int, ...] | None = None,
                     expected_prefix_ids: list[str] | None = None) -> bool:
    """Commit ``state`` (and ``record``) iff the generation is still ``expected_projection_id``.

    ``expected_prefix_ids``: the ordered canonical ids a new summary was generated
    from. Ids change whenever model-visible content changes, so equality inside this
    transaction proves the covered prefix is unchanged; the tail may differ."""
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
        if expected_history_rows is not None and canonical_rows(conversation_id) != expected_history_rows:
            return False
        if expected_prefix_ids is not None and canonical_identity_prefix(
                conversation_id, owner_id=user_id, count=len(expected_prefix_ids),
                connection=conn) != list(expected_prefix_ids):
            return False
        if record is not None:
            if record.id != state["active_summary_id"] or record.covers_exclusive_end != state["tail_start"]:
                raise ValueError("context_policy_record_mismatch")
            from ..agent_run_crypto import seal_summary

            summary_text = seal_summary(record.summary_text, user_id, conversation_id, record.id)
            conn.execute(
                "INSERT INTO compactions(id, conversation_id, summary_text, covers_exclusive_end, supersedes, created_at) VALUES(?,?,?,?,?,?)",
                (record.id, conversation_id, summary_text, record.covers_exclusive_end, record.supersedes, time.time()),
            )
        active = state.get("active_summary_id")
        if active and not conn.execute("SELECT 1 FROM compactions WHERE conversation_id=? AND id=?",
                                       (conversation_id, active)).fetchone():
            raise ValueError("context_policy_missing_active_summary")
        meta[STATE_KEY] = state
        conn.execute("UPDATE conversations SET meta_json=?, active_context_summary_id=? WHERE id=? AND user_id=?",
                     (json.dumps(meta, ensure_ascii=False), active, conversation_id, user_id))
    def invalidate() -> None:
        try:
            invalidate_conversation_meta_cache(conversation_id)
        except Exception:
            # SQLite has committed. Request restoration reads that authority.
            pass

    after_commit(invalidate)
    return True
