"""Dedicated X research channel through the shared Responses transport.

Only a product-issued, session-bound request can resolve a BYOK credential here.
No credential is carried in the framework Runtime or persisted in its messages.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, cast

from . import data, user_provider_keys, x_research
from .responses_backend import ResponsesBackendConfig, ResponsesUpstreamError, register, split_instructions_and_input
from .responses_metadata import NativeHistory

X_TOOL_NAMES = frozenset({"x_keyword_search", "x_semantic_search", "x_user_search", "x_thread_fetch"})
HOSTED_TOOL_NAMES = X_TOOL_NAMES | {"view_image", "view_x_video"}


@dataclass(frozen=True)
class XResearchAuthorization:
    user_id: str
    session_id: str
    model: str


def authorize_completion(kwargs: dict[str, Any]) -> None:
    binding = kwargs.pop("_x_research_authorization", None)
    if not isinstance(binding, XResearchAuthorization):
        raise ResponsesUpstreamError(403, "xAI 仅可由已授权的 X 研究会话调用。")
    x_research.require_enabled(binding.user_id, binding.model)
    meta = data.read_research_session_meta(binding.user_id, binding.session_id)
    if (meta.get("subagent_kind") != "grok" or meta.get("purpose") != x_research.PURPOSE
            or meta.get("model") != binding.model or kwargs.get("model") != binding.model):
        raise ResponsesUpstreamError(403, "X 研究会话与模型授权不匹配。")
    # Compatibility input only; an old caller cannot restore local research caps.
    for name in ("research_limits", "timeout_seconds"):
        kwargs.pop(name, None)
    key = user_provider_keys.get_user_provider_key(binding.user_id, "xai")
    if not key:
        raise ResponsesUpstreamError(401, "xAI 密钥不可用，请到设置 → 添加订阅 → Grok / xAI 重新配置。")
    kwargs["api_key"] = key
    kwargs["model"] = "grok-4.7"


def safe_error(raw: str) -> str:
    try:
        value: Any = json.loads(raw)
        detail: Any = cast(dict[str, Any], value).get("error", value) if isinstance(value, dict) else {}
        error: dict[str, Any] = cast(dict[str, Any], detail) if isinstance(detail, dict) else {}
        code = error.get("code") or error.get("type")
    except (ValueError, TypeError):
        code = None
    messages = {
        "invalid_api_key": "密钥无效，请在设置中的 Grok / xAI 更新 API Key。",
        "authentication_error": "鉴权失败，请检查专用 xAI API Key。",
        "insufficient_quota": "xAI API 团队额度不足，请查看 Console。",
        "rate_limit_exceeded": "xAI 请求限流，请稍后手动重试。",
        "model_not_found": "xAI 模型不可用，请检查 Console 模型权限。",
        "context_length_exceeded": "研究历史超过模型上下文，请新建研究。",
    }
    return "Grok X 研究：" + messages.get(code if isinstance(code, str) else "", "上游请求失败；不会自动重投可能已收费的研究。")


def validate_output_item(item: dict[str, Any]) -> None:
    if item.get("type") == "function_call":
        raise ResponsesUpstreamError(502, "X 研究返回了不允许执行的本地工具调用。")
    if item.get("type") == "custom_tool_call" and item.get("name") not in HOSTED_TOOL_NAMES:
        raise ResponsesUpstreamError(502, "X 研究返回了未知的服务端工具。")


def usage_details(usage: dict[str, Any]) -> dict[str, Any]:
    """Allowlisted provider billing facts; absent usage is never a zero bill."""
    def number(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    ticks = number(usage.get("cost_in_usd_ticks"))
    raw = usage.get("server_side_tool_usage_details")
    details = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
    result: dict[str, Any] = {"cost_status": "final" if ticks is not None else "unknown",
                              "cost_in_usd_ticks": ticks, "cost_usd": ticks / 10_000_000_000 if ticks is not None else None}
    for key in ("x_search_calls", "x_posts_fetched", "x_users_fetched"):
        result[key] = number(details.get(key))
    for key in ("input_tokens", "output_tokens"):
        result[key] = number(usage.get(key))
    return result


def _adapt(body: dict[str, Any], payload: dict[str, Any]) -> None:
    options = x_research.search_options(body.get("search_options"))
    inputs: list[dict[str, Any]] = []
    for raw in cast(list[Any], body.get("messages") or []):
        message = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
        if message.get("role") in ("system", "developer"):
            continue  # Shared builder has collected our dedicated system instructions.
        history = message.get("_responses_history")
        if isinstance(history, NativeHistory):
            inputs.extend(copy.deepcopy(history.items))  # Opaque xAI state is never rewritten.
        else:
            _, converted = split_instructions_and_input([message])
            inputs.extend(converted)
    payload.update(input=inputs, store=False, tools=[{"type": "x_search", **options}],
                   tool_choice="auto", reasoning={"effort": "medium"}, include=["reasoning.encrypted_content"])
    # Do not inherit request caps from legacy callers or shared payload defaults.
    for name in ("max_turns", "max_output_tokens", "max_tokens", "max_completion_tokens", "max_tool_calls",
                 "research_limits", "timeout", "timeout_seconds", "deadline"):
        payload.pop(name, None)
    payload.pop("previous_response_id", None)
    payload.pop("parallel_tool_calls", None)


XAI_BACKEND_CONFIG = register(ResponsesBackendConfig(
    name="xai", base_url="https://api.x.ai/v1", label="Grok", upstream_label="xAI",
    model_prefix_strip=("xai/",), store=False, use_proxy=True, chat_fallback_ok=False, read_timeout=None,
    emit_reasoning_summary=True, preserve_response_items=True, retain_incomplete_items=True,
    hosted_item_types=frozenset({"x_search_call", "custom_tool_call"}),
    validate_output_item=validate_output_item, usage_adapter=usage_details,
    payload_adapter=_adapt, safe_error=safe_error,
    consumed_params=frozenset({"search_options", "research_limits"}),
    missing_token_message="请到设置 → 添加订阅 → Grok / xAI 配置 API Key 并启用 X 检索。",
    auth_expired_prefix="xAI 密钥无效，请检查供应商配置。",
))
