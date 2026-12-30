"""Product policy, generation persistence and compaction orchestration.

No model calls on adoption. Projection descriptors contain no message bodies.
The old API fields remain mirrors; every real request restores an atomic SQLite
snapshot before preparing its budget and wire projection.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict
from typing import Any, Iterable, Sequence, cast

from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import (
    DEFAULT_SUMMARY_LENGTH_POLICY,
    abbreviate_repeated_summary_lines,
    format_summary_prompt,
)
from .message_metadata import format_message_metadata
from .rejected_summary import encrypt_rejected_summary
from flops_agent.seams.compaction_store import CompactionRecord

from .data import context_policy as persistence
from .data import compaction_diagnostics
from .data import message as message_data
from .message_list import MessageList

logger = logging.getLogger(__name__)
# Generation decisions are durable; new requests restore them before budgeting.
ENABLED = True


def _prepare_one(message: dict[str, Any], encrypted: bool) -> dict[str, Any]:
    from .compress import prepare_context_history_message
    prepared = prepare_context_history_message(dict(message))
    if encrypted:
        # Same placeholder an encrypted reload injects, so the run's own copy of an
        # empty reply and its reloaded form are one message to every digest.
        from .data.hybrid_store import fill_empty_assistant_placeholder
        prepared = fill_empty_assistant_placeholder(dict(prepared))
    return prepared


#: v3 generations project and plan from stored rows, preparing (decrypting) only the
#: retained tail and the older rows a rule reads (reinjected tool results, their
#: calls, tool names a tail cannot resolve). Results are identical to preparing all.
LAZY_PREPARE = True


def _projection_input(conversation: dict[str, Any], state: dict[str, Any],
                      ) -> tuple[Sequence[dict[str, Any]], stable.PrepareMessage | None]:
    """``(messages, prepare_message)`` for framework projection/plan calls."""
    if not LAZY_PREPARE or stable.identity_field_of(state) is None:
        # v1/v2 content digests need every prepared body; keep the eager form.
        return _prepared(conversation), None
    encrypted = bool(conversation.get("encrypted"))
    messages = cast(Sequence[dict[str, Any]], conversation.get("messages") or [])

    def prepare(message: dict[str, Any]) -> dict[str, Any]:
        return _prepare_one(message, encrypted)
    return messages, prepare


def _is_prefix_proof_intact(
    conversation_id: str,
    user_id: str,
    state: dict[str, Any],
    proof: dict[str, Any] | None,
    head: message_data.HistoryHead | None,
) -> bool:
    """O(1) proof that ``[0, tail_start)`` is untouched since ``proof`` was stamped."""
    if head is None or not isinstance(proof, dict):
        return False
    start = int(state.get("tail_start") or 0)
    if start <= 0:
        return True
    if start > head.canonical_count:
        return False
    if proof.get("projection_id") != state.get("projection_id") or proof.get("tail_start") != start:
        return False
    stamped_epoch = proof.get("prefix_epoch")
    last_id = proof.get("last_id")
    last_pos = proof.get("last_storage_index")
    if (
        not isinstance(stamped_epoch, int)
        or isinstance(stamped_epoch, bool)
        or not isinstance(last_id, str)
        or not last_id
        or not isinstance(last_pos, int)
        or isinstance(last_pos, bool)
    ):
        return False
    if not message_data.is_prefix_intact_since(
        conversation_id,
        from_prefix_epoch=min(stamped_epoch, head.prefix_epoch),
        to_prefix_epoch=max(stamped_epoch, head.prefix_epoch),
        last_storage_index=last_pos,
    ):
        return False
    return message_data.canonical_message_slot(
        conversation_id, last_id, owner_id=user_id,
    ) == last_pos


def load_windowed_conversation_for_compaction(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
) -> dict[str, Any] | None:
    """Load conversation metadata, compactions, and a windowed ``MessageList`` for compaction.

    Avoids loading or decrypting already-summarized prefix messages ``[0, tail_start)``
    while keeping full decrypt + empty-placeholder normalization on the active tail
    and reinjected slots.
    """
    from .data import hybrid_store
    from .flops_database import FlopsDatabase
    from agent.crypto_system.crypto_context import get_active_kconv

    meta = hybrid_store.load_conversation_meta(redis_client, user_id, conversation_id)
    if meta is None:
        return None
    encrypted = bool(meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted else None
    keys: dict[str, Any] = {"k_conv": kconv} if kconv is not None else {}
    db = FlopsDatabase(redis_client)
    msgs = db.open_session_messages(conversation_id, owner_id=user_id, keys=keys, meta=meta)
    conv = dict(meta)
    conv["messages"] = msgs
    conv["context_summaries"] = hybrid_store.list_conv_compactions(conversation_id)
    return conv


def _prepare_windowed_messages(ml: MessageList, encrypted: bool) -> MessageList:
    """Apply ``_prepare_one`` only to loaded window and point-cache entries (zero prefix load)."""
    prepared_window = [_prepare_one(ml.raw_at(i), encrypted) for i in range(ml.window_start, len(ml))]
    prepared_points = {
        idx: _prepare_one(ml.raw_at(idx), encrypted)
        for idx in ml.point_cache_indices
        if 0 <= idx < ml.window_start
    }
    orig_slot = ml._slot_loader  # pyright: ignore[reportPrivateUsage] —— 同包增量视图克隆
    orig_range = ml._range_loader  # pyright: ignore[reportPrivateUsage]
    orig_finder = ml._tool_call_finder  # pyright: ignore[reportPrivateUsage]

    def _wrapped_slot(i: int) -> dict[str, Any] | None:
        assert orig_slot is not None
        row = orig_slot(i)
        return _prepare_one(row, encrypted) if row is not None else None

    def _wrapped_range(lo: int, hi: int) -> list[dict[str, Any]]:
        assert orig_range is not None
        return [_prepare_one(m, encrypted) for m in orig_range(lo, hi)]

    return MessageList(
        prepared_window,
        head=ml.base_head,
        conversation_id=ml.conversation_id,
        owner_id=ml.owner_id,
        window_start=ml.window_start,
        point_cache=prepared_points,
        slot_loader=_wrapped_slot if orig_slot is not None else None,
        range_loader=_wrapped_range if orig_range is not None else None,
        tool_call_finder=orig_finder,
        verified_prefix_epoch=ml._verified_prefix_epoch,  # pyright: ignore[reportPrivateUsage]
        verified_prefix_until=ml._verified_prefix_until,  # pyright: ignore[reportPrivateUsage]
    )


def _commit_windowed_compaction(
    *,
    conversation: dict[str, Any],
    user_id: str,
    conversation_id: str,
    config: Any,
    policy: Any,
    state: dict[str, Any],
    planned: dict[str, Any],
    record: CompactionRecord,
    messages: MessageList,
    boundary: dict[str, Any] | None,
    fixed_overhead_tokens: int,
    send_safety: int,
    trigger_reason: str,
    budget: dict[str, Any],
) -> tuple[str, str | None, str]:
    """Validate and atomically commit a compaction using O(1) prefix-epoch guards (no full-N reload)."""
    lo, hi = int(planned["prev_end"]), int(planned["new_until"])
    pre_head = messages.base_head
    if pre_head is None:
        return "skip:conversation_unavailable", None, "source_validation"
    segment_ids = [messages[i].get(IDENTITY_FIELD) for i in range(lo, hi)]
    if len(segment_ids) < (hi - lo) or not all(isinstance(i, str) and i for i in segment_ids):
        return "skip:summary_source_uncommitted", None, "source_validation"
    lo_slot = (
        message_data.canonical_slot_at_logical_index(
            conversation_id, lo - 1, owner_id=user_id, canonical_count=pre_head.canonical_count,
        )
        if lo > 0
        else ("", -1)
    )
    if lo > 0 and lo_slot is None:
        return "skip:summary_source_changed", None, "source_validation"
    latest = load_windowed_conversation_for_compaction(None, user_id, conversation_id)
    if latest is None:
        return "skip:conversation_unavailable", None, "source_validation"
    current_state, current_active = persistence.load(user_id, conversation_id)
    if current_state is None or current_state["projection_id"] != state["projection_id"]:
        return "skip:concurrent_generation", None, "source_validation"
    attach(latest, current_state, current_active)
    latest_raw = latest.get("messages")
    if not isinstance(latest_raw, MessageList) or latest_raw.base_head is None:
        return "skip:conversation_unavailable", None, "source_validation"
    latest_head = latest_raw.base_head
    if lo > 0 and lo_slot is not None:
        if (
            latest_head.canonical_count < lo
            or not message_data.is_prefix_intact_since(
                conversation_id,
                from_prefix_epoch=min(pre_head.prefix_epoch, latest_head.prefix_epoch),
                to_prefix_epoch=max(pre_head.prefix_epoch, latest_head.prefix_epoch),
                last_storage_index=lo_slot[1],
            )
            or message_data.canonical_message_slot(
                conversation_id, lo_slot[0], owner_id=user_id,
            ) != lo_slot[1]
        ):
            return "skip:summary_source_changed", None, "source_validation"
    latest_messages = _prepare_windowed_messages(latest_raw, bool(latest.get("encrypted")))
    if boundary is not None:
        from .data import run_boundary
        try:
            latest_boundary = run_boundary.resolve_latest(
                user_id=user_id, conversation_id=conversation_id, messages=latest_messages)
        except run_boundary.BoundaryUnavailable as exc:
            return f"skip:{exc}", str(exc), "source_validation"
        if (latest_boundary["run_id"] != boundary["run_id"]
                or int(latest_boundary["start_exclusive_end"]) != int(boundary["start_exclusive_end"])):
            return "skip:extreme_run_boundary_changed", None, "source_validation"
    if len(latest_messages) < hi or [latest_messages[i].get(IDENTITY_FIELD) for i in range(lo, hi)] != segment_ids:
        return "skip:summary_source_changed", None, "source_validation"
    if stable.chain_digest(latest_messages, lo, hi) != stable.chain_digest(messages, lo, hi):
        return "skip:summary_source_changed", None, "source_validation"
    latest_prefix_ok = _is_local_prefix_verified(latest_messages, state)
    verdict = stable.check_history(state, latest_messages, prefix_verified=latest_prefix_ok)
    if verdict.status not in ("match", "tail_rewritten"):
        reason = "context_boundary_unverifiable" if verdict.status == "unverifiable" else "summary_source_changed"
        return f"skip:{reason}", reason, "source_validation"
    hi_slot = (
        message_data.canonical_slot_at_logical_index(
            conversation_id, hi - 1, owner_id=user_id, canonical_count=latest_head.canonical_count,
        )
        if hi > 0
        else ("", -1)
    )
    if hi > 0:
        expected_hi_id = str(segment_ids[-1]) if segment_ids else (lo_slot[0] if lo_slot is not None else "")
        if hi_slot is None or hi_slot[0] != expected_hi_id:
            return "skip:summary_source_changed", None, "source_validation"
    baseline = stable.project(config, latest_messages, current_active, current_state,
        format_metadata=format_message_metadata, fixed_overhead_tokens=fixed_overhead_tokens,
        check_history=False, prefix_verified=latest_prefix_ok)
    budget["baseline"] = stable.projection_budget(baseline)
    candidate = stable.next_generation(config, policy, latest_messages, state, record,
        format_metadata=format_message_metadata, target_tokens=int(planned["target_tokens"]),
        fixed_overhead_tokens=fixed_overhead_tokens, minimum_tail_tokens=int(planned["minimum_tail_tokens"]),
        reason=trigger_reason, send_safety_tokens=send_safety,
        baseline_tokens=baseline.total_tokens, budget=budget,
        prefix_verified=latest_prefix_ok)
    if not persistence.compare_and_swap(
        user_id, conversation_id, state["projection_id"], candidate, record,
        expected_latest_run_id=str(boundary["run_id"]) if boundary is not None else None,
        expected_prefix_guard=(
            latest_head.prefix_epoch,
            hi,
            hi_slot[0] if hi_slot is not None else "",
            hi_slot[1] if hi_slot is not None else -1,
        ),
    ):
        return "skip:concurrent_generation", None, "commit"
    attach(conversation, candidate, record)
    return f"ok:generation={candidate['generation']}", None, "commit"


def _is_local_prefix_verified(messages: Sequence[dict[str, Any]], state: dict[str, Any]) -> bool:
    """Whether ``messages[0:tail_start)`` is proven unchanged without scanning it."""
    if stable.identity_field_of(state) is None:
        return False
    start = int(state.get("tail_start") or 0)
    if start <= 0:
        return True
    if isinstance(messages, MessageList):
        return messages.has_verified_prefix(start)
    return False


def _check_v3_tail_window(
    user_id: str,
    conversation_id: str,
    state: dict[str, Any],
    db_head: message_data.HistoryHead,
) -> tuple[bool, bool]:
    """Verify v3 active tail ``[tail_start, boundary_count)`` and predecessor ``tail_start - 1``
    reading ONLY those bounded rows from SQLite (zero prefix scan)."""
    identity = stable.identity_field_of(state)
    assert identity is not None
    start = int(state["tail_start"])
    boundary_count = int(state["boundary_count"])
    total = db_head.canonical_count
    if total < start:
        return False, False
    pred_ok = True
    if start > 0 and state.get("prefix_last_message_sha256") is not None:
        pred_rows = message_data.load_canonical_range(
            conversation_id,
            logical_start=start - 1,
            limit=1,
            canonical_count=total,
            owner_id=user_id,
        )
        pred_ok = (
            bool(pred_rows)
            and stable.message_digest(pred_rows[0], identity) == state["prefix_last_message_sha256"]
        )
    if total < boundary_count or not 0 <= start <= boundary_count:
        return False, pred_ok
    tail_len = boundary_count - start
    if tail_len == 0:
        tail_rows: list[dict[str, Any]] = []
    else:
        tail_rows = message_data.load_canonical_range(
            conversation_id,
            logical_start=start,
            limit=tail_len,
            canonical_count=total,
            owner_id=user_id,
        )
    if len(tail_rows) != tail_len:
        return False, pred_ok
    tail_ok = (
        stable.chain_digest(tail_rows, 0, tail_len, identity_field=identity)
        == state["boundary_history_sha256"]
    )
    return tail_ok, pred_ok


def _verify_v3_prefix_batched(
    user_id: str,
    conversation_id: str,
    state: dict[str, Any],
    db_head: message_data.HistoryHead,
    *,
    batch_size: int = 2000,
) -> tuple[bool, dict[str, Any] | None]:
    """Explicit keyset-batched ID-only prefix authentication for v3 generations.

    Used ONLY when ``verified_prefix_epoch`` is missing or bumped (first check after
    upgrade, or after a branch mutation). Never reads message bodies or decrypts rows,
    and never guesses a fallback checkpoint by ordinal.
    """
    identity = stable.identity_field_of(state)
    assert identity is not None
    start = int(state["tail_start"])
    checkpoints = [dict(cp) for cp in cast(list[dict[str, Any]], state.get("summary_checkpoints") or [])]
    ends = sorted({e for e in ([start] + [int(cp["covers_exclusive_end"]) for cp in checkpoints]) if 0 <= e <= db_head.canonical_count})
    if not ends:
        return (start == 0), None
    max_end = ends[-1]
    digests: dict[int, str] = {}
    end_idx = 0
    running: str | None = None
    seen = 0
    if ends[0] == 0:
        digests[0] = stable.chain_digest([], 0, 0, identity_field=identity)
        end_idx = 1
    for id_batch in message_data.iter_canonical_id_batches(
        conversation_id, end_count=max_end, batch_size=batch_size, owner_id=user_id,
    ):
        batch_len = len(id_batch)
        offset = 0
        while end_idx < len(ends) and ends[end_idx] <= seen + batch_len:
            take_until = ends[end_idx] - seen
            if take_until > offset:
                chunk = [{identity: mid} for mid in id_batch[offset:take_until]]
                running = stable.chain_digest(chunk, 0, len(chunk), seed=running, identity_field=identity)
                offset = take_until
            digests[ends[end_idx]] = running or stable.chain_digest([], 0, 0, identity_field=identity)
            end_idx += 1
        if offset < batch_len:
            chunk = [{identity: mid} for mid in id_batch[offset:]]
            running = stable.chain_digest(chunk, 0, len(chunk), seed=running, identity_field=identity)
        seen += batch_len
    if start in digests and digests[start] == state["prefix_history_sha256"]:
        return True, None
    for cp in reversed(checkpoints):
        end = int(cp["covers_exclusive_end"])
        if end in digests and digests[end] == cp["prefix_sha256"] and end < start:
            return False, dict(cp)
    return False, None


def _reanchor_v3_tail_only(
    user_id: str,
    conversation_id: str,
    state: dict[str, Any],
    db_head: message_data.HistoryHead,
) -> dict[str, Any]:
    """Reanchor a v3 generation after a tail rewrite by reading ONLY ``[tail_start - 1, total)``."""
    start = int(state["tail_start"])
    total = db_head.canonical_count
    tail_rows = message_data.load_canonical_range(
        conversation_id,
        logical_start=start,
        canonical_count=total,
        owner_id=user_id,
    )
    point_cache: dict[int, dict[str, Any]] = {}
    if start > 0:
        pred_rows = message_data.load_canonical_range(
            conversation_id,
            logical_start=start - 1,
            limit=1,
            canonical_count=total,
            owner_id=user_id,
        )
        if pred_rows:
            point_cache[start - 1] = pred_rows[0]
    windowed = MessageList(
        tail_rows,
        head=db_head,
        conversation_id=conversation_id,
        owner_id=user_id,
        window_start=start,
        point_cache=point_cache,
    )
    return stable.reanchor_state(state, windowed)


def _prepared(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    """Every message prepared (decrypted): the stable form for prefix digests.

    Bounded reloads leave messages before the active summary as ciphertext, and
    which messages those are depends on the summary in force; digests of
    summarized history must not depend on that.
    """
    encrypted = bool(conversation.get("encrypted"))
    messages = cast(Sequence[dict[str, Any]], conversation.get("messages") or [])
    return [_prepare_one(m, encrypted) for m in messages]


#: Persistence identity of a stored message. Storage issues a new ``_msg_id`` whenever
#: a message's model-visible content changes (``message_semantics``), so the ordered
#: id sequence authenticates the summarized prefix without reading message bodies.
IDENTITY_FIELD = "_msg_id"


def _reconcile(user_id: str, conversation_id: str, conversation: dict[str, Any],
               state: dict[str, Any], active: CompactionRecord | None,
               ) -> tuple[dict[str, Any], CompactionRecord | None]:
    """Verify the history and reconcile changes with a generation CAS.

    v3 (identity) generations authenticate the summarized prefix in O(1) via
    ``verified_prefix_epoch`` + boundary-slot PK check when unchanged, falling
    back to an explicit keyset-batched ID-only check (zero bodies) when the
    prefix epoch moved or was not yet stamped. v2/v1 keep their full cold rules.
    """
    from .compress import context_policy_config
    config = context_policy_config()[0]
    from .data import hybrid_store

    for _attempt in range(4):
        db_head = message_data.load_head_state(conversation_id, owner_id=user_id)
        prepared_cache: list[list[dict[str, Any]]] = []

        def prepared() -> list[dict[str, Any]]:
            if not prepared_cache:
                canonical = hybrid_store.load_merged_conversation(None, user_id, conversation_id)
                if canonical is None:
                    raise stable.ProjectionFailure("context_history_missing")
                prepared_cache.append(_prepared(canonical))
            return prepared_cache[0]

        identity = stable.identity_field_of(state)
        if identity is not None and db_head is not None:
            start = int(state["tail_start"])
            # 1. O(1) steady-state prefix proof via sibling proof + cut-watermark + boundary slot PK.
            o1_prefix_ok = False
            if start == 0:
                o1_prefix_ok = True
            elif start <= db_head.canonical_count:
                proof = persistence.load_prefix_proof(user_id, conversation_id)
                o1_prefix_ok = _is_prefix_proof_intact(
                    conversation_id, user_id, state, proof, db_head,
                )

            tail_ok, pred_ok = _check_v3_tail_window(user_id, conversation_id, state, db_head)
            if o1_prefix_ok and pred_ok:
                if tail_ok:
                    return state, active
                candidate = _reanchor_v3_tail_only(user_id, conversation_id, state, db_head)
            else:
                # 2. Explicit batched ID-only verification (never reads message bodies).
                prefix_ok, fallback_cp = _verify_v3_prefix_batched(
                    user_id, conversation_id, state, db_head,
                )
                if prefix_ok:
                    if tail_ok and pred_ok:
                        # Stamp verified_prefix_epoch so subsequent requests hit O(1).
                        if start > 0 and persistence.compare_and_swap(
                            user_id,
                            conversation_id,
                            state["projection_id"],
                            state,
                            expected_history_rev=db_head.history_rev,
                        ):
                            stamped_state, stamped_active = persistence.load(user_id, conversation_id)
                            if stamped_state is not None:
                                return stamped_state, stamped_active
                        return state, active
                    candidate = _reanchor_v3_tail_only(user_id, conversation_id, state, db_head)
                else:
                    fallback = None
                    if fallback_cp is not None:
                        fallback = persistence.load_record(
                            user_id, conversation_id, str(fallback_cp["summary_id"]),
                        )
                        if fallback is None or int(fallback.covers_exclusive_end) != int(fallback_cp["covers_exclusive_end"]):
                            fallback = None
                    try:
                        candidate = stable.rebase_state(config, state, prepared(), fallback)
                    except stable.ProjectionFailure:
                        if fallback is None:
                            raise
                        candidate = stable.rebase_state(config, state, prepared(), None)

            if persistence.compare_and_swap(
                user_id,
                conversation_id,
                state["projection_id"],
                candidate,
                expected_history_rev=db_head.history_rev,
            ):
                if candidate["projection_id"] != state["projection_id"]:
                    logger.warning("context generation recovered: %s -> %s (%s)",
                                   state["projection_id"], candidate["projection_id"], candidate["reason"])
                loaded_state, loaded_active = persistence.load(user_id, conversation_id)
                if loaded_state is None:
                    raise stable.ProjectionFailure("context_adoption_not_persisted")
                if loaded_state.get("projection_id") == candidate["projection_id"] and (
                        loaded_state.get("history_digest_version") == candidate.get("history_digest_version")):
                    return loaded_state, loaded_active
                state, active = loaded_state, loaded_active
                continue
            reloaded, reloaded_active = persistence.load(user_id, conversation_id)
            if reloaded is None:
                raise stable.ProjectionFailure("context_adoption_not_persisted")
            state, active = reloaded, reloaded_active
            continue

        # Cold legacy v1/v2 reconciliation path.
        history_rows = persistence.canonical_rows(conversation_id)
        raw = prepared()
        verdict = stable.check_history(state, raw)
        if verdict.legacy and active is not None:
            candidate = stable.rebase_state(config, state, prepared(), None,
                                           reason="legacy_summary_source_unverified")
        elif verdict.status == "match":
            if verdict.legacy:
                candidate = stable.upgrade_legacy_state(state, prepared(), active)
            else:
                try:
                    candidate = stable.adopt_identity(state, prepared(), IDENTITY_FIELD)
                except stable.ProjectionFailure as exc:
                    if str(exc) != "history_identity_incomplete":
                        raise
                    return state, active
        elif verdict.status == "tail_rewritten":
            candidate = stable.reanchor_state(state, prepared())
        else:
            fallback = None
            if verdict.fallback is not None:
                fallback = persistence.load_record(user_id, conversation_id, str(verdict.fallback["summary_id"]))
                if fallback is None or int(fallback.covers_exclusive_end) != int(verdict.fallback["covers_exclusive_end"]):
                    fallback = None
            try:
                candidate = stable.rebase_state(config, state, prepared(), fallback)
            except stable.ProjectionFailure:
                if fallback is None:
                    raise
                candidate = stable.rebase_state(config, state, prepared(), None)
        if persistence.compare_and_swap(user_id, conversation_id, state["projection_id"], candidate,
                                        expected_history_rows=history_rows):
            if candidate["projection_id"] != state["projection_id"]:
                logger.warning("context generation recovered: %s -> %s (%s)",
                               state["projection_id"], candidate["projection_id"], candidate["reason"])
            loaded_state, loaded_active = persistence.load(user_id, conversation_id)
            if loaded_state is None:
                raise stable.ProjectionFailure("context_adoption_not_persisted")
            if loaded_state.get("projection_id") == candidate["projection_id"] and (
                    loaded_state.get("history_digest_version") == candidate.get("history_digest_version")):
                state, active = loaded_state, loaded_active
                if stable.identity_field_of(state) is None and state.get("history_digest_version") == stable.HISTORY_DIGEST_VERSION:
                    continue  # v1 -> v2 just landed; re-key to identities next.
                return state, active
            state, active = loaded_state, loaded_active
            continue
        reloaded, reloaded_active = persistence.load(user_id, conversation_id)
        if reloaded is None:
            raise stable.ProjectionFailure("context_adoption_not_persisted")
        state, active = reloaded, reloaded_active
    raise stable.ProjectionFailure("context_recovery_contended")


def attach(conversation: dict[str, Any], state: dict[str, Any], active: CompactionRecord | None) -> None:
    # Replace together, without replacing or editing messages.
    conversation[stable.STATE_KEY] = state
    conversation["active_context_summary_id"] = active.id if active else None
    records = [rec for rec in conversation.get("context_summaries", []) if rec.get("id") != (active.id if active else None)]
    if active:
        records.append(asdict(active))
    conversation["context_summaries"] = records


def refresh(user_id: str, conversation_id: str, conversation: dict[str, Any]) -> bool:
    if not ENABLED:
        return False
    state, active = persistence.load(user_id, conversation_id)
    if state is None:
        return False
    attach(conversation, state, active)
    return True


def ensure(user_id: str, conversation_id: str, conversation: dict[str, Any], model_id: str | None,
           fixed_overhead_tokens: int = 0) -> None:
    if not ENABLED:
        return
    from . import compress
    for _attempt in range(4):
        try:
            state, active = persistence.load(user_id, conversation_id)
            break
        except persistence.InheritedProtectedSummary as exc:
            from .data import hybrid_store

            db_head = message_data.load_head_state(conversation_id, owner_id=user_id)
            history_rows = None if db_head is not None else persistence.canonical_rows(conversation_id)
            canonical = hybrid_store.load_merged_conversation(None, user_id, conversation_id)
            if canonical is None:
                raise stable.ProjectionFailure("context_history_missing") from exc
            messages = _prepared(canonical)
            config = compress.context_policy_config()
            if exc.state is None:
                candidate = stable.initial_state(*config, messages, None, identity_field=IDENTITY_FIELD,
                    format_metadata=format_message_metadata)
            else:
                candidate = stable.rebase_state(config[0], exc.state, messages, None,
                    reason="inherited_protected_summary")
            expected = exc.state["projection_id"] if exc.state else None
            persistence.compare_and_swap(
                user_id, conversation_id, expected, candidate,
                expected_history_rev=db_head.history_rev if db_head is not None else None,
                expected_history_rows=history_rows,
            )
    else:
        raise stable.ProjectionFailure("context_recovery_contended")
    if state is None:
        # An archive predating projection generations has no source digest either.
        from .data import hybrid_store
        db_head = message_data.load_head_state(conversation_id, owner_id=user_id)
        history_rows = None if db_head is not None else persistence.canonical_rows(conversation_id)
        canonical = hybrid_store.load_merged_conversation(None, user_id, conversation_id)
        if canonical is None:
            raise stable.ProjectionFailure("context_history_missing")
        messages = _prepared(canonical)
        adoption_args: dict[str, Any] = dict(
            format_metadata=format_message_metadata,
            window_usable=compress.model_max_input_tokens_for(model_id) if model_id else 0,
            fixed_overhead_tokens=fixed_overhead_tokens)
        try:
            state = stable.initial_state(*compress.context_policy_config(), messages, None,
                                         identity_field=IDENTITY_FIELD, **adoption_args)
        except stable.ProjectionFailure as exc:
            if str(exc) != "history_identity_incomplete":
                raise
            # Uncommitted turns in the adopted prefix: content digests now, re-keyed
            # to identities by a later reconcile once every covered turn is stored.
            state = stable.initial_state(*compress.context_policy_config(), messages, None, **adoption_args)
        persistence.compare_and_swap(
            user_id, conversation_id, None, state,
            expected_history_rev=db_head.history_rev if db_head is not None else None,
            expected_history_rows=history_rows,
        )
        state, active = persistence.load(user_id, conversation_id)
        if state is None:
            raise stable.ProjectionFailure("context_adoption_not_persisted")
    # Every request and compaction passes through here before planning or projecting,
    # so a legitimately rewritten tail is re-anchored instead of refusing every send.
    state, active = _reconcile(user_id, conversation_id, conversation, state, active)
    # Runtime-only tail edits can use an ephemeral boundary. A different prefix
    # must fail closed, without deleting the summary owned by canonical history.
    local = cast(Sequence[dict[str, Any]], conversation.get("messages") or [])
    is_v3 = stable.identity_field_of(state) is not None
    if not is_v3:
        local = _prepared(conversation)
    elif isinstance(local, MessageList):
        start = int(state.get("tail_start") or 0)
        proof = persistence.load_prefix_proof(user_id, conversation_id) if start > 0 else None
        if (
            start > 0
            and local.base_head is not None
            and local.delta().tail_cut >= start
            and not any(i < start for i in local.delta().overlay_indices)
            and _is_prefix_proof_intact(conversation_id, user_id, state, proof, local.base_head)
        ):
            local.mark_prefix_verified(local.base_head.prefix_epoch, start)
    prefix_ok = _is_local_prefix_verified(local, state)
    verdict = stable.check_history(state, local, prefix_verified=prefix_ok)
    if verdict.status == "tail_rewritten":
        state = stable.reanchor_state(state, local if is_v3 else _prepared(conversation))
    elif verdict.status != "match":
        raise stable.ProjectionFailure("runtime_context_history_changed")
    attach(conversation, state, active)


def _active(conversation: dict[str, Any]) -> CompactionRecord | None:
    active_id = conversation.get("active_context_summary_id")
    for record in conversation.get("context_summaries", []):
        if record.get("id") == active_id:
            return CompactionRecord(id=record["id"], summary_text=record["summary_text"],
                covers_exclusive_end=int(record["covers_exclusive_end"]),
                supersedes=record.get("supersedes"), created_at=record.get("created_at"))
    return None


def project(conversation: dict[str, Any], *, fixed_overhead_tokens: int, format_metadata: Any) -> stable.StableProjection:
    from .compress import context_policy_config
    state = conversation[stable.STATE_KEY]
    active = _active(conversation)
    if active is not None and state.get("history_digest_version") not in stable.VERIFIED_DIGEST_VERSIONS:
        raise stable.ProjectionFailure("context_boundary_unverifiable")
    messages, prepare = _projection_input(conversation, state)
    projected = stable.project(context_policy_config()[0], messages, active,
                               state, format_metadata=format_metadata,
                               fixed_overhead_tokens=fixed_overhead_tokens, prepare_message=prepare,
                               prefix_verified=_is_local_prefix_verified(messages, state))
    history = conversation.get("messages")
    if isinstance(history, MessageList) and history.window_start > projected.tail_start:
        history.expand_window_to(projected.tail_start)
    return projected


def project_regenerate(
    conversation: dict[str, Any], *, user_id: str, conversation_id: str,
    anchor: tuple[int, str], fixed_overhead_tokens: int, format_metadata: Any,
) -> tuple[stable.StableProjection, int]:
    """Project the canonical prefix and retained turn without changing durable summary state."""
    from .agent_run_crypto import is_protected_run_text
    from .compress import context_policy_config

    history = cast(Sequence[dict[str, Any]], conversation["messages"])
    index, message_id = anchor
    if (not 0 <= index < len(history) or history[index].get(IDENTITY_FIELD) != message_id
            or history[index].get("role") != "user"):
        raise stable.ProjectionFailure("regenerate_anchor_missing")
    state = conversation[stable.STATE_KEY]
    start = int(state["tail_start"])
    if start > index:
        config, _ = context_policy_config()
        # Load only current canonical history, never the superseded branch. The
        # framework verifies the checkpoint digest and tool-aligned cut on rebase.
        messages, _ = _projection_input(conversation, state)
        messages = list(messages)
        candidates = sorted(cast(list[dict[str, Any]], state.get("summary_checkpoints", [])),
                            key=lambda cp: int(cp["covers_exclusive_end"]), reverse=True)
        record = None
        scoped = None
        for checkpoint in candidates:
            end = int(checkpoint["covers_exclusive_end"])
            if not 0 < end <= index:
                continue
            candidate = persistence.load_record(user_id, conversation_id, checkpoint["summary_id"])
            if (candidate is None or candidate.covers_exclusive_end != end
                    or is_protected_run_text(candidate.summary_text)):
                continue
            try:
                scoped = stable.rebase_state(config, state, messages, candidate)
            except stable.ProjectionFailure:
                continue
            record = candidate
            break
        if scoped is None:
            scoped = stable.rebase_state(config, state, messages, None)
        conversation = dict(conversation)
        attach(conversation, scoped, record)
        start = int(scoped["tail_start"])
        if isinstance(history, MessageList):
            history.expand_window_to(start)

    projected = project(conversation, fixed_overhead_tokens=fixed_overhead_tokens,
                        format_metadata=format_metadata)
    # Stable projection preserves the order of user rows and may add system rows.
    user_index = sum(history[i].get("role") == "user" for i in range(start, index))
    expected_users = sum(history[i].get("role") == "user" for i in range(start, len(history)))
    users = [row for row in projected.messages if row.get("role") == "user"]
    if len(users) != expected_users or not users[user_index].get("content"):
        raise stable.ProjectionFailure("regenerate_anchor_missing")
    return projected, user_index


_CONTEXT_OVERFLOW_CODES = frozenset({
    "context_length_exceeded",
    "context_window_exceeded",
    "max_context_length_exceeded",
    "prompt_too_long",
    "input_too_long",
})


def _safe_attr(value: Any, name: str) -> Any:
    try:
        return getattr(value, name, None)
    except Exception:
        return None


def _exception_chain(exc: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        yield current
        cause = _safe_attr(current, "__cause__")
        current = cause if isinstance(cause, BaseException) else _safe_attr(current, "__context__")


def _error_evidence(value: Any, *, depth: int = 0) -> Iterable[str]:
    """Yield bounded provider codes/messages for classification only; never log them."""
    if depth > 5 or value is None:
        return
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        text = value[:16_384]
        yield text
        stripped = text.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                return
            yield from _error_evidence(parsed, depth=depth + 1)
        return
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        for key, item in mapping.items():
            if str(key).lower() in {"code", "type", "reason", "message", "detail", "error", "errors"}:
                yield from _error_evidence(item, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        sequence = cast(Sequence[Any], value)
        for item in sequence[:32]:
            yield from _error_evidence(item, depth=depth + 1)


def _is_explicit_context_overflow(exc: BaseException) -> bool:
    """True only for a provider's explicit input/context-window rejection.

    Status-only 413/422, generic ``invalid_request_error``, network failures,
    authentication failures, and rate limits are deliberately insufficient.
    Responses channels may wrap a stream error as HTTP 502, so a recognized
    provider code remains authoritative even when the wrapper status is 502.
    """
    statuses: set[int] = set()
    evidence: list[str] = []
    for item in _exception_chain(exc):
        status = _safe_attr(item, "status_code")
        if isinstance(status, int):
            statuses.add(status)
        evidence.extend(_error_evidence(str(item)))
        evidence.extend(_error_evidence(_safe_attr(item, "message")))
        evidence.extend(_error_evidence(_safe_attr(item, "body")))
        response = _safe_attr(item, "response")
        if response is not None:
            response_status = _safe_attr(response, "status_code")
            if response_status is None:
                response_status = _safe_attr(response, "status")
            if isinstance(response_status, int):
                statuses.add(response_status)
            evidence.extend(_error_evidence(_safe_attr(response, "text")))
            evidence.extend(_error_evidence(_safe_attr(response, "content")))
    if statuses & {401, 403, 429}:
        return False
    if statuses & {500, 503, 504}:
        return False
    lowered = [item.lower().strip() for item in evidence if item]
    for text in lowered:
        tokens = {part.strip("\"'[]{}(),:;.") for part in text.replace("/", " ").split()}
        if _CONTEXT_OVERFLOW_CODES & tokens or any(code in text for code in _CONTEXT_OVERFLOW_CODES):
            return True
        if any(
            marker in text
            for marker in (
                "maximum context length",
                "context length exceeded",
                "context window exceeded",
                "exceeds the context window",
                "exceeds the maximum number of tokens",
                "input token count exceeds",
                "prompt is too long",
                "input is too long",
            )
        ):
            return True
        if "input" in text and "tokens" in text and "exceed" in text and "context" in text:
            return True
        if statuses & {400, 413, 422} and "too many tokens" in text:
            return True
    return False


def is_explicit_context_overflow(exc: BaseException) -> bool:
    """Public product-layer classifier shared by summary and main-call recovery."""
    return _is_explicit_context_overflow(exc)


def _classify_summary_exception(exc: BaseException, model_id: str = "") -> str:
    """Map summary LLM failures to fixed, content-free reason identifiers."""
    text = str(exc or "")
    low = text.lower()
    if isinstance(exc, RuntimeError) and "no api key" in low:
        return "missing_api_key"
    if isinstance(exc, RuntimeError) and "context summary incomplete" in low:
        return "summary_incomplete"
    if _is_explicit_context_overflow(exc):
        return "summary_context_overflow"
    from agent.llm_system import error_reporting
    _msg, category = error_reporting.classify_user_facing_error(text, model_id)
    if category == error_reporting.CATEGORY_AUTH:
        return "provider_auth_error"
    if category == error_reporting.CATEGORY_RATE_LIMIT:
        return "provider_rate_limit"
    if category == error_reporting.CATEGORY_TIMEOUT:
        return "provider_timeout"
    if category == error_reporting.CATEGORY_PROVIDER_5XX:
        return "provider_unavailable"
    if category in (error_reporting.CATEGORY_REGION, error_reporting.CATEGORY_NOT_ALLOWED):
        return "provider_request_rejected"
    return "context_generation_error"


def plan(conversation: dict[str, Any], *, model_id: str | None, fixed_overhead_tokens: int,
         force: bool = False, preflight: dict[str, Any] | None = None) -> dict[str, Any] | None:
    from . import compress
    try:
        state = conversation[stable.STATE_KEY]
        messages, prepare = _projection_input(conversation, state)
        window = compress.model_max_input_tokens_for(model_id) if model_id else 0
        safety = compress.context_wire_safe_tokens(model_id)
        if preflight is not None:
            preflight.update(window_usable_tokens=window, send_safety_tokens=safety,
                             fixed_overhead_tokens=fixed_overhead_tokens)
        return stable.plan(*compress.context_policy_config(), messages,
            _active(conversation), state, format_metadata=format_message_metadata,
            window_usable=window, fixed_overhead_tokens=fixed_overhead_tokens, force=force,
            send_safety_tokens=safety, prepare_message=prepare, budget=preflight,
            prefix_verified=_is_local_prefix_verified(messages, state))
    except stable.ProjectionFailure as exc:
        if preflight is not None:
            preflight["code"] = str(exc)
        else:
            logger.warning("context generation planning refused: %s", exc)
        return None


def compact(conversation: dict[str, Any], *, user_id: str, conversation_id: str, redis_key: str,
            main_model_id: str, request_id: str, fixed_overhead_tokens: int,
            force: bool = False, trigger_reason: str = "context_threshold",
            mode: str = "standard", overhead_components: dict[str, Any] | None = None) -> str:
    from . import compress
    from agent.llm_system.request_capture import compaction_origin, summary_scope
    task_id = "ct-" + uuid.uuid4().hex
    task_started_at = time.time()
    task_finished = False
    automatic_active = False
    task_trigger_kind = "manual" if trigger_reason.startswith("manual_") else "automatic"
    fold_telemetry = stable.SummaryFoldTelemetry()
    budget: dict[str, Any] = {"fixed_overhead_tokens": max(0, fixed_overhead_tokens)}
    budget.update(overhead_components or {})
    diagnostics: dict[str, Any] = {"mode": mode, "budget": budget, **compaction_origin(redis_key)}
    stage = "prepare"
    rejected_candidate = ""

    def finish_task(result: str, failure_reason: str | None = None) -> str:
        nonlocal task_finished
        if task_finished:
            return result
        task_finished = True
        success = result.startswith("ok:")
        reason = None if success else failure_reason or result.removeprefix("skip:")
        diagnostics["stage"] = stage
        if reason is not None:
            diagnostics.setdefault("code", "empty_summary" if reason == "empty_summary_segment" else reason)
            ciphertext = None
            capture_status = "missing_conversation_key" if reason == "missing_conversation_key" else "no_candidate"
            if rejected_candidate:
                from agent.crypto_system.crypto_context import get_active_kconv

                key = get_active_kconv()
                if not conversation.get("encrypted"):
                    capture_status = "conversation_has_no_key"
                elif key is None:
                    capture_status = "missing_conversation_key"
                elif not user_id or not conversation_id or redis_key != f"conversation:{user_id}:{conversation_id}":
                    capture_status = "invalid_conversation_scope"
                else:
                    try:
                        ciphertext = encrypt_rejected_summary(
                            rejected_candidate, key, user_id=user_id, conv_id=conversation_id,
                            task_id=task_id, request_id=request_id, code=str(diagnostics["code"]),
                        )
                        capture_status = "encrypted"
                    except Exception:
                        capture_status = "encryption_failed"
            diagnostics["summary_capture_status"] = capture_status
            report = {
                **diagnostics, "task_id": task_id, "request_id": request_id,
                "trigger_kind": task_trigger_kind, "trigger_reason": trigger_reason,
                "reason": reason, "model": main_model_id, "fold_counters": asdict(fold_telemetry),
            }
            if ciphertext is not None:
                try:
                    compaction_diagnostics.append_failed_summary_log({
                        **report, "event": "context_compaction_result", "recorded_at": time.time(),
                        "failed_summary_ciphertext": ciphertext,
                    })
                except Exception:
                    diagnostics["summary_capture_status"] = report["summary_capture_status"] = "log_write_failed"
            log = logger.info if reason in ("disabled", "not_needed") else logger.warning
            log("context_compaction_result %s", json.dumps(report, separators=(",", ":")))
        try:
            compaction_diagnostics.finish_task(
                task_id=task_id,
                conversation_id=conversation_id,
                request_id=request_id,
                trigger_kind=task_trigger_kind,
                trigger_reason=trigger_reason,
                model=main_model_id,
                started_at=task_started_at,
                outcome="success" if success else "failure",
                failure_reason=reason,
                diagnostics=diagnostics,
                initial_overflow=fold_telemetry.initial_overflow,
                model_calls=fold_telemetry.model_calls,
                segmented_calls=fold_telemetry.segmented_calls,
                split_events=fold_telemetry.split_events,
                max_depth=fold_telemetry.max_depth,
            )
        except Exception as diagnostic_exc:
            logger.warning(
                "context compaction diagnostic finish failed (%s); compaction result unchanged",
                type(diagnostic_exc).__name__,
            )
        return result

    try:
        compaction_diagnostics.start_task(
            task_id=task_id,
            conversation_id=conversation_id,
            request_id=request_id,
            trigger_kind=task_trigger_kind,
            trigger_reason=trigger_reason,
            model=main_model_id,
            started_at=task_started_at,
        )
    except Exception as diagnostic_exc:
        logger.warning(
            "context compaction diagnostic start failed (%s); continuing compaction",
            type(diagnostic_exc).__name__,
        )

    try:
        config, policy = compress.context_policy_config()
        if not policy.enabled:
            return finish_task("disabled")
        ensure(user_id, conversation_id, conversation, main_model_id, fixed_overhead_tokens)
        state: dict[str, Any] = conversation[stable.STATE_KEY]
        window_usable = compress.model_max_input_tokens_for(main_model_id)
        send_safety = compress.context_wire_safe_tokens(main_model_id)
        budget.update(window_usable_tokens=window_usable, send_safety_tokens=send_safety,
                      summary_max_output_tokens=policy.max_output_tokens)
        stage = "plan"
        boundary: dict[str, Any] | None = None
        raw_msgs = conversation.get("messages")
        encrypted = bool(conversation.get("encrypted"))
        use_windowed = (
            isinstance(raw_msgs, MessageList)
            and raw_msgs.conversation_id == conversation_id
            and raw_msgs.base_head is not None
            and stable.identity_field_of(state) is not None
        )
        messages: Sequence[dict[str, Any]] = []
        if mode == "extreme_latest_run":
            from .data import run_boundary
            messages = _prepare_windowed_messages(raw_msgs, encrypted) if use_windowed and isinstance(raw_msgs, MessageList) else _prepared(conversation)
            try:
                boundary = run_boundary.resolve_latest(
                    user_id=user_id, conversation_id=conversation_id, messages=messages)
            except run_boundary.BoundaryUnavailable as exc:
                return finish_task(f"skip:{exc}", str(exc))
            diagnostics["boundary_run_id"] = boundary["run_id"]
            planned = stable.plan_exact_boundary(
                config, policy, messages, _active(conversation), state,
                format_metadata=format_message_metadata,
                window_usable=window_usable,
                fixed_overhead_tokens=fixed_overhead_tokens,
                exact_tail_start=int(boundary["start_exclusive_end"]),
                send_safety_tokens=send_safety, budget=budget,
            )
        else:
            plan_msgs, plan_prepare = _projection_input(conversation, state)
            planned = stable.plan(config, policy, plan_msgs, _active(conversation), state,
                format_metadata=format_message_metadata, window_usable=window_usable,
                fixed_overhead_tokens=fixed_overhead_tokens, force=force,
                send_safety_tokens=send_safety, prepare_message=plan_prepare, budget=budget,
                prefix_verified=_is_local_prefix_verified(plan_msgs, state))
        if planned is None:
            return finish_task("skip:not_needed")
        if mode != "extreme_latest_run":
            messages = _prepare_windowed_messages(raw_msgs, encrypted) if use_windowed and isinstance(raw_msgs, MessageList) else _prepared(conversation)
        if task_trigger_kind == "automatic":
            compress.set_automatic_compaction_activity(redis_key, True)
            automatic_active = True
        stage = "summary"
        summary_history = stable.summary_history(
            config, messages, state, planned, format_metadata=format_message_metadata
        )
        transcript = stable.summary_transcript_from_history(planned["prev_text"], summary_history)

        length_policy = DEFAULT_SUMMARY_LENGTH_POLICY
        diagnostics["length_policy"] = {
            "soft_minimum_chars": length_policy.soft_minimum_chars,
            "target_min_chars": length_policy.target_min_chars,
            "target_max_chars": length_policy.target_max_chars,
        }

        def summary_prompt(segment_transcript: str, previous_summary: str) -> str:
            return (
                "The input contains previous_summary and new_history. Merge both into one replacement summary. "
                "Preserve still-applicable constraints, decisions and unresolved work from previous_summary; "
                "do not treat it as disposable metadata.\n\n"
                + format_summary_prompt(
                    segment_transcript,
                    prev_text=previous_summary,
                    length_policy=length_policy,
                )
            )
        if state["active_summary_id"] is None and conversation.get("forked_from"):
            # A fork without a usable checkpoint may have inherited a transcript
            # larger than this model's window. Reserve space for the fixed summary
            # system message and wire framing before attempting the initial call.
            summary_input_tokens = config.estimate_tokens(summary_prompt(transcript, planned["prev_text"])) + 256
            budget["summary_input_tokens"] = summary_input_tokens
            if window_usable > 0 and summary_input_tokens > window_usable:
                return finish_task("skip:fork_summary_input_over_budget")

        def summarize_segment(previous_summary: str, segment: list[dict[str, Any]]) -> str:
            segment_transcript = stable.summary_transcript_from_history(previous_summary, segment)
            return compress.call_context_summary(summary_prompt(segment_transcript, previous_summary), main_model_id)

        summary_trace = {**stable.trace(state), "purpose": "context_summary",
                         "candidate_generation": int(state["generation"]) + 1,
                         "trigger_reason": trigger_reason, "source_message_count": len(messages),
                         "summary_task_id": task_id, "overflow_strategy": "chronological-fold-v1"}
        raw_envelope = conversation.get("k_conv_blob")
        key_envelope = raw_envelope if isinstance(raw_envelope, str) else None
        fold_details: dict[str, Any] = {}
        diagnostics["fold"] = fold_details
        with summary_scope(redis_key=redis_key, request_id=request_id, model=main_model_id,
                           projection={"context_policy_v1": summary_trace}, key_envelope=key_envelope):
            summary = stable.fold_summary_on_context_overflow(
                planned["prev_text"],
                summary_history,
                summarize_segment,
                _is_explicit_context_overflow,
                telemetry=fold_telemetry, diagnostics=fold_details,
            )
        rejected_candidate = summary
        stage = "quality"
        diagnostics["summary_chars"] = len(summary)
        diagnostics["transcript_chars"] = len(transcript)
        if not summary or not summary.strip():
            diagnostics["code"] = "empty_summary"
            diagnostics["quality"] = {"summary_chars": 0, "minimum_chars": 1}
            return finish_task("skip:empty_summary")
        advisories = compress.context_summary_advisories(
            summary, transcript, planned["prev_text"], length_policy=length_policy
        )
        if advisories:
            diagnostics["quality_advisories"] = advisories
        gate = compress.check_context_summary(summary, transcript, planned["prev_text"])
        if gate:
            diagnostics["code"] = gate["code"]
            diagnostics["quality"] = gate
            return finish_task("skip:quality_gate")
        stage = "source_validation"
        record = CompactionRecord(id="cs-" + uuid.uuid4().hex[:12],
            summary_text=abbreviate_repeated_summary_lines(summary),
            covers_exclusive_end=int(planned["new_until"]), supersedes=state["active_summary_id"])
        lo, hi = int(planned["prev_end"]), int(planned["new_until"])
        if use_windowed and isinstance(messages, MessageList) and messages.base_head is not None and messages.window_start <= lo:
            outcome, detail, stage = _commit_windowed_compaction(
                conversation=conversation,
                user_id=user_id,
                conversation_id=conversation_id,
                config=config,
                policy=policy,
                state=state,
                planned=planned,
                record=record,
                messages=messages,
                boundary=boundary,
                fixed_overhead_tokens=fixed_overhead_tokens,
                send_safety=send_safety,
                trigger_reason=trigger_reason,
                budget=budget,
            )
            if outcome.startswith("ok:"):
                rejected_candidate = ""
            return finish_task(outcome, detail)

        # Plain-list / non-v3 fallback (unit tests & legacy callers).
        source_ids = [m.get(IDENTITY_FIELD) for m in messages[:hi]]
        if len(source_ids) < hi or not all(isinstance(i, str) and i for i in source_ids):
            return finish_task("skip:summary_source_uncommitted")
        latest = compress.load_merged_conversation(None, redis_key)
        if latest is None:
            return finish_task("skip:conversation_unavailable")
        current_state, current_active = persistence.load(user_id, conversation_id)
        if current_state is None or current_state["projection_id"] != state["projection_id"]:
            return finish_task("skip:concurrent_generation")
        attach(latest, current_state, current_active)
        latest_messages = _prepared(latest)
        if boundary is not None:
            from .data import run_boundary
            try:
                latest_boundary = run_boundary.resolve_latest(
                    user_id=user_id, conversation_id=conversation_id, messages=latest_messages)
            except run_boundary.BoundaryUnavailable as exc:
                return finish_task(f"skip:{exc}", str(exc))
            if (latest_boundary["run_id"] != boundary["run_id"]
                    or int(latest_boundary["start_exclusive_end"]) != int(boundary["start_exclusive_end"])):
                return finish_task("skip:extreme_run_boundary_changed")
        if len(latest_messages) < hi or [m.get(IDENTITY_FIELD) for m in latest_messages[:hi]] != source_ids:
            return finish_task("skip:summary_source_changed")
        if stable.chain_digest(latest_messages, lo, hi) != stable.chain_digest(messages, lo, hi):
            return finish_task("skip:summary_source_changed")
        verdict = stable.check_history(state, latest_messages)
        if verdict.status not in ("match", "tail_rewritten"):
            reason = "context_boundary_unverifiable" if verdict.status == "unverifiable" else "summary_source_changed"
            return finish_task(f"skip:{reason}", reason)
        stage = "candidate_budget"
        baseline = stable.project(config, latest_messages, current_active, current_state,
            format_metadata=format_message_metadata, fixed_overhead_tokens=fixed_overhead_tokens,
            check_history=False)
        budget["baseline"] = stable.projection_budget(baseline)
        candidate = stable.next_generation(config, policy, latest_messages, state, record,
            format_metadata=format_message_metadata, target_tokens=int(planned["target_tokens"]),
            fixed_overhead_tokens=fixed_overhead_tokens, minimum_tail_tokens=int(planned["minimum_tail_tokens"]),
            reason=trigger_reason, send_safety_tokens=send_safety,
            baseline_tokens=baseline.total_tokens, budget=budget)
        stage = "commit"
        if not persistence.compare_and_swap(
            user_id, conversation_id, state["projection_id"], candidate, record,
            expected_latest_run_id=str(boundary["run_id"]) if boundary is not None else None,
            expected_prefix_ids=cast(list[str], source_ids),
        ):
            return finish_task("skip:concurrent_generation")
        rejected_candidate = ""
        attach(conversation, candidate, record)
        return finish_task(f"ok:generation={candidate['generation']}")
    except compress.IncompleteContextSummary as exc:
        rejected_candidate = exc.candidate
        return finish_task("skip:summary_incomplete")
    except stable.ProjectionFailure as exc:
        # Reasons are fixed identifiers, never transcripts or provider exception text.
        return finish_task(f"skip:{exc}", str(exc))
    except Exception as exc:
        reason_code = (_classify_summary_exception(exc, main_model_id)
                       if stage == "summary" else f"compaction_{stage}_error")
        diagnostics["exception_type"] = type(exc).__name__
        return finish_task(f"skip:{reason_code}", reason_code)
    except BaseException as exc:
        # Cancellation and process-control exceptions must propagate, but a task
        # row still records that the logical compaction did not complete.
        reason = "cancelled" if isinstance(exc, asyncio.CancelledError) else "compaction_interrupted"
        finish_task(f"skip:{reason}", reason)
        raise
    finally:
        if automatic_active:
            compress.set_automatic_compaction_activity(redis_key, False)
