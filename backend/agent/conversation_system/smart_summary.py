"""One-line conversation summary mini-agent.

The list preview stays a cheap deterministic fallback.  This module runs after a
turn has finished and replaces it, when possible, with two very short fields:
the continuing overall task and the newest progress.
"""
from __future__ import annotations

import base64
import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple, cast

import litellm
from flops_agent.crypto import aes_gcm_decrypt

from agent.crypto_system.crypto_context import get_active_kagent
from agent.llm_system.auxiliary_model import (
    get_auxiliary_model_id,
    get_litellm_model_and_kwargs,
    temperature_kwargs,
)

logger = logging.getLogger(__name__)

_USER_TEXT_LIMIT = 50
_ASSISTANT_TEXT_LIMIT = 30
_SUMMARY_FIELD_LIMIT = 30
_LLM_TIMEOUT_SECONDS = 20
_MIN_SUBSTANTIVE_USER_CHARS = 4

# Runner 的收尾在同一个 asyncio loop；检查与加入之间没有 await，因此这个进程内
# 标记能挡住 resume / 快速连续收尾造成的重复概括请求。进程重启时自然释放。
_summary_inflight_conv_keys: Set[str] = set()

__all__ = [
    "build_smart_summary_input",
    "latest_impression_summary",
    "refresh_conversation_summary_after_turn",
    "suggest_conversation_summary_sync",
]


def _clip(text: str, limit: int) -> str:
    value = " ".join((text or "").split())
    return value[:limit].rstrip()


def _message_text(content: Any) -> str:
    """Extract visible text without importing the full chat normalization graph."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for raw in cast(List[Any], content):
        if isinstance(raw, str):
            parts.append(raw)
        elif isinstance(raw, dict):
            part = cast(Dict[str, Any], raw)
            text = part.get("text")
            if part.get("type") in ("text", "input_text", "output_text") and isinstance(text, str):
                parts.append(text)
    return " ".join(parts)


def _plain_impression_summary(segment: Dict[str, Any]) -> str:
    plain = segment.get("summary")
    if isinstance(plain, str):
        return plain
    ciphertext = segment.get("summary_ciphertext")
    if not isinstance(ciphertext, str) or not ciphertext.strip():
        return ""
    k_agent = get_active_kagent()
    if k_agent is None:
        return ""
    try:
        value = json.loads(aes_gcm_decrypt(base64.b64decode(ciphertext), k_agent).decode("utf-8"))
        return value if isinstance(value, str) else ""
    except Exception:
        return ""


def latest_impression_summary(conversation_meta: Dict[str, Any]) -> str:
    """Read the newest conversation impression, including its K_agent form."""
    segments = conversation_meta.get("memory_impressions")
    if not isinstance(segments, list):
        return ""
    for raw in reversed(cast(List[Any], segments)):
        if isinstance(raw, dict):
            text = _plain_impression_summary(cast(Dict[str, Any], raw)).strip()
            if text:
                return text
    return ""


def _latest_user_turns(messages: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """Newest three substantive user turns plus each turn's final agent text."""
    turns: List[Tuple[str, str]] = []
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "user":
            continue
        user_text = _clip(_message_text(message.get("content")), _USER_TEXT_LIMIT)
        if len("".join(user_text.split())) < _MIN_SUBSTANTIVE_USER_CHARS:
            continue
        final_agent_text = ""
        for later in messages[index + 1 :]:
            if later.get("role") == "user":
                break
            if later.get("role") != "assistant" or later.get("tool_call_id") or later.get("tool_calls"):
                continue
            text = _clip(_message_text(later.get("content")), _ASSISTANT_TEXT_LIMIT)
            if text:
                final_agent_text = text
        turns.append((user_text, final_agent_text))
        if len(turns) == 3:
            break
    return list(reversed(turns))


def build_smart_summary_input(
    conversation_meta: Dict[str, Any], messages: List[Dict[str, Any]],
) -> str:
    """Build the deliberately small summary input (impression + last 3 turns)."""
    parts: List[str] = []
    impression = latest_impression_summary(conversation_meta)
    if impression:
        parts.append(f"对话级印象：{impression}")
    turns = _latest_user_turns(messages)
    for number, (user_text, agent_text) in enumerate(turns, start=1):
        parts.append(f"用户消息{number}：{user_text}")
        parts.append(f"对应最后 agent 输出{number}：{agent_text or '（尚无文本输出）'}")
    return "\n".join(parts)


