"""Display-only context occupancy: one input-usage anchor plus an append-only wire delta.

The store contains counts, identities and hashes, never a request, body or credential.
Budget/compaction decisions do not consume this module. Unknown is distinct from zero.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Mapping, Optional, Sequence, cast

from agent.conversation_system.compress import prepare_context_projection, token_estimation_parameters
from agent.conversation_system.context_usage_stream import StreamEstimate
from agent.conversation_system.context_token_telemetry import build_final_wire_token_estimate
from agent.conversation_system.message_normalize import format_message_metadata, with_user_attachment_context
from agent.llm_system.context_window import default_context_window_info, model_context_window_info
from agent.llm_system.dashscope_cache import maybe_apply_dashscope_context_cache
from agent.llm_system.model_identity import market_id_of, split_owner
from agent.llm_system.reasoning_wire import reasoning_history_policy_for_model, wire_assistant_messages_for_model
from agent.llm_system.wire_prep import (
    balance_tool_calls_for_wire, build_llm_messages_with_read_pages_display_stripped,
    convert_nonfirst_system_to_user_for_local_models, strip_image_url_parts_for_nonvision_model,
)

SNAPSHOT_KEY = "context_usage_snapshot"


def fork_configuration(model_id: str) -> str:
    """Invalidate a pre-run estimate when window/estimator configuration changes."""
    from .compress import context_policy_config
    return _digest([model_id, model_context_window_info(model_id),
                    repr(context_policy_config()), repr(token_estimation_parameters())])


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _number(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _scope(user_id: str, conversation_id: str) -> str:
    return _digest([user_id, conversation_id])


def history_boundary(meta: Mapping[str, Any], messages: Sequence[dict[str, Any]], *, total: Optional[int] = None) -> dict[str, Any]:
    tail = messages[-1] if messages else {}
    return {
        "message_count": len(messages) if total is None else total,
        "last_message_id": str(tail.get("_msg_id") or tail.get("msg_id") or tail.get("id") or ""),
        "summary_id": str(meta.get("active_context_summary_id") or ""),
        "history_revision": _number(meta.get("history_revision_seq")) or 0,
    }


def input_usage_tokens(raw: Any) -> Optional[int]:
    if not isinstance(raw, Mapping):
        return None
    usage = cast(Mapping[str, Any], raw)
    if usage.get("_input_tokens_missing"):
        return None
    return _number(usage.get("prompt_tokens", usage.get("input_tokens")))


def contains_embedded_image(messages: Sequence[dict[str, Any]]) -> bool:
    # Display reconstruction deliberately does not download images. An embedded
    # image on the final wire may have been materialized from a different URL.
    for message in messages:
        content: Any = message.get("content")
        if not isinstance(content, list):
            continue
        for part in cast(list[Any], content):
            if not isinstance(part, dict):
                continue
            image: Any = cast(dict[str, Any], part).get("image_url")
            url: Any = cast(dict[str, Any], image).get("url") if isinstance(image, dict) else image
            if isinstance(url, str) and url.startswith("data:"):
                return True
    return False


def observe_wire(messages: Sequence[dict[str, Any]], tools: list[Any], *, model_id: str,
                 run_id: str, request_id: str, step: int, meta: Mapping[str, Any],
                 estimate: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    wire_list = messages if isinstance(messages, list) else list(messages)
    if estimate is None:
        estimate = build_final_wire_token_estimate(wire_list, tools, system_layers={}, canonical_projection_estimate=0)
    return {
        "model_id": model_id, "run_id": run_id, "request_id": request_id, "step": step,
        "wire_fingerprint": _digest(wire_list), "wire_message_count": len(wire_list),
        "tools_fingerprint": _digest(tools), "wire_tokens": estimate["estimate_total"],
        "summary_id": str(meta.get("active_context_summary_id") or ""),
        "history_revision": _number(meta.get("history_revision_seq")) or 0,
    }


def anchor_with_usage(observation: Mapping[str, Any], raw_usage: Any) -> Optional[dict[str, Any]]:
    tokens = input_usage_tokens(raw_usage)
    if tokens is None:
        return None
    return {**observation, "input_tokens": tokens, "observed_at": time.time()}


def project_display_wire(meta: dict[str, Any], messages: Sequence[dict[str, Any]], *, model_id: str,
                         system: str, tools: list[Any], primary_tokens: int, tools_tokens: int,
                         backfill: bool = True, pending: bool = False, primary_chars: int = 0,
                         tools_chars: int = 0, projection_model: Optional[str] = None,
                         inject_zwsp: bool = False) -> list[dict[str, Any]]:
    """Use the real projection and wire transforms, without keys, image fetches or a completion.

    An unfinished tool batch has no future result yet. Do not count synthetic dangling-call
    placeholders as if they were returned tool results. Once results land, normal balancing applies.
    """
    projection = prepare_context_projection(
        {**meta, "messages": messages}, primary_system_l1_chars=primary_chars,
        tools_schema_l1_chars=tools_chars, primary_system_l1_tokens=primary_tokens,
        tools_schema_l1_tokens=tools_tokens, format_metadata=format_message_metadata,
        model_id=projection_model or model_id, backfill=backfill,
    )
    projected = with_user_attachment_context(projection.messages, wire_only=True)
    from agent.llm_system.responses_metadata import add_projection_markers
    projected = add_projection_markers(projected, messages[projection.tail_start:], model_id)
    if inject_zwsp:
        projected = list(projected) + [{"role": "user", "content": "\u200b"}]
    wire = [{"role": "system", "content": system}] + build_llm_messages_with_read_pages_display_stripped(projected)
    wire = cast(list[dict[str, Any]], maybe_apply_dashscope_context_cache(cast(list[Mapping[str, Any]], wire), model_id))
    wire = wire_assistant_messages_for_model(model_id, wire, has_tools=bool(tools))
    wire = strip_image_url_parts_for_nonvision_model(wire, model_id)
    if not pending:
        wire = balance_tool_calls_for_wire(wire)
    return convert_nonfirst_system_to_user_for_local_models(wire, model_id)


def partial_display_estimate(wire: list[dict[str, Any]], tools: list[Any]) -> dict[str, Any] | None:
    """Display-only text/tools projection, never a total or sending budget.

    Omit whole nontext blocks (including URLs/base64) before using the existing
    estimator. Only fixed category counts leave this function.
    """
    projected: list[dict[str, Any]] = []
    omitted: dict[str, int] = {}
    useful = bool(tools)
    categories = {"image": "image", "image_url": "image", "input_image": "image",
                  "audio": "audio", "input_audio": "audio", "video": "video",
                  "input_video": "video", "file": "file", "input_file": "file"}
    for message in wire:
        item = dict(message)
        content = item.get("content")
        useful = useful or bool(item.get("tool_calls"))
        if isinstance(content, str):
            useful = useful or bool(content.strip())
        elif isinstance(content, list):
            parts: list[dict[str, Any]] = []
            for raw in cast(list[Any], content):
                part = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
                kind = str(part.get("type") or "")
                if kind in ("text", "input_text") and isinstance(part.get("text"), str):
                    parts.append({"type": kind, "text": part["text"]})
                    useful = useful or bool(part["text"].strip())
                else:
                    category = categories.get(kind, "other")
                    omitted[category] = omitted.get(category, 0) + 1
            item["content"] = parts
        projected.append(item)
    if not omitted or not useful:
        return None
    estimate = build_final_wire_token_estimate(projected, tools, system_layers={}, canonical_projection_estimate=0)
    return {"version": 1, "kind": "partial", "tokens": estimate["estimate_total"],
            "source": "text_tools_projection", "omitted": omitted}


def build_snapshot(*, user_id: str, conversation_id: str, model_id: str, run_id: str,
                   request_id: str, step: int, meta: dict[str, Any], messages: Sequence[dict[str, Any]],
                   wire: Sequence[dict[str, Any]], tools: list[Any], anchor: Optional[dict[str, Any]],
                   streaming: bool = False, projection_unverified: bool = False,
                   observation: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    if observation is None:
        observation = observe_wire(wire, tools, model_id=model_id, run_id=run_id, request_id=request_id, step=step, meta=meta)
    estimated = int(observation["wire_tokens"])
    added: Optional[int] = None
    basis = "wire_estimate"
    reason = "no_input_usage"
    if anchor is not None:
        count = int(anchor.get("wire_message_count") or 0)
        valid = (
            anchor.get("model_id") == model_id and count <= len(wire)
            and anchor.get("tools_fingerprint") == observation["tools_fingerprint"]
            and anchor.get("summary_id") == observation["summary_id"]
            and anchor.get("history_revision") == observation["history_revision"]
            and anchor.get("wire_fingerprint") == (observation["wire_fingerprint"] if count == len(wire) else _digest(wire[:count]))
            and _number(anchor.get("input_tokens")) is not None
        )
        if valid:
            delta = estimated - int(anchor["wire_tokens"])
            if delta >= 0:
                added = delta
                estimated = int(anchor["input_tokens"]) + delta
                basis = "input_usage_plus_estimate"
                reason = ""
        if basis == "wire_estimate":
            reason = "projection_changed"
    if projection_unverified:
        # A prior request used a final wire transform unavailable to this read-only
        # projection. Preserve its measured input for comparison, never substitute
        # untrimmed history or guessed image cost for the actual next payload.
        basis, reason, added = "unknown", "final_wire_unavailable", None
    return {
        "version": 1, "scope": _scope(user_id, conversation_id), "conversation_id": conversation_id,
        "model_id": model_id, "run_id": run_id, "request_id": request_id, "step": step,
        "as_of": time.time(), "basis": basis, "estimated": basis != "input_usage_plus_estimate" or added != 0,
        "current_tokens": None if projection_unverified else estimated, "estimated_added_tokens": added,
        "reason": reason, "streaming": streaming,
        "history_boundary": history_boundary(meta, messages),
        "wire_fingerprint": None if projection_unverified else observation["wire_fingerprint"], "anchor": anchor,
    }


def stream_estimator(model_id: str, *, has_tools: bool) -> StreamEstimate:
    return StreamEstimate(token_estimation_parameters(), replay_reasoning=(
        has_tools and reasoning_history_policy_for_model(model_id) != "omit"))


def stream_snapshot(snapshot: Mapping[str, Any], observation: Mapping[str, Any],
                    output: Optional[StreamEstimate], raw_usage: Any) -> dict[str, Any]:
    """Only request-local numbers; never reconstruct wire from growing history."""
    measured = input_usage_tokens(raw_usage)
    base = measured if measured is not None else _number(snapshot.get("current_tokens"))
    added = output.tokens if output is not None else None
    known = base is not None and added is not None
    anchor = anchor_with_usage(observation, raw_usage) or snapshot.get("anchor")
    return {**snapshot, "as_of": time.time(), "streaming": True, "anchor": anchor,
            "basis": ("input_usage_plus_estimate" if measured is not None else snapshot.get("basis")) if known else "unknown",
            "reason": "" if known else "stream_estimate_unavailable", "estimated": True,
            "current_tokens": base + added if base is not None and added is not None else None,
            "estimated_added_tokens": added if known else None}


def saved_anchor(meta: Mapping[str, Any], user_id: str, conversation_id: str) -> Optional[dict[str, Any]]:
    raw = meta.get(SNAPSHOT_KEY)
    if not isinstance(raw, dict):
        return None
    snapshot = cast(dict[str, Any], raw)
    if snapshot.get("scope") != _scope(user_id, conversation_id):
        return None
    anchor = snapshot.get("anchor")
    return dict(cast(dict[str, Any], anchor)) if isinstance(anchor, dict) else None


def _last_input(anchor: Any) -> Optional[dict[str, Any]]:
    if not isinstance(anchor, dict):
        return None
    anchor = cast(dict[str, Any], anchor)
    if _number(anchor.get("input_tokens")) is None:
        return None
    return {
        "tokens": anchor["input_tokens"], "model_id": anchor.get("model_id"),
        "run_id": anchor.get("run_id"), "request_id": anchor.get("request_id"),
        "step": anchor.get("step"), "at": anchor.get("observed_at"),
    }


def _legacy_input(messages: Sequence[dict[str, Any]]) -> Optional[dict[str, Any]]:
    # Bounded compatibility: historical call usage is diagnostic only. No unproven
    # boundary, completion_tokens or encrypted content is turned into a current total.
    from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
    lo = max(0, len(messages) - 64)
    if isinstance(messages, MessageList) and _is_on_running_event_loop():
        lo = max(lo, messages.window_start)
    for i in range(len(messages) - 1, lo - 1, -1):
        message = messages[i]
        metadata: dict[str, Any] = message.get("metadata") or {}
        llm_raw: Any = metadata.get("llm") or {}
        llm = cast(dict[str, Any], llm_raw) if isinstance(llm_raw, dict) else {}
        if message.get("role") != "assistant":
            continue
        tokens = _number(llm.get("prompt_tokens"))
        if tokens is not None and tokens > 0 and llm.get("model"):
            return {"tokens": tokens, "model_id": llm["model"], "run_id": message.get("run_id"),
                    "request_id": None, "step": llm.get("step"), "at": None}
    return None


def context_usage_for_api(conversation: dict[str, Any], *, user_id: str, conversation_id: str,
                          selected_model_id: str, snapshot: Optional[dict[str, Any]] = None,
                          live: bool = False) -> dict[str, Any]:
    """Allowlisted public contract. A stale, copied or foreign snapshot is never a current count."""
    rows: Any = conversation.get("messages") or []
    messages: Sequence[dict[str, Any]] = (
        cast(Sequence[dict[str, Any]], rows)
        if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes))
        else []
    )
    raw = snapshot if snapshot is not None else conversation.get(SNAPSHOT_KEY)
    state = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    own = state.get("scope") == _scope(user_id, conversation_id)
    total = _number(conversation.get("message_count"))
    boundary = history_boundary(conversation, messages, total=total)
    valid = own and (live or state.get("history_boundary") == boundary)
    # A fork's historical provider usage belongs to its parent, including its
    # model/window. It is not an observation of the child before its first run.
    last = _last_input(state.get("anchor")) if own else (None if conversation.get("forked_from") else _legacy_input(messages))
    model = str(state.get("model_id") or selected_model_id) if own else str((last or {}).get("model_id") or selected_model_id)
    # Imported histories must not read another account's live SIWC/Codex/XingChi catalog.
    foreign_owner_catalog = market_id_of(model).startswith(("siwc/", "codex/", "xingchiapi/")) and split_owner(model)[0] not in (None, user_id)
    window = default_context_window_info() if foreign_owner_catalog else model_context_window_info(model)
    if foreign_owner_catalog:
        valid = False
    if "fork_configuration" in state:
        valid = valid and model == selected_model_id and not foreign_owner_catalog
        if valid:
            valid = state["fork_configuration"] == fork_configuration(selected_model_id)
    allowed = ("run_id", "request_id", "step", "basis", "estimated", "current_tokens",
               "estimated_added_tokens", "as_of", "reason", "streaming", "history_boundary", "wire_fingerprint")
    result = {k: state.get(k) for k in allowed} if valid else {
        "run_id": (last or {}).get("run_id"), "request_id": (last or {}).get("request_id"),
        "step": (last or {}).get("step"), "basis": "unknown", "estimated": True,
        "current_tokens": None, "estimated_added_tokens": None, "as_of": time.time(),
        "reason": "history_changed" if own else "legacy_boundary_unavailable", "streaming": False,
        "history_boundary": boundary, "wire_fingerprint": None,
    }
    if valid and state.get("display_estimate") is not None:
        result["display_estimate"] = state["display_estimate"]
    result.update({"version": 1, "conversation_id": conversation_id, "model_id": model,
                   "selected_model_id": selected_model_id, "window": window, "last_input": last})
    return result
