"""
对话上下文压缩（首版）：与逐条 Redis 历史共存；仅影响发给 LLM 的 messages 投影。

设计要点：
- context_summaries：归档，只追加不删
- active_context_summary_id：当前用于 LLM 投影的一条
- covers_exclusive_end：该摘要覆盖 canonical messages[0:covers_exclusive_end]；LLM 侧用一条 system 摘要 + 从该下标起的逐条展开
- 截断/重新生成导致 active 的 covers_exclusive_end 超出当前长度时：先在归档里按「尾部明文条数」区间重选一条；否则清空 active，由下一轮 maybe_compress 用 len-KEEP_LAST 生成新摘要

启用与阈值：在仓库根目录的 config.py 中设置（见 config_sample.py 示例）。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import litellm

from tools.auxiliary_litellm import auxiliary_task_litellm_bundle

logger = logging.getLogger(__name__)

try:
    import config as _flops_config  # type: ignore
except ImportError:
    _flops_config = None


def _cfg_bool(name: str, default: bool) -> bool:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return default


def _cfg_int(name: str, default: int) -> int:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return default

SUMMARY_SYSTEM_TAG = (
    "Prior conversation (compressed checkpoint). "
    "The UI and database retain full verbatim messages; only this summary is injected for context economy.\n\n"
)

_MERGE_PROMPT = """The first block is an EXISTING summary of earlier conversation. The second block is NEW transcript messages to fold in.

Update into ONE structured summary (same language as the new messages when possible). Preserve:
- user goals, constraints, decisions, open questions
- exact file paths, IDs, URLs, errors when present

Use this exact outline:

## Goals
## Constraints / preferences
## Progress (done / in progress / blocked)
## Key decisions
## Open questions / TODOs
## Critical references (paths, IDs, links)

Existing summary:
---
{previous}
---

New messages (transcript excerpt):
---
{transcript}
---

Output ONLY the updated structured summary, no preamble."""

_INITIAL_PROMPT = """Summarize the following conversation transcript into a structured checkpoint another assistant will use to continue.

Preserve: goals, constraints, decisions, open questions, exact paths/IDs/URLs/errors when present.

Use this exact outline:

## Goals
## Constraints / preferences
## Progress (done / in progress / blocked)
## Key decisions
## Open questions / TODOs
## Critical references (paths, IDs, links)

Transcript:
---
{transcript}
---