def _parse_summary_response(content: Any) -> Optional[Dict[str, str]]:
    raw = str(content or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = raw.strip("`").removeprefix("json").strip()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    parsed_summary = cast(Dict[str, Any], parsed)
    overall = _clip(str(parsed_summary.get("summary_overall") or ""), _SUMMARY_FIELD_LIMIT)
    latest = _clip(str(parsed_summary.get("summary_latest") or ""), _SUMMARY_FIELD_LIMIT)
    # 半成品不足以交代任务和进展，不能覆盖上一次完整概括。
    if not overall or not latest:
        return None
    return {"summary_overall": overall, "summary_latest": latest}


def suggest_conversation_summary_sync(
    conversation_meta: Dict[str, Any],
    messages: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
) -> Optional[Dict[str, str]]:
    """Perform exactly one small, non-streaming LLM request for a card summary."""
    result, _reason = _suggest_conversation_summary_with_reason(
        conversation_meta, messages, main_model_id, request_id,
    )
    return result


def _suggest_conversation_summary_with_reason(
    conversation_meta: Dict[str, Any],
    messages: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
) -> Tuple[Optional[Dict[str, str]], str]:
    """Return a summary with the reason when no usable result can be produced."""
    source = build_smart_summary_input(conversation_meta, messages)
    if not source:
        return None, "概括素材为空"
    try:
        auxiliary_model = get_auxiliary_model_id(main_model_id, "title")
        litellm_model, kwargs = get_litellm_model_and_kwargs(auxiliary_model)
        response = litellm.completion(  # pyright: ignore[reportUnknownMemberType]
            model=litellm_model,
            messages=[
                {"role": "system", "content": (
                    "你是对话列表摘要助手。根据给出的对话级印象和最近三轮信息，输出极简中文 JSON，"
                    "严格只有 summary_overall 和 summary_latest 两个字符串字段。"
                    "summary_overall 写持续的整体任务（不超过 30 字）；summary_latest 写刚完成/正在进行的最新进展"
                    "（不超过 30 字）；两项合计不超过 60 字。不要重复、不要寒暄、不要 Markdown、不要编造。"
                )},
                {"role": "user", "content": source},
            ],
            max_tokens=160,
            timeout=_LLM_TIMEOUT_SECONDS,
            **temperature_kwargs(litellm_model, 0),
            **kwargs,
        )
        choices = getattr(response, "choices", None)
        if not choices:
            return None, "LLM 失败"
        message = getattr(choices[0], "message", None)
        result = _parse_summary_response(getattr(message, "content", None))
        return result, "" if result else "输出为空被过滤"
    except Exception as exc:
        logger.warning("[%s] smart conversation summary failed: %s", request_id, exc, exc_info=False)
        return None, "LLM 失败"


async def refresh_conversation_summary_after_turn(
    redis: Any,
    conv_key: str,
    messages: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
    notify: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
) -> bool:
    """Refresh a completed turn without disturbing the last usable summary.

    The caller creates this coroutine as a background task.  All Redis and LLM work
    remains off the event loop, while contextvars carrying K_conv/K_agent propagate
    through ``to_thread``.
    """
    from agent.conversation_system.store import (
        CONVERSATION_SMART_SUMMARY_FIELDS,
        patch_conversation_root_meta,
    )

    if conv_key in _summary_inflight_conv_keys:
        logger.debug("[%s] smart conversation summary already in flight", request_id)
        return False
    _summary_inflight_conv_keys.add(conv_key)
    try:
        raw = await asyncio.to_thread(redis.get, conv_key)
        if not raw:
            return False
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        try:
            meta = json.loads(text)
        except (TypeError, ValueError):
            return False
        if not isinstance(meta, dict):
            return False
        result, reason = await asyncio.to_thread(
            _suggest_conversation_summary_with_reason,
            cast(Dict[str, Any], meta), messages, main_model_id, request_id,
        )
        # 超时、模型错误、非预期格式都保留旧概括：它比机械 fallback 更新，也不会因
        # 一次短暂上游故障让卡片闪回旧预览。
        if not result:
            logger.info("[%s] smart conversation summary not refreshed: %s", request_id, reason)
            return False
        changed = await asyncio.to_thread(
            patch_conversation_root_meta,
            redis,
            conv_key,
            result,
            encrypt_fields=list(CONVERSATION_SMART_SUMMARY_FIELDS),
        )
        if not changed or notify is None:
            return bool(changed)
        saved_raw = await asyncio.to_thread(redis.get, conv_key)
        saved_text = saved_raw.decode("utf-8") if isinstance(saved_raw, bytes) else str(saved_raw or "")
        try:
            saved_raw_json: object = json.loads(saved_text) if saved_text else {}
        except (TypeError, ValueError):
            saved_raw_json = {}
        if isinstance(saved_raw_json, dict):
            saved = cast(Dict[str, Any], saved_raw_json)
            card: Dict[str, Any] = {
                "encrypted": bool(saved.get("encrypted")),
                "k_conv_blob": saved.get("k_conv_blob"),
            }
            for field in CONVERSATION_SMART_SUMMARY_FIELDS:
                card[field] = saved.get(field)
                card[f"{field}_ciphertext"] = saved.get(f"{field}_ciphertext")
            await notify(conv_key, card)
        return True
    finally:
        _summary_inflight_conv_keys.discard(conv_key)
