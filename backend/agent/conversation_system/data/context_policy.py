"""Atomic context-generation persistence; canonical message rows are never written.

The existing conversation meta field holds projection decisions, and compactions
holds summaries. Both and the old active-summary field change in one SQLite CAS
transaction. Redis is a disposable cache, never the generation's source of truth.
"""
from __future__ import annotations

import json
import time
from typing import Any, cast

from flops_agent.engine.stable_compaction import STATE_KEY
from flops_agent.seams.compaction_store import CompactionRecord
from infra.sqlite import after_commit, get_conn, transaction
from .hybrid_store import invalidate_conversation_meta_cache
from .message import (
    canonical_identity_prefix,
    canonical_message_slot,
    canonical_slot_at_logical_index,
    is_prefix_intact_since,
    load_head_state,
)

#: Sibling key in ``conversations.meta_json`` storing the atomic O(1) prefix-epoch proof
#: for ``context_projection_state_v1`` without polluting the framework state schema.
PREFIX_PROOF_KEY = "context_projection_prefix_proof_v1"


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


def load_state_and_proof(
    user_id: str, conversation_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Lightweight O(1) PK read of ``(state, prefix_proof)`` without loading summaries."""
    if not conversation_id:
        return None, None
    row = get_conn().execute(
        "SELECT meta_json FROM conversations WHERE id=? AND (?='' OR user_id=?)",
        (conversation_id, user_id, user_id),
    ).fetchone()
    if row is None or not row["meta_json"]:
        return None, None
    try:
        meta_raw = json.loads(row["meta_json"])
    except (TypeError, ValueError):
        return None, None
    if not isinstance(meta_raw, dict):
        return None, None
    meta = cast(dict[str, Any], meta_raw)
    raw_state = meta.get(STATE_KEY)
    raw_proof = meta.get(PREFIX_PROOF_KEY)
    state = cast(dict[str, Any], raw_state) if isinstance(raw_state, dict) else None
    proof = cast(dict[str, Any], raw_proof) if isinstance(raw_proof, dict) else None
    if state is not None and proof is not None:
        if proof.get("projection_id") != state.get("projection_id"):
            proof = None
    return state, proof


def load_prefix_proof(user_id: str, conversation_id: str) -> dict[str, Any] | None:
    """O(1) PK read of the stored prefix-epoch proof matching the current state."""
    return load_state_and_proof(user_id, conversation_id)[1]


def load_state_only(user_id: str, conversation_id: str) -> dict[str, Any] | None:
    """Lightweight O(1) PK read of ``context_projection_state_v1`` without loading summaries."""
    return load_state_and_proof(user_id, conversation_id)[0]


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
                     expected_prefix_ids: list[str] | None = None,
                     expected_history_rev: int | None = None,
                     expected_prefix_epoch: int | None = None,
                     expected_prefix_guard: tuple[int, int, str, int] | None = None) -> bool:
    """Commit ``state`` (and ``record``) iff the generation is still ``expected_projection_id``.

    ``expected_prefix_ids``: the ordered canonical ids a new summary was generated
    from. Ids change whenever model-visible content changes, so equality inside this
    transaction proves the covered prefix is unchanged; the tail may differ.
    ``expected_prefix_guard``: O(1) tuple ``(from_prefix_epoch, expected_end, last_id,
    last_storage_index)`` verified atomically via ``is_prefix_intact_since`` +
    ``canonical_message_slot`` instead of scanning all ``expected_end`` rows under lock.
    ``expected_history_rev`` / ``expected_prefix_epoch``: O(1) atomic head guards
    replacing O(N) ``expected_history_rows`` scans on hot paths.
    """
    with transaction() as conn:
        # Acquire SQLite's writer lock before reading the version without touching PK `id`
        # (updating `id=id` triggers an O(N) FK child scan over `messages`).
        conn.execute(
            "UPDATE conversations SET updated_at=updated_at WHERE id=? AND user_id=?",
            (conversation_id, user_id),
        )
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
        head = load_head_state(conversation_id, owner_id=user_id, connection=conn)
        if expected_history_rev is not None:
            if head is None or head.history_rev != expected_history_rev:
                return False
        if expected_prefix_epoch is not None:
            if head is None or head.prefix_epoch != expected_prefix_epoch:
                return False
        if expected_prefix_guard is not None:
            guard_epoch, guard_end, guard_last_id, guard_last_pos = expected_prefix_guard
            if head is None or head.canonical_count < guard_end:
                return False
            if guard_end > 0:
                if guard_last_pos < 0 or not guard_last_id:
                    return False
                lo_ep = min(guard_epoch, head.prefix_epoch)
                hi_ep = max(guard_epoch, head.prefix_epoch)
                if not is_prefix_intact_since(
                    conversation_id,
                    from_prefix_epoch=lo_ep,
                    to_prefix_epoch=hi_ep,
                    last_storage_index=guard_last_pos,
                    connection=conn,
                ):
                    return False
                if canonical_message_slot(
                    conversation_id, guard_last_id, owner_id=user_id, connection=conn,
                ) != guard_last_pos:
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
        # Stamp atomic prefix-epoch proof in sibling key so steady-state reads authenticate
        # [0, tail_start) in O(1) without modifying the framework state schema.
        if state.get("history_digest_version") == 3 and head is not None:
            tail_start = int(state.get("tail_start") or 0)
            if 0 < tail_start <= head.canonical_count:
                boundary_slot = canonical_slot_at_logical_index(
                    conversation_id,
                    tail_start - 1,
                    owner_id=user_id,
                    canonical_count=head.canonical_count,
                    connection=conn,
                )
                if boundary_slot is not None:
                    meta[PREFIX_PROOF_KEY] = {
                        "projection_id": state.get("projection_id"),
                        "tail_start": tail_start,
                        "prefix_epoch": head.prefix_epoch,
                        "last_id": boundary_slot[0],
                        "last_storage_index": boundary_slot[1],
                    }
                else:
                    meta.pop(PREFIX_PROOF_KEY, None)
            else:
                meta.pop(PREFIX_PROOF_KEY, None)
        else:
            meta.pop(PREFIX_PROOF_KEY, None)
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
