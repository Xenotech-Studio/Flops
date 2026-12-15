"""Codex thin channel configuration for the shared Responses transport/converter."""
from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any, cast

from agent.llm_system.codex_catalog import API_BASE, auth_headers
from agent.llm_system.responses_backend import ResponsesBackendConfig, ResponsesUpstreamError, register, split_instructions_and_input
from agent.llm_system.responses_metadata import NativeHistory


def safe_error(raw: str) -> str:
    try:
        data = json.loads(raw)
        detail = data.get("error", data)
        code = cast(dict[str, Any], detail).get("code") or cast(dict[str, Any], detail).get("type") if isinstance(detail, dict) else detail
    except (ValueError, AttributeError):
        code = None
    allowed = {"rate_limit_exceeded", "usage_limit_reached", "insufficient_quota", "model_not_found",
               "invalid_request_error", "context_length_exceeded", "invalid_encrypted_content", "server_error",
               "invalid_api_key", "authentication_error", "access_denied", "response_protection_unavailable"}
    return "Codex: " + (code if isinstance(code, str) and code in allowed else "upstream_request_failed")


def session_cache_key(user_id: str, conversation_id: str) -> str:
    """Opaque, tenant-bound conversation identity; stable across runs and restarts."""
    if not user_id or not conversation_id:
        raise ValueError("Codex cache session requires an owner and conversation")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(
        ["flops", "codex", user_id, conversation_id], separators=(",", ":"))))


_ALLOWED_WIRE_SERVICE_TIERS = frozenset({"priority", "ultrafast"})


def _safe_routing_value(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > 128:
        return ""
    if any(ord(c) < 33 or ord(c) >= 127 or c in (";", "\r", "\n") for c in text):
        return ""
    return text


def _session_headers(payload: Mapping[str, Any]) -> Mapping[str, str]:
    # Official codex core/client.rs: ChatGPT cache affinity uses session-id, and
    # accelerated service tiers attach x-codex-routing-hint: model={model};tier={tier}.
    # Standard requests (no service_tier) keep exact existing headers unchanged.
    headers: dict[str, str] = {}
    value = payload.get("prompt_cache_key")
    if isinstance(value, str):
        try:
            if str(uuid.UUID(value)) == value:
                headers["session-id"] = value
                headers["thread-id"] = value
        except ValueError:
            pass
    tier = _safe_routing_value(payload.get("service_tier"))
    if tier in _ALLOWED_WIRE_SERVICE_TIERS:
        model = _safe_routing_value(payload.get("model"))
        if model:
            headers["x-codex-routing-hint"] = f"model={model};tier={tier}"
    return headers


def _adapt(body: dict[str, Any], payload: dict[str, Any]) -> None:
    if "service_tier" in payload:
        raw_tier = payload.get("service_tier")
        if not isinstance(raw_tier, str):
            raise ResponsesUpstreamError(400, "unsupported Codex service_tier")
        normalized_tier = raw_tier.strip().lower()
        if not normalized_tier or normalized_tier in ("default", "standard"):
            payload.pop("service_tier", None)
        elif normalized_tier in ("fast", "priority"):
            payload["service_tier"] = "priority"
        elif normalized_tier == "ultrafast":
            payload["service_tier"] = "ultrafast"
        else:
            raise ResponsesUpstreamError(400, "unsupported Codex service_tier")
    payload.setdefault("instructions", "You are a helpful assistant.")
    include = list(payload.get("include") or [])
    if "reasoning.encrypted_content" not in include:
        include.append("reasoning.encrypted_content")
    payload["include"] = include
    if body.get("reasoning_summary") in ("auto", "concise", "detailed"):
        payload.setdefault("reasoning", {})["summary"] = body["reasoning_summary"]
    # Replace only the exact unchanged assistant whose native state was decrypted
    # by the product. Displayable summaries can never enter this path as reasoning.
    native_input: list[dict[str, Any]] = []
    history_started = False
    for raw_message in cast(list[Any], body.get("messages") or []):
        message = cast(dict[str, Any], raw_message) if isinstance(raw_message, dict) else {}
        if str(message.get("role") or "").strip() in ("system", "developer"):
            text, _ = split_instructions_and_input([message])
            if history_started and text:
                native_input.append({"type": "message", "role": "developer",
                                     "content": [{"type": "input_text", "text": text}]})
            continue  # Leading instructions were already collected by the shared builder.
        history_started = True
        history = message.get("_responses_history")
        if isinstance(history, NativeHistory):
            native_input.extend(copy.deepcopy(history.items))
        else:
            _, converted = split_instructions_and_input([message])
            native_input.extend(converted)
    for item in native_input:
        item.pop("id", None)  # store:false input contains whole items, never stored item references.
        if item.get("type") in {"message", "reasoning"}:
            item.pop("status", None)
        call_id = item.get("call_id")
        if isinstance(call_id, str) and len(call_id) > 64:
            item["call_id"] = hashlib.sha256(call_id.encode()).hexdigest()
    payload["input"] = native_input
    # Hosted search history requires the corresponding upstream tool declaration.
    if any(item.get("type") == "web_search_call" for item in native_input):
        tools = payload.setdefault("tools", [])
        if not any(tool.get("type") == "web_search" for tool in tools):
            tools.append({"type": "web_search"})
    # Opt-in hosted declarations only, never local executable tool calls.
    for raw_tool in cast(list[Any], body.get("responses_tools") or []):
        if isinstance(raw_tool, dict):
            tool = cast(dict[str, Any], raw_tool)
            if tool.get("type") != "web_search":
                raise ResponsesUpstreamError(400, "unsupported Codex hosted tool declaration")
            payload.setdefault("tools", []).append(dict(tool))


CODEX_BACKEND_CONFIG = register(ResponsesBackendConfig(
    name="codex", base_url=API_BASE, label="Codex", upstream_label="ChatGPT Codex",
    store=False, emit_reasoning_summary=True, use_proxy=True, preserve_message_order=True,
    request_headers=auth_headers, payload_headers=_session_headers, safe_error=safe_error, preserve_response_items=True,
    forward_params={"include": "include", "text": "text", "service_tier": "service_tier", "prompt_cache_key": "prompt_cache_key"},
    consumed_params=frozenset({"reasoning_summary", "responses_tools", "max_tokens", "max_completion_tokens", "max_output_tokens"}),
    payload_adapter=_adapt, missing_token_message="Codex 未连接，请到设置添加 Codex 订阅。",
    auth_expired_prefix="Codex 授权失效，请重新连接。", chat_fallback_ok=False,
))
