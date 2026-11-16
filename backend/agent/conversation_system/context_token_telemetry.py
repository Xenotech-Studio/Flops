"""最终 LLM wire 的纯数字 token 观测。

这里不保存 prompt 原文，也不改写请求。压缩规划仍以 canonical history 为对象；本模块
只在最终 wire 已经形成后，给每个 LLM step 生成可与供应商 ``prompt_tokens`` 对账的
分层估值。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast

from agent.conversation_system.compress import estimate_image_tokens, estimate_tokens

_SUMMARY_PREFIX = "Prior conversation (compressed checkpoint)."
_REINJECT_PREFIX = "Restored context — these tool-call outputs"
_USER_METADATA_PREFIX = "Message metadata (not user speech): "


def _json_tokens(value: Any) -> int:
    try:
        return estimate_tokens(
            json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        )
    except (TypeError, ValueError):
        return estimate_tokens(str(value or ""))


def _content_tokens(content: Any) -> tuple[int, int]:
    """返回 ``(文本 token, 图片 token)``，图片 URL/base64 永不按文本重复计费。"""
    if isinstance(content, str):
        return estimate_tokens(content), 0
    if not isinstance(content, list):
        return 0, 0
    text_tokens = 0
    images = 0
    for block in cast(list[Any], content):
        if not isinstance(block, dict):
            continue
        block = cast(dict[str, Any], block)
        kind = str(block.get("type") or "")
        if kind in ("image", "image_url", "input_image"):
            images += 1
            continue
        if kind in ("text", "input_text"):
            text_tokens += estimate_tokens(str(block.get("text") or ""))
            continue
        # 未知多模态块不读取其中可能的二进制 / base64 字段；只按其结构估一个小量。
        text_tokens += _json_tokens({"type": kind})
    return text_tokens, estimate_image_tokens(images)


def _wire_shape(value: Any) -> Any:
    """保留 wire 结构、抹去图片二进制，供协议开销估算使用。"""
    if isinstance(value, list):
        values = cast(list[Any], value)
        return [_wire_shape(item) for item in values]
    if not isinstance(value, dict):
        return value
    d = cast(dict[str, Any], value)
    kind = str(d.get("type") or "")
    if kind in ("image", "image_url", "input_image"):
        return {"type": kind, "image": "<binary>"}
    out: dict[str, Any] = {}
    for key in d:
        item: Any = d[key]
        out[str(key)] = _wire_shape(item)
    return out


def build_final_wire_token_estimate(
    call_messages: list[Any],
    tools: list[Any],
    *,
    system_layers: Mapping[str, Any],
    canonical_projection_estimate: int,
) -> dict[str, Any]:
    """从最终 ``messages`` / ``tools`` 构造 ``context_token_estimate_v1``。

    ``wire_overhead_estimate`` 是有符号残差：它让分层项之和严格等于 wire
    结构估值，包含 message role、tool id/name、JSON 结构、system 段间空行及无法
    归属的 wire-only 注入。它不是供应商 usage；供应商真值在流结束后再写入。
    """
    system = {
        key: max(0, int(system_layers.get(key) or 0))
        for key in ("soul", "memory", "platform", "runtime", "skills")
    }
    history: dict[str, int] = {
        "user": 0,
        "assistant_text": 0,
        "assistant_reasoning": 0,
        "tool_calls": 0,
        "tool_results": 0,
        "summary": 0,
        "images": 0,
    }

    primary_system_seen = False
    unclassified_system = 0
    for raw in call_messages:
        if not isinstance(raw, dict):
            continue
        msg = cast(dict[str, Any], raw)
        role = str(msg.get("role") or "")
        content_tokens, image_tokens = _content_tokens(msg.get("content"))
        if role == "system":
            if not primary_system_seen:
                primary_system_seen = True
                # 分段 system 已在 build_system_prompt 时量过；这里不按拼接后的
                # 全文重复归类。
                continue
            content = msg.get("content")
            text = content if isinstance(content, str) else ""
            if text.startswith(_SUMMARY_PREFIX):
                history["summary"] += content_tokens
            elif text.startswith(_REINJECT_PREFIX):
                history["tool_results"] += content_tokens
            elif text.startswith(_USER_METADATA_PREFIX):
                history["user"] += content_tokens
            else:
                unclassified_system += content_tokens
            continue
        if role == "user":
            history["user"] += content_tokens
            history["images"] += image_tokens
            continue
        if role == "assistant":
            history["assistant_text"] += content_tokens
            history["images"] += image_tokens
            for key in ("reasoning_content", "thinking", "reasoning"):
                reasoning = msg.get(key)
                if isinstance(reasoning, str) and reasoning.strip():
                    history["assistant_reasoning"] += estimate_tokens(reasoning)
                    break
            if msg.get("tool_calls") is not None:
                history["tool_calls"] += _json_tokens(msg.get("tool_calls"))
            continue
        if role == "tool":
            history["tool_results"] += content_tokens
            history["images"] += image_tokens
            continue
        unclassified_system += content_tokens + image_tokens

    tools_schema = _json_tokens(tools or [])
    known = (
        sum(system.values())
        + tools_schema
        + sum(history.values())
        + unclassified_system
    )
    wire_shape_tokens = _json_tokens(
        {
            "messages": _wire_shape(call_messages),
            "tools": _wire_shape(tools or []),
        }
    )
    # Optional native Responses history is an estimated wire extension, never
    # provider usage. Ordinary channels keep byte-for-byte existing estimates.
    native_extra = sum(max(0, int(cast(dict[str, Any], m).get("_responses_history_extra_tokens") or 0))
                       for m in call_messages if isinstance(m, dict))
    wire_shape_tokens += native_extra
    overhead = wire_shape_tokens - known
    return {
        "calculator_version": "projection-v1",
        "system": system,
        "tools_schema": tools_schema,
        "history": history,
        "wire_overhead_estimate": overhead,
        "canonical_projection_estimate": max(0, int(canonical_projection_estimate)),
        "final_wire_estimate": wire_shape_tokens,
        "estimate_total": known + overhead,
    }


def with_provider_prompt_delta(
    estimate: Mapping[str, Any], prompt_tokens: int
) -> dict[str, Any]:
    """把供应商真值到达后的 gap 写入纯数字 ledger。"""
    out = dict(estimate)
    prompt = max(0, int(prompt_tokens))
    out["provider_usage_present"] = 1 if prompt > 0 else 0
    if prompt > 0:
        out["provider_minus_estimate"] = prompt - int(out.get("estimate_total") or 0)
    return out


__all__ = ["build_final_wire_token_estimate", "with_provider_prompt_delta"]
