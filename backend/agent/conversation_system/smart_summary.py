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
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple, cast

import litellm
from flops_agent.crypto import aes_gcm_decrypt

from agent.crypto_system.crypto_context import get_active_kagent
from agent.llm_system.auxiliary_model import (
    auxiliary_completion,
    auxiliary_task_litellm_bundle,
    get_auxiliary_model_id,
    temperature_kwargs,
)
from agent.llm_system import openai_responses
from agent.usage_system.metering import parse_usage_from_chunk_or_response
from infra.paths import LOGS_DIR

logger = logging.getLogger(__name__)

_USER_TEXT_LIMIT = 50
_ASSISTANT_TEXT_LIMIT = 30
_SUMMARY_FIELD_LIMIT = 30
_LLM_TIMEOUT_SECONDS = 20
_MIN_SUBSTANTIVE_USER_CHARS = 4

# Runner 的收尾在同一个 asyncio loop；检查与加入之间没有 await，因此这个进程内
# 标记能挡住 resume / 快速连续收尾造成的重复概括请求。进程重启时自然释放。
_summary_inflight_conv_keys: Set[str] = set()


def _sanitize_log_path(value: str) -> str:
    cleaned = re.sub(r"[^\w\-.]", "_", (value or "unknown").strip())
    return cleaned[:200] or "unknown"


def smart_summary_log_file_path(user_id: str, conversation_id: str) -> Path:
    """与 memstew 同目录，后台概括独立文件，绝不依赖会话 logger 的活期句柄。"""
    return (
        LOGS_DIR / "llm_logs" / _sanitize_log_path(user_id)
        / f"{_sanitize_log_path(conversation_id)}_smart_summary.log"
    )


