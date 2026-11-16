"""Per-attempt identity shared by the product SSE and persisted assistant metadata."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, Optional, cast


def identity_from_meta(meta: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(meta, dict):
        return None
    meta = cast(Dict[str, Any], meta)
    if not all(isinstance(meta.get(k), str) and meta[k] for k in ("request_id", "run_id")):
        return None
    if not all(type(meta.get(k)) is int and meta[k] > 0 for k in ("step", "attempt")):
        return None
    return {k: meta[k] for k in ("request_id", "run_id", "step", "attempt")}


def new_call_identity(run_id: str, step: int, previous: Any = None) -> Dict[str, Any]:
    prior = identity_from_meta(previous)
    attempt = prior["attempt"] + 1 if prior and prior["run_id"] == run_id and prior["step"] == step else 1
    return {"request_id": uuid.uuid4().hex, "run_id": run_id, "step": step, "attempt": attempt}


def tool_call_identity(messages: Any, tool_ids: Any) -> Optional[Dict[str, Any]]:
    ids = set(tool_ids)
    for message in reversed(messages):
        if message.get("role") == "assistant" and any(t.get("id") in ids for t in message.get("tool_calls", [])):
            return identity_from_meta(message.get("metadata", {}).get("llm"))
    return None


def scope_sse(frame: str, identity: Optional[Dict[str, Any]]) -> str:
    """Add identity without changing legacy frame types or data when unscoped."""
    if not identity or not frame.startswith("data:"):
        return frame
    try:
        payload = json.loads(frame[5:].strip())
    except (ValueError, TypeError):
        return frame
    if not isinstance(payload, dict):
        return frame
    payload = cast(Dict[str, Any], payload)
    kind = payload.get("type")
    scoped = kind in {
        "llm_call_start", "llm_call_end", "thinking", "thinking_delta", "step_complete",
        "llm_retrying", "llm_attempt_reset", "provider_activity", "cancelled",
        "tool_start", "tool_stream", "tool_result", "tool_result_chunk",
        "tool_call_start", "tool_call_delta", "tool_call_ready", "tool_call_executing", "tool_call_done",
        "interaction_requested", "ask_user_question_required", "suspended_awaiting_user",
    } or (kind is None and "content" in payload)
    if not scoped:
        return frame
    payload["llm_call"] = identity
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
