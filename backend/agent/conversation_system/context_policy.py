"""Product policy, generation persistence and compaction orchestration.

No model calls on adoption. Projection descriptors contain no message bodies.
The old API fields remain mirrors; every real request restores an atomic SQLite
snapshot before preparing its budget and wire projection.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import asdict
from typing import Any

from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import FROM_SCRATCH_SUMMARY_PROMPT
from .message_metadata import format_message_metadata
from flops_agent.seams.compaction_store import CompactionRecord

from .data import context_policy as persistence

logger = logging.getLogger(__name__)
# Generation decisions are durable; new requests restore them before budgeting.
ENABLED = True


def _prepared(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    from .compress import prepare_context_history_message
    state = conversation.get(stable.STATE_KEY)
    messages: list[dict[str, Any]] = list(conversation.get("messages") or [])
    start = int(state["tail_start"]) if state else 0
    selected = set(range(start, len(messages)))
    if state:
        selected.update(state["reinject_indices"])
    for index in selected:
        messages[index] = prepare_context_history_message(dict(messages[index]))
    return messages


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
    state, active = persistence.load(user_id, conversation_id)
    if state is None:
        # Legacy summary coverage is preserved, and adoption is visibly marked.
        messages = _prepared(conversation)
        legacy = {**conversation, "messages": messages}
        legacy.pop(stable.STATE_KEY, None)
        legacy["active_context_summary_id"] = active.id if active else None
        if active:
            legacy["context_summaries"] = [
                rec for rec in legacy.get("context_summaries", []) if rec.get("id") != active.id
            ] + [asdict(active)]
        # The existing repair chooses an available valid legacy archive in memory.
        # Its result becomes visible only with the adoption transaction below.
        compress.repair_stale_context_summary(legacy, model_id=model_id)
        active = _active(legacy)
        state = stable.initial_state(*compress.context_policy_config(), messages, active,
            format_metadata=format_message_metadata, window_usable=compress.model_max_input_tokens_for(model_id) if model_id else 0,
            fixed_overhead_tokens=fixed_overhead_tokens)
        persistence.compare_and_swap(user_id, conversation_id, None, state)
        state, active = persistence.load(user_id, conversation_id)
        if state is None:
            raise stable.ProjectionFailure("context_adoption_not_persisted")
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
    return stable.project(context_policy_config()[0], _prepared(conversation), _active(conversation),
                          conversation[stable.STATE_KEY], format_metadata=format_metadata,
                          fixed_overhead_tokens=fixed_overhead_tokens)


def plan(conversation: dict[str, Any], *, model_id: str | None, fixed_overhead_tokens: int) -> dict[str, Any] | None:
    from . import compress
    try:
        return stable.plan(*compress.context_policy_config(), _prepared(conversation),
            _active(conversation), conversation[stable.STATE_KEY], format_metadata=format_message_metadata,
            window_usable=compress.model_max_input_tokens_for(model_id) if model_id else 0, fixed_overhead_tokens=fixed_overhead_tokens)
    except stable.ProjectionFailure as exc:
        logger.warning("context generation planning refused: %s", exc)
        return None


def compact(conversation: dict[str, Any], *, user_id: str, conversation_id: str, redis_key: str,
            main_model_id: str, request_id: str, fixed_overhead_tokens: int) -> str:
    from . import compress
    from agent.llm_system.request_capture import summary_scope
    ensure(user_id, conversation_id, conversation, main_model_id, fixed_overhead_tokens)
    state: dict[str, Any] = conversation[stable.STATE_KEY]
    config, policy = compress.context_policy_config()
    messages = _prepared(conversation)
    try:
        planned = stable.plan(config, policy, messages, _active(conversation), state,
            format_metadata=format_message_metadata, window_usable=compress.model_max_input_tokens_for(main_model_id),
            fixed_overhead_tokens=fixed_overhead_tokens)
        if planned is None:
            return "skip:not_needed"
        transcript = stable.summary_transcript(config, messages, state, planned,
            format_metadata=format_message_metadata, max_chars=policy.max_transcript_chars)
        user_prompt = (
            "The input contains previous_summary and new_history. Merge both into one replacement summary. "
            "Preserve still-applicable constraints, decisions and unresolved work from previous_summary; "
            "do not treat it as disposable metadata.\n\n"
            + FROM_SCRATCH_SUMMARY_PROMPT.format(transcript=transcript)
        )
        # The envelope, including the previous summary, also counts toward the input cap.
        if len(user_prompt) > policy.max_transcript_chars > 0:
            raise stable.ProjectionFailure("summary_input_budget_exceeded")
        summary_trace = {**stable.trace(state), "purpose": "context_summary",
                         "candidate_generation": int(state["generation"]) + 1,
                         "trigger_reason": "context_threshold", "source_message_count": len(messages)}
        with summary_scope(redis_key=redis_key, request_id=request_id, model=main_model_id,
                           projection={"context_policy_v1": summary_trace}):
            summary = compress.call_context_summary(user_prompt, main_model_id)
        if not summary or len(summary) < 80:
            return "skip:empty_summary"
        gate = compress.check_context_summary(summary, transcript, planned["prev_text"])
        if gate:
            return "skip:quality_gate"
        record = CompactionRecord(id="cs-" + uuid.uuid4().hex[:12], summary_text=summary,
            covers_exclusive_end=int(planned["new_until"]), supersedes=state["active_summary_id"])
        latest = compress.load_merged_conversation(None, redis_key)
        if latest is None:
            return "skip:conversation_unavailable"
        current_state, current_active = persistence.load(user_id, conversation_id)
        if current_state is None or current_state["projection_id"] != state["projection_id"]:
            return "skip:concurrent_generation"
        attach(latest, current_state, current_active)
        latest_messages = _prepared(latest)
        lo, hi = int(planned["prev_end"]), int(planned["new_until"])
        if len(latest_messages) < hi or stable.history_digest(latest_messages[lo:hi]) != stable.history_digest(messages[lo:hi]):
            return "skip:summary_source_changed"
        stable.validate_history(state, latest_messages)
        candidate = stable.next_generation(config, policy, latest_messages, state, record,
            format_metadata=format_message_metadata, target_tokens=int(planned["target_tokens"]),
            fixed_overhead_tokens=fixed_overhead_tokens, minimum_tail_tokens=int(planned["minimum_tail_tokens"]))
        # CAS rejects concurrent compaction; the re-read above includes arrivals
        # during summarization. Later arrivals still pass the final request guard.
        if not persistence.compare_and_swap(user_id, conversation_id, state["projection_id"], candidate, record):
            return "skip:concurrent_generation"
        attach(conversation, candidate, record)
        return f"ok:generation={candidate['generation']}"
    except stable.ProjectionFailure as exc:
        # Reasons are fixed identifiers, never transcripts or provider exception text.
        return f"skip:{exc}"
    except Exception as exc:
        logger.warning("context generation failed (%s); previous generation retained", type(exc).__name__)
        return "skip:context_generation_error"
