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
from flops_agent.engine.compaction import FROM_SCRATCH_SUMMARY_PROMPT, abbreviate_repeated_summary_lines
from .message_metadata import format_message_metadata
from .rejected_summary import encrypt_rejected_summary
from flops_agent.seams.compaction_store import CompactionRecord

from .data import context_policy as persistence
from .data import compaction_diagnostics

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
                      ) -> tuple[list[dict[str, Any]], stable.PrepareMessage | None]:
    """``(messages, prepare_message)`` for framework projection/plan calls."""
    if not LAZY_PREPARE or stable.identity_field_of(state) is None:
        # v1/v2 content digests need every prepared body; keep the eager form.
        return _prepared(conversation), None
    encrypted = bool(conversation.get("encrypted"))
    messages = cast(list[dict[str, Any]], conversation.get("messages") or [])

    def prepare(message: dict[str, Any]) -> dict[str, Any]:
        return _prepare_one(message, encrypted)
    return messages, prepare


def _prepared(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    """Every message prepared (decrypted): the stable form for prefix digests.

    Bounded reloads leave messages before the active summary as ciphertext, and
    which messages those are depends on the summary in force; digests of
    summarized history must not depend on that.
    """
    encrypted = bool(conversation.get("encrypted"))
    messages = cast(list[dict[str, Any]], conversation.get("messages") or [])
    return [_prepare_one(m, encrypted) for m in messages]


#: Persistence identity of a stored message. Storage issues a new ``_msg_id`` whenever
#: a message's model-visible content changes (``message_semantics``), so the ordered
#: id sequence authenticates the summarized prefix without reading message bodies.
IDENTITY_FIELD = "_msg_id"


def _reconcile(user_id: str, conversation_id: str, conversation: dict[str, Any],
               state: dict[str, Any], active: CompactionRecord | None,
               ) -> tuple[dict[str, Any], CompactionRecord | None]:
    """Verify the history and reconcile changes with a generation CAS.

    v3 (identity) generations are checked from the stored ids alone. v2 (content)
    generations are checked against prepared bodies and, on an exact match, re-keyed
    to v3; until every covered message has an id they stay v2. v1 keeps its rules.
    """
    from .compress import context_policy_config
    config = context_policy_config()[0]
    from .data import hybrid_store

    for _attempt in range(4):
        history_rows = persistence.canonical_rows(conversation_id)
        prepared_cache: list[list[dict[str, Any]]] = []

        def prepared() -> list[dict[str, Any]]:
            if not prepared_cache:
                canonical = hybrid_store.load_merged_conversation(None, user_id, conversation_id)
                if canonical is None:
                    raise stable.ProjectionFailure("context_history_missing")
                prepared_cache.append(_prepared(canonical))
            return prepared_cache[0]

        # A run can carry a shortened/stale view. Only canonical history may
        # invalidate durable state; the common v3 path reads ids, not bodies.
        identity = stable.identity_field_of(state)
        if identity:
            from .data.message import canonical_identity_prefix
            raw = [{identity: mid} for mid in canonical_identity_prefix(
                conversation_id, owner_id=user_id, count=len(history_rows))]
        else:
            raw = prepared()
        verdict = stable.check_history(state, raw)
        candidate: dict[str, Any]
        if verdict.legacy and active is not None:
            # A v1 tail hash never authenticated the summary source. Rebuild from
            # canonical history and leave the previous summary in the archive.
            candidate = stable.rebase_state(config, state, prepared(), None,
                                           reason="legacy_summary_source_unverified")
        elif verdict.status == "match":
            if identity:
                return state, active
            if verdict.legacy:
                candidate = stable.upgrade_legacy_state(state, prepared(), active)
            else:
                try:
                    # Same decisions and trust label; only the digest basis changes.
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

            history_rows = persistence.canonical_rows(conversation_id)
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
            persistence.compare_and_swap(user_id, conversation_id, expected, candidate,
                                         expected_history_rows=history_rows)
    else:
        raise stable.ProjectionFailure("context_recovery_contended")
    if state is None:
        # An archive predating projection generations has no source digest either.
        from .data import hybrid_store
        history_rows = persistence.canonical_rows(conversation_id)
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
        persistence.compare_and_swap(user_id, conversation_id, None, state,
                                     expected_history_rows=history_rows)
        state, active = persistence.load(user_id, conversation_id)
        if state is None:
            raise stable.ProjectionFailure("context_adoption_not_persisted")
    # Every request and compaction passes through here before planning or projecting,
    # so a legitimately rewritten tail is re-anchored instead of refusing every send.
    state, active = _reconcile(user_id, conversation_id, conversation, state, active)
    # Runtime-only tail edits can use an ephemeral boundary. A different prefix
    # must fail closed, without deleting the summary owned by canonical history.
    local = cast(list[dict[str, Any]], conversation.get("messages") or [])
    if stable.identity_field_of(state) is None:
        local = _prepared(conversation)
    verdict = stable.check_history(state, local)
    if verdict.status == "tail_rewritten":
        state = stable.reanchor_state(state, _prepared(conversation))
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
    return stable.project(context_policy_config()[0], messages, active,
                          state, format_metadata=format_metadata,
                          fixed_overhead_tokens=fixed_overhead_tokens, prepare_message=prepare)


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
            send_safety_tokens=safety, prepare_message=prepare, budget=preflight)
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
        messages = _prepared(conversation)
        window_usable = compress.model_max_input_tokens_for(main_model_id)
        send_safety = compress.context_wire_safe_tokens(main_model_id)
        budget.update(window_usable_tokens=window_usable, send_safety_tokens=send_safety,
                      summary_max_output_tokens=policy.max_output_tokens)
        stage = "plan"
        boundary: dict[str, Any] | None = None
        if mode == "extreme_latest_run":
            from .data import run_boundary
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
            planned = stable.plan(config, policy, messages, _active(conversation), state,
                format_metadata=format_message_metadata, window_usable=window_usable,
                fixed_overhead_tokens=fixed_overhead_tokens, force=force,
                send_safety_tokens=send_safety, budget=budget)
        if planned is None:
            return finish_task("skip:not_needed")
        if task_trigger_kind == "automatic":
            compress.set_automatic_compaction_activity(redis_key, True)
            automatic_active = True
        stage = "summary"
        summary_history = stable.summary_history(
            config, messages, state, planned, format_metadata=format_message_metadata
        )
        transcript = stable.summary_transcript_from_history(planned["prev_text"], summary_history)

        def summary_prompt(segment_transcript: str) -> str:
            return (
                "The input contains previous_summary and new_history. Merge both into one replacement summary. "
                "Preserve still-applicable constraints, decisions and unresolved work from previous_summary; "
                "do not treat it as disposable metadata.\n\n"
                + FROM_SCRATCH_SUMMARY_PROMPT.format(transcript=segment_transcript)
            )
        if state["active_summary_id"] is None and conversation.get("forked_from"):
            # A fork without a usable checkpoint may have inherited a transcript
            # larger than this model's window. Reserve space for the fixed summary
            # system message and wire framing before attempting the initial call.
            summary_input_tokens = config.estimate_tokens(summary_prompt(transcript)) + 256
            budget["summary_input_tokens"] = summary_input_tokens
            if window_usable > 0 and summary_input_tokens > window_usable:
                return finish_task("skip:fork_summary_input_over_budget")

        def summarize_segment(previous_summary: str, segment: list[dict[str, Any]]) -> str:
            segment_transcript = stable.summary_transcript_from_history(previous_summary, segment)
            return compress.call_context_summary(summary_prompt(segment_transcript), main_model_id)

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
        if not summary or len(summary) < 80:
            diagnostics["code"] = "too_short" if summary else "empty_summary"
            diagnostics["quality"] = {"summary_chars": len(summary), "minimum_chars": 80}
            return finish_task("skip:empty_summary")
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
        # The summary covers messages[0:hi). Their ids, captured with the bodies that
        # were summarized, are re-checked against storage inside the commit below.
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
        # In-memory guard only (nothing persisted): the summarized bodies equal the
        # reloaded ones, so an unsaved in-place edit of the source cannot slip through.
        if stable.chain_digest(latest_messages, lo, hi) != stable.chain_digest(messages, lo, hi):
            return finish_task("skip:summary_source_changed")
        # Arrivals and tail rewrites during summarization (cancel marks, continue,
        # regenerate after the boundary) are fine once the prefix the summary chain
        # depends on is proven intact; the new range itself was compared above.
        verdict = stable.check_history(state, latest_messages)
        if verdict.status not in ("match", "tail_rewritten"):
            reason = "context_boundary_unverifiable" if verdict.status == "unverifiable" else "summary_source_changed"
            return finish_task(f"skip:{reason}", reason)
        # The 33% target is the selection goal, not a commit gate: once optional tool
        # restorations are gone, a summary that still misses it is accepted only if the
        # request fits the same send safety line as the final request guard and is
        # strictly smaller than the current generation's projection of the same history.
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
        # CAS rejects concurrent compaction; the re-read above includes arrivals
        # during summarization. Later arrivals still pass the final request guard.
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