Output ONLY the structured summary, no preamble."""


def context_compress_enabled() -> bool:
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_ENABLED", False)


def keep_last_n() -> int:
    return _cfg_int("FLOPS_CONTEXT_COMPRESS_KEEP_LAST", 8)


def min_total_messages() -> int:
    return _cfg_int("FLOPS_CONTEXT_COMPRESS_MIN_TOTAL", 20)


def min_new_messages() -> int:
    return _cfg_int("FLOPS_CONTEXT_COMPRESS_MIN_NEW", 10)


def rollback_min_verbatim_tail() -> int:
    """
    回退后从归档重选摘要时：尾部明文条数 (len - covers_exclusive_end) 的下限。
    未配置（0）时为 max(KEEP_LAST, MIN_NEW)。
    """
    v = _cfg_int("FLOPS_CONTEXT_COMPRESS_ROLLBACK_MIN_VERBATIM", 0)
    if v > 0:
        return max(1, v)
    return max(keep_last_n(), min_new_messages())


def rollback_max_verbatim_tail() -> int:
    """
    回退重选时尾部明文条数上限（不至于过多）；未配置（0）时自动为
    max(120, MIN_TOTAL*3, KEEP_LAST*10)，且不小于下限。
    """
    lo = rollback_min_verbatim_tail()
    v = _cfg_int("FLOPS_CONTEXT_COMPRESS_ROLLBACK_MAX_VERBATIM", 0)
    if v > 0:
        return max(v, lo)
    keep = keep_last_n()
    mt = min_total_messages()
    return max(lo, 120, mt * 3, keep * 10)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text_from_content(content: Any, max_chars: int = 8000) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        s = content
    elif isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text")
                if isinstance(t, str):
                    parts.append(t)
        s = "\n".join(parts)
    else:
        s = str(content)
    if len(s) > max_chars:
        return s[:max_chars] + f"\n...[truncated {len(s) - max_chars} chars]"
    return s


def serialize_messages_for_summary(
    messages: List[dict],
    start: int,
    end: int,
    *,
    tool_body_max: int = 2000,
) -> str:
    """闭区间逻辑：[start, end) 与 Python slice 一致。"""
    lines: List[str] = []
    for i in range(max(0, start), min(end, len(messages))):
        m = messages[i]
        if not isinstance(m, dict):
            continue
        role = m.get("role") or ""
        if role == "user":
            lines.append(f"[User]: {_text_from_content(m.get('content'))}")
        elif role == "assistant":
            tcs = m.get("tool_calls")
            body = _text_from_content(m.get("content"))
            if body:
                lines.append(f"[Assistant]: {body}")
            if isinstance(tcs, list) and tcs:
                for tc in tcs[:20]:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = (fn.get("name") or "") if isinstance(fn, dict) else ""
                    args = (fn.get("arguments") or "") if isinstance(fn, dict) else ""
                    arg_s = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                    if len(arg_s) > 1200:
                        arg_s = arg_s[:1200] + "..."
                    lines.append(f"[Assistant tool]: {name}({arg_s})")
        elif role == "tool":
            raw = m.get("content")
            s = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
            if len(s) > tool_body_max:
                s = s[:tool_body_max] + f"\n...[truncated {len(s) - tool_body_max}]"
            tid = m.get("tool_call_id") or ""
            lines.append(f"[Tool {tid}]: {s}")
        else:
            lines.append(f"[{role}]: {_text_from_content(m.get('content'))}")
    return "\n\n".join(lines)


def _get_active_summary(conversation: dict) -> Optional[dict]:
    aid = conversation.get("active_context_summary_id")
    if not aid or not isinstance(aid, str):
        return None
    for s in conversation.get("context_summaries") or []:
        if isinstance(s, dict) and s.get("id") == aid:
            return s
    return None


def _try_rehome_context_summary_from_archive(conversation: dict, msg_len: int) -> bool:
    """
    在 context_summaries 中寻找仍适用于当前长度的记录：0 <= covers_exclusive_end <= msg_len，
    且尾部明文条数 (msg_len - E) 落在 [rollback_min_verbatim_tail, rollback_max_verbatim_tail]。
    若有多个，取 covers_exclusive_end 最大者（压缩最强）。成功则设置 active_context_summary_id。
    """
    if msg_len <= 0:
        return False
    summaries = conversation.get("context_summaries") or []
    if not isinstance(summaries, list):
        return False
    lo = rollback_min_verbatim_tail()
    hi = rollback_max_verbatim_tail()
    if lo > hi:
        hi = lo

    best_e: int = -1
    best_id: Optional[str] = None
    for s in summaries:
        if not isinstance(s, dict):
            continue
        e = s.get("covers_exclusive_end")
        if not isinstance(e, int) or e < 0 or e > msg_len:
            continue
        st = (s.get("summary_text") or "").strip()
        if len(st) < 40:
            continue
        sid = s.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        tail = msg_len - e
        if tail < lo or tail > hi:
            continue
        if e > best_e:
            best_e = e
            best_id = sid

    if best_id is None:
        return False
    conversation["active_context_summary_id"] = best_id
    logger.info(
        "context_compress: rehomed active to summary id=%s covers_exclusive_end=%s "
        "(len=%s verbatim_tail=%s, bounds=[%s,%s])",
        best_id,
        best_e,
        msg_len,
        msg_len - best_e,
        lo,
        hi,
    )
    return True


def repair_stale_context_summary(conversation: dict) -> bool:
    """
    若 active 无效（covers_exclusive_end 非法或大于当前消息长度，常见于截断/重新生成回退）：
    先在 context_summaries 归档中按「尾部明文条数在配置的合理区间内」重选一条启用；
    若无合适记录则清空 active（随后 maybe_compress 可按 len - KEEP_LAST 生成新摘要）。
    返回是否改动了会话字段（需写回 Redis）。
    """
    summaries = conversation.get("context_summaries")
    if not isinstance(summaries, list):
        conversation["context_summaries"] = []
    msgs = conversation.get("messages") or []
    if not isinstance(msgs, list):
        msgs = []
    L = len(msgs)

    active = _get_active_summary(conversation)
    if not active:
        if conversation.get("active_context_summary_id"):
            conversation["active_context_summary_id"] = None
            return True
        return False

    end_exc = active.get("covers_exclusive_end")
    stale = not isinstance(end_exc, int) or end_exc < 0 or end_exc > L
    if not stale:
        return False

    logger.info(
        "context_compress: active stale (covers_exclusive_end=%s len=%s), trying archive rehome",
        end_exc,
        L,
    )
    if _try_rehome_context_summary_from_archive(conversation, L):
        return True

    logger.info("context_compress: no archive rehome candidate, clearing active")
    conversation["active_context_summary_id"] = None
    return True


def _call_summary_llm(
    user_prompt: str,
    main_model_id: str,
) -> str:
    bundle = auxiliary_task_litellm_bundle(main_model_id or "", "title")
    if not bundle.api_key:
        raise RuntimeError("No API key for context compress auxiliary model")
    kwargs: Dict[str, Any] = dict(api_key=bundle.api_key)
    if bundle.api_base:
        kwargs["api_base"] = bundle.api_base
    resp = litellm.completion(
        model=bundle.litellm_model,
        messages=[
            {
                "role": "system",
                "content": "You compress conversation transcripts into factual structured notes. "
                "Do not role-play; output only the requested sections.",
            },
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        max_tokens=4096,
        **kwargs,
    )
    choice = resp.choices[0].message
    text = getattr(choice, "content", None) or ""
    if isinstance(text, list):
        text = "".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in text
        )
    return (text or "").strip()


def maybe_compress_and_update_conversation(
    conversation: dict,
    *,
    main_model_id: str,
    redis_client: Any,
    redis_key: str,
    request_id: str = "",
) -> Tuple[dict, bool]:
    """
    若满足阈值则生成新摘要、归档、更新 active；并写回 Redis。
    canonical messages 永不删除。
    """
    if not context_compress_enabled():
        return conversation, False

    repair_stale_context_summary(conversation)
    msgs = conversation.get("messages")
    if not isinstance(msgs, list):
        return conversation, False

    keep = keep_last_n()
    if len(msgs) <= keep + 1:
        return conversation, False
    if len(msgs) < min_total_messages():
        return conversation, False

    active = _get_active_summary(conversation)
    prev_end = 0
    prev_text = ""
    if active and isinstance(active.get("covers_exclusive_end"), int):
        prev_end = max(0, int(active["covers_exclusive_end"]))
        prev_text = (active.get("summary_text") or "").strip()

    new_until = len(msgs) - keep
    if new_until <= prev_end:
        return conversation, False
    new_span_len = new_until - prev_end
    if new_span_len < min_new_messages():
        return conversation, False

    transcript = serialize_messages_for_summary(msgs, prev_end, new_until)
    if len(transcript.strip()) < 200:
        return conversation, False

    try:
        if prev_text:
            user_prompt = _MERGE_PROMPT.format(previous=prev_text, transcript=transcript)
        else:
            user_prompt = _INITIAL_PROMPT.format(transcript=transcript)
        summary_text = _call_summary_llm(user_prompt, main_model_id)
    except Exception as e:
        logger.warning(
            "[%s] context_compress: LLM failed, skip compress: %s",
            request_id,
            e,
            exc_info=False,
        )
        return conversation, False

    if not summary_text or len(summary_text) < 80:
        logger.warning("[%s] context_compress: empty/short summary, skip", request_id)
        return conversation, False

    summaries = conversation.get("context_summaries")
    if not isinstance(summaries, list):
        summaries = []
        conversation["context_summaries"] = summaries

    new_id = f"cs-{uuid.uuid4().hex[:12]}"
    old_active_id = conversation.get("active_context_summary_id")
    record = {
        "id": new_id,
        "created_at": _utc_iso(),
        "summary_text": summary_text,
        "covers_exclusive_end": new_until,
        "supersedes": old_active_id if isinstance(old_active_id, str) else None,
    }
    summaries.append(record)
    conversation["active_context_summary_id"] = new_id

    try:
        redis_client.set(redis_key, json.dumps(conversation))
        logger.info(
            "[%s] context_compress: new summary id=%s covers_exclusive_end=%s archived=%s",
            request_id,
            new_id,
            new_until,
            len(summaries),
        )
    except Exception as e:
        logger.error("[%s] context_compress: redis save failed: %s", request_id, e)
        return conversation, False

    return conversation, True


def _default_format_metadata(meta: dict) -> str:
    parts: List[str] = []
    if meta.get("timestamp"):
        parts.append(f"sent_at={meta['timestamp']}")
    if meta.get("device_id"):
        parts.append(f"device_id={meta['device_id']}")
    for k, v in meta.items():
        if k in ("timestamp", "device_id") or v is None:
            continue
        parts.append(f"{k}={v}")
    return "; ".join(parts) if parts else ""


def _adjust_tail_start_for_tool_protocol(messages: List[dict], start_idx: int) -> int:
    """
    压缩切分点落在「工具轮」中间时，尾部会从 role=tool 开始；OpenAI/Dashscope 等要求 tool
    必须紧跟在带 tool_calls 的 assistant 之后。若检测到以 tool 开头，则向前对齐到该轮 assistant，
    否则丢弃首部孤立的 tool 块。
    """
    n = len(messages)
    if start_idx <= 0 or start_idx >= n:
        return start_idx
    if messages[start_idx].get("role") != "tool":
        return start_idx
    j = start_idx - 1
    while j >= 0 and messages[j].get("role") == "tool":
        j -= 1
    if j >= 0 and messages[j].get("role") == "assistant" and messages[j].get("tool_calls"):
        if j < start_idx:
            logger.info(
                "context_compress: tail start %s was tool; extended backward to assistant with tool_calls at %s",
                start_idx,
                j,
            )
        return j
    k = start_idx
    while k < n and messages[k].get("role") == "tool":
        k += 1
    if k > start_idx:
        logger.warning(
            "context_compress: orphan tool block at tail start %s..%s, skipping to %s",
            start_idx,
            k - 1,
            k,
        )
    return k


def expand_canonical_to_llm_messages(
    messages: List[dict],
    *,
    start_idx: int = 0,
    end_idx: Optional[int] = None,
    format_metadata: Optional[Callable[[dict], str]] = None,
) -> List[dict]:
    """与 server.py chat_stream 中逐条展开逻辑保持一致（user metadata -> 前置 system）。"""
    fmt = format_metadata or _default_format_metadata
    end = len(messages) if end_idx is None else min(end_idx, len(messages))
    out: List[dict] = []
    for msg in messages[start_idx:end]:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "user" and "metadata" in msg and isinstance(msg["metadata"], dict):
            meta_str = fmt(msg["metadata"])
            if meta_str:
                out.append(
                    {
                        "role": "system",
                        "content": f"Message metadata (not user speech): {meta_str}",
                    }
                )
            out.append({"role": "user", "content": msg.get("content")})
        else:
            out.append({"role": msg.get("role"), "content": msg.get("content")})
            llm_msg = out[-1]
            if "tool_calls" in msg:
                llm_msg["tool_calls"] = msg["tool_calls"]
            if "tool_call_id" in msg:
                llm_msg["tool_call_id"] = msg["tool_call_id"]
    return out


def build_llm_messages_with_context_projection(
    messages: List[dict],
    conversation: dict,
    *,
    format_metadata: Optional[Callable[[dict], str]] = None,
) -> List[dict]:
    """
    根据 active 摘要构造发给 LLM 的 messages：1 条 system（摘要）+ 尾部逐条展开。
    无 active 或无效时与全量展开等价。
    """
    repair_stale_context_summary(conversation)
    active = _get_active_summary(conversation)
    if not active:
        return expand_canonical_to_llm_messages(messages, format_metadata=format_metadata)

    end_exc = active.get("covers_exclusive_end")
    summary_text = (active.get("summary_text") or "").strip()
    if not isinstance(end_exc, int) or end_exc < 0 or not summary_text:
        return expand_canonical_to_llm_messages(messages, format_metadata=format_metadata)
    if end_exc > len(messages):
        return expand_canonical_to_llm_messages(messages, format_metadata=format_metadata)

    tail_start = _adjust_tail_start_for_tool_protocol(messages, end_exc)
    tail = expand_canonical_to_llm_messages(
        messages,
        start_idx=tail_start,
        format_metadata=format_metadata,
    )
    prefix = {
        "role": "system",
        "content": SUMMARY_SYSTEM_TAG + summary_text,
    }
    return [prefix] + tail