def append_smart_summary_log(user_id: str, conversation_id: str, line: str) -> None:
    """追加一条可读文本行；后台任务独立 open/write/close，不碰会话句柄。"""
    if (os.getenv("FLOPS_SMART_SUMMARY_LOG") or "1").strip().lower() in ("0", "false", "off", "no"):
        return
    try:
        path = smart_summary_log_file_path(user_id, conversation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as log_file:
            log_file.write(line.rstrip() + "\n")
            log_file.flush()
    except Exception:
        pass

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


def is_substantive_user_message(message: Dict[str, Any]) -> bool:
    """True when ``message`` qualifies as a substantive user turn for smart summary."""
    if message.get("role") != "user":
        return False
    user_text = _clip(_message_text(message.get("content")), _USER_TEXT_LIMIT)
    return len("".join(user_text.split())) >= _MIN_SUBSTANTIVE_USER_CHARS


def _latest_user_turns(messages: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """Newest three substantive user turns plus each turn's final agent text."""
    turns: List[Tuple[str, str]] = []
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not is_substantive_user_message(message):
            continue
        user_text = _clip(_message_text(message.get("content")), _USER_TEXT_LIMIT)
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


def _summary_input_metrics(conversation_meta: Dict[str, Any], messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    impression = latest_impression_summary(conversation_meta)
    turns = _latest_user_turns(messages)
    return {
        "impression_chars": len(impression),
        "has_impression": bool(impression),
        "turns": [{"user_chars": len(user), "agent_chars": len(agent)} for user, agent in turns],
        "source_chars": len(build_smart_summary_input(conversation_meta, messages)),
    }


def _summary_from_mapping(value: Any) -> Optional[Dict[str, str]]:
    if not isinstance(value, dict):
        return None
    parsed = cast(Dict[str, Any], value)
    overall = _clip(str(parsed.get("summary_overall") or ""), _SUMMARY_FIELD_LIMIT)
    latest = _clip(str(parsed.get("summary_latest") or ""), _SUMMARY_FIELD_LIMIT)
    return {"summary_overall": overall, "summary_latest": latest} if overall and latest else None

def _first_balanced_json_object(raw: str) -> Optional[str]:
    start = raw.find("{")
    if start < 0:
        return None
    depth = 0
    quote = ""
    escaped = False
    for index, char in enumerate(raw[start:], start):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return raw[start : index + 1]
    return None
_SUMMARY_FIELD_RE = re.compile(
    r'''(?s)["'“”‘’]?\s*(summary_overall|summary_latest)\s*["'“”‘’]?\s*[:：]\s*(?:"(?P<double>(?:\\.|[^"\\])*)"|'(?P<single>(?:\\.|[^'\\])*)'|[“‘](?P<chinese>.*?)[”’]|(?P<bare>[^,}\n]+))'''
)

def _parse_summary_response(content: Any, request_id: str = "") -> Optional[Dict[str, str]]:
    raw = str(content or "").strip()
    rejected_raw = raw
    if not raw:
        logger.warning("[%s] smart summary response rejected: %.300s", request_id, rejected_raw)
        return None
    if raw.startswith("```"):
        raw = raw.strip("`").removeprefix("json").strip()
    try:
        result = _summary_from_mapping(json.loads(raw))
    except (TypeError, ValueError):
        result = None
    if result:
        return result
    if object_text := _first_balanced_json_object(raw):
        try:
            result = _summary_from_mapping(json.loads(object_text))
        except (TypeError, ValueError):
            result = None
        if result:
            return result
    fields = {
        match.group(1): next(value for value in match.group("double", "single", "chinese", "bare") if value is not None)
        for match in _SUMMARY_FIELD_RE.finditer(raw)
    }
    result = _summary_from_mapping(fields)
    if result:
        return result
    logger.warning("[%s] smart summary response rejected: %.300s", request_id, rejected_raw)
    return None

def suggest_conversation_summary_sync(
    conversation_meta: Dict[str, Any],
    messages: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
) -> Optional[Dict[str, str]]:
    """Perform exactly one small, non-streaming LLM request for a card summary."""
    result, _reason, _usage, _llm_ms = _suggest_conversation_summary_with_reason(
        conversation_meta, messages, main_model_id, request_id,
    )
    return result


def _suggest_conversation_summary_with_reason(
    conversation_meta: Dict[str, Any],
    messages: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
) -> Tuple[Optional[Dict[str, str]], str, Optional[Dict[str, int]], Optional[float]]:
    """Return a summary with the reason when no usable result can be produced."""
    source = build_smart_summary_input(conversation_meta, messages)
    if not source:
        return None, "概括素材为空", None, None
    llm_started = time.perf_counter()
    try:
        bundle = auxiliary_task_litellm_bundle(main_model_id, "title")
        litellm_model = bundle.litellm_model
        kwargs: Dict[str, Any] = {"api_key": bundle.api_key or None}
        if bundle.api_base:
            kwargs["api_base"] = bundle.api_base
        completion_args: Dict[str, Any] = {
            "model": litellm_model,
            "messages": [{"role": "system", "content": (
                "你是对话列表摘要助手。根据给出的对话级印象和最近三轮信息，输出极简中文 JSON，"
                "严格只有 summary_overall 和 summary_latest 两个字符串字段。"
                "summary_overall 写持续的整体任务（不超过 30 字）；summary_latest 写刚完成/正在进行的最新进展"
                "（不超过 30 字）；两项合计不超过 60 字。不要重复、不要寒暄、不要 Markdown、不要编造。"
            )}, {"role": "user", "content": source}],
            # deepseek-flash 等推理模型思考轨迹（reasoning_content）与正式输出共用同一份 max_tokens
            # 配额，且 deepseek 无法像部分供应商那样用 reasoning_effort/budget 单独收窄思考长度
            # （thinking_config 里 deepseek 恒为 thinking_enabled_block，只有开关，没有档位）；
            # 160 太小，思考先吃满导致正式 JSON 输出被截断为空（对应生产日志 39 次「输出为空被过滤」）。
            # 抬到 500 留出思考+两字段（各≤30字）JSON 的双重空间。
            "max_tokens": 500, "timeout": _LLM_TIMEOUT_SECONDS,
            **temperature_kwargs(litellm_model, 0), **kwargs,
        }
        if openai_responses.is_openai_market_id(bundle.logical_model_id):
            response = auxiliary_completion(
                bundle.logical_model_id,
                messages=completion_args["messages"],
                max_tokens=500,
                timeout=_LLM_TIMEOUT_SECONDS,
                **temperature_kwargs(litellm_model, 0),
            )
        else:
            try:
                response = litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                    **completion_args, response_format={"type": "json_object"},
                )
            except Exception:
                response = litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                    **completion_args,
                )
        llm_ms = round((time.perf_counter() - llm_started) * 1000, 1)
        usage = parse_usage_from_chunk_or_response(response)
        choices = getattr(response, "choices", None)
        if not choices:
            return None, "LLM 失败: 无 choices", usage, llm_ms
        message = getattr(choices[0], "message", None)
        result = _parse_summary_response(getattr(message, "content", None), request_id)
        return result, "" if result else "输出为空被过滤", usage, llm_ms
    except Exception as exc:
        logger.warning("[%s] smart conversation summary failed: %s", request_id, exc, exc_info=False)
        reason = f"LLM 失败: {type(exc).__name__}: {_clip(str(exc), 200)}"
        return None, reason, None, round((time.perf_counter() - llm_started) * 1000, 1)


async def refresh_conversation_summary_after_turn(
    redis: Any,
    conv_key: str,
    messages: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
    notify: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
    *,
    user_id: str = "",
    conversation_id: str = "",
    run_id: str = "",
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

    from .agent_run_crypto import active_agent_run_crypto, seal_summary

    protected = active_agent_run_crypto.get()
    if protected is not None and not await asyncio.to_thread(protected.authorized, redis):
        return False
    summary_model = get_auxiliary_model_id(main_model_id, "title")
    input_metrics = _summary_input_metrics({}, messages)
    result: Optional[Dict[str, str]] = None
    usage: Optional[Dict[str, int]] = None
    llm_ms: Optional[float] = None

    def write_event(status: str, reason: str = "") -> None:
        if protected is not None:
            return
        overall = (result or {}).get("summary_overall", "")
        latest = (result or {}).get("summary_latest", "")
        append_smart_summary_log(
            user_id, conversation_id,
            f"{datetime.now(timezone.utc).isoformat()} === smart_summary status={status} "
            f"reason={reason!r} request_id={request_id} conversation_id={conversation_id} "
            f"run_id={run_id} model={summary_model} "
            f"input_has_impression={input_metrics['has_impression']} "
            f"input_impression_chars={input_metrics['impression_chars']} "
            f"input_turns={input_metrics['turns']!r} input_source_chars={input_metrics['source_chars']} "
            f"llm_ms={llm_ms!r} usage={usage!r} "
            f"overall_chars={len(overall)} latest_chars={len(latest)}\n"
            f"[smart_summary overall]\n{overall}\n"
            f"[smart_summary latest]\n{latest}",
        )

    if conv_key in _summary_inflight_conv_keys:
        logger.debug("[%s] smart conversation summary already in flight", request_id)
        write_event("skipped", "in_flight")
        return False
    _summary_inflight_conv_keys.add(conv_key)
    try:
        raw = await asyncio.to_thread(redis.get, conv_key)
        if not raw:
            write_event("skipped", "conversation_missing")
            return False
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        try:
            meta = json.loads(text)
        except (TypeError, ValueError):
            write_event("skipped", "conversation_meta_invalid")
            return False
        if not isinstance(meta, dict):
            write_event("skipped", "conversation_meta_invalid")
            return False
        input_metrics = _summary_input_metrics(cast(Dict[str, Any], meta), messages)
        result, reason, usage, llm_ms = await asyncio.to_thread(
            _suggest_conversation_summary_with_reason,
            cast(Dict[str, Any], meta), messages, main_model_id, request_id,
        )
        # 超时、模型错误、非预期格式都保留旧概括：它比机械 fallback 更新，也不会因
        # 一次短暂上游故障让卡片闪回旧预览。
        if not result:
            logger.info("[%s] smart conversation summary not refreshed: %s", request_id,
                        "protected summary unavailable" if protected is not None else reason)
            write_event("skipped" if reason == "概括素材为空" else "failed", reason)
            return False
        if protected is not None:
            if not await asyncio.to_thread(protected.authorized, redis):
                return False
            summaries = {
                name: seal_summary(text, user_id, conversation_id, "sidebar:" + name)
                for name, text in result.items()
            }
            return await asyncio.to_thread(
                patch_conversation_root_meta, redis, conv_key, {"protected_smart_summary": summaries},
            )
        changed = await asyncio.to_thread(
            patch_conversation_root_meta,
            redis,
            conv_key,
            result,
            encrypt_fields=list(CONVERSATION_SMART_SUMMARY_FIELDS),
        )
        if not changed or notify is None:
            write_event("success" if changed else "skipped", "" if changed else "persist_no_change")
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
        write_event("success")
        return True
    except Exception as exc:
        write_event("failed", f"unexpected:{type(exc).__name__}")
        raise
    finally:
        _summary_inflight_conv_keys.discard(conv_key)
