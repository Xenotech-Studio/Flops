"""
对话上下文压缩：与逐条 Redis 历史共存；仅影响发给 LLM 的 messages 投影。

设计要点：
- context_summaries：归档；选定 active 后会删掉 covers_exclusive_end 大于选定值的归档（更「激进」的旧摘要）
- active_context_summary_id：当前用于 LLM 投影的一条
- covers_exclusive_end = x：摘要覆盖 messages[0:x)，LLM 为 system 摘要 + messages[x:] 逐条展开（经 tool 协议对齐）
- 配置 FLOPS_CONTEXT_COMPRESS_VERBATIM_{MIN,MAX}_CHARS：「进主模型 L1 口径」下 **合计** 字符数区间 [MIN, MAX]，
  合计 = 主 system（与 chat 首条 system 同口径估算）+ tools JSON（与 build_available_tools_for_chat 同口径）
  + 当前摘要注入（若有）+ 未压缩消息尾。
- 当合计 > MAX 时触发压缩；切分点 x 取「在 [MIN,MAX] 内尽量多压摘要」即最大的可行 x（不可行时退化为尽量满足 MIN）
- repair：先校验 active 是否长度合法且尾部字数在 [MIN,MAX]；否则在归档中选尾部在区间内的记录里 covers_exclusive_end 最大者，并 prune

启用与阈值：config.py（见 config_sample.py）。

工具结果软裁剪（L1）：仅影响发给主模型与压缩摘要的 tool 文本，Redis 仍存全文。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import litellm

from tools.auxiliary_litellm import auxiliary_task_litellm_bundle
from tools.conversation_redis_store import save_merged_conversation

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


def _cfg_int_nonneg(name: str, default: int = 0) -> int:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    try:
        return max(0, int(v))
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


def verbatim_min_chars() -> int:
    """L1 合计（主 system + 摘要注入 + 消息尾）目标下限字符数；默认 8000。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_CHARS", 8_000))


def verbatim_max_chars_limit() -> int:
    """L1 合计（主 system + 摘要注入 + 消息尾）上限；超过则触发压缩。未配置或非法时默认 100000。"""
    if _flops_config is None:
        return 100_000
    v = getattr(_flops_config, "FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_CHARS", 100_000)
    try:
        mx = int(v)
    except (TypeError, ValueError):
        mx = 100_000
    if mx <= 0:
        mx = 100_000
    return mx


def verbatim_bounds() -> Tuple[int, int]:
    """返回 (MIN, MAX)，且保证 MAX > MIN。"""
    mn = verbatim_min_chars()
    mx = verbatim_max_chars_limit()
    if mx <= mn:
        mx = mn + 1
    return mn, mx


def context_compress_verbatim_bounds() -> Dict[str, int]:
    """供管理接口等读取生效区间。"""
    mn, mx = verbatim_bounds()
    return {"verbatim_min_chars": mn, "verbatim_max_chars": mx}


def build_context_projection_l1_for_api(conversation: dict) -> Dict[str, Any]:
    """
    只读：计算当前会话在「进主模型 L1 口径」下的投影规模，供 GET 会话等 JSON 附加字段。
    不参与 Redis 持久化；与 chat_stream 中 build_llm_messages_with_context_projection 的口径一致
    （不调用 repair，避免在只读 API 上改写会话）。

    注：不含 chat_stream 首条主 system、不含 tools JSON；二者由 server 在 GET 响应中
    估算为 primary_system_l1_chars、tools_schema_l1_chars，并并入 total_projection_l1_chars。
    """
    msgs_raw = conversation.get("messages")
    msgs: List[dict] = msgs_raw if isinstance(msgs_raw, list) else []
    fmt = _default_format_metadata
    bounds = context_compress_verbatim_bounds()
    enabled = context_compress_enabled()

    tail_start = 0
    summary_injection = 0
    active = _get_active_summary(conversation)
    if active:
        e = active.get("covers_exclusive_end")
        summary_text = (active.get("summary_text") or "").strip()
        if isinstance(e, int) and e >= 0 and e <= len(msgs) and summary_text:
            tail_start = _adjust_tail_start_for_tool_protocol(msgs, e)
            summary_injection = len(SUMMARY_SYSTEM_TAG) + len(summary_text)

    tail_chars = _verbatim_slice_char_count(msgs, tail_start, len(msgs), fmt)
    total_projection = summary_injection + tail_chars

    return {
        "compress_enabled": enabled,
        "verbatim_tail_l1_chars": tail_chars,
        "verbatim_min_chars": bounds["verbatim_min_chars"],
        "verbatim_max_chars": bounds["verbatim_max_chars"],
        "summary_injection_l1_chars": summary_injection,
        "total_projection_l1_chars": total_projection,
    }


def tool_soft_trim_enabled() -> bool:
    """是否对 role=tool 的 content 做头尾保留、中间省略（主模型与压缩摘要均适用）。"""
    return _cfg_bool("FLOPS_TOOL_SOFT_TRIM_ENABLED", True)


def tool_soft_trim_max_chars() -> int:
    return max(200, _cfg_int("FLOPS_TOOL_SOFT_TRIM_MAX_CHARS", 4000))


def tool_soft_trim_head_chars() -> int:
    return max(0, _cfg_int("FLOPS_TOOL_SOFT_TRIM_HEAD_CHARS", 1500))


def tool_soft_trim_tail_chars() -> int:
    return max(0, _cfg_int("FLOPS_TOOL_SOFT_TRIM_TAIL_CHARS", 1500))


def soft_trim_tool_text(s: str) -> str:
    """
    超过 max 字符时保留头、尾各一段，中间用省略标记（与 OpenClaw context-pruning 软裁剪同思路）。
    未超长则原样返回。
    """
    if not tool_soft_trim_enabled() or not s:
        return s
    max_c = tool_soft_trim_max_chars()
    if len(s) <= max_c:
        return s
    head_n = tool_soft_trim_head_chars()
    tail_n = tool_soft_trim_tail_chars()
    marker = "\n...[middle omitted {n} chars]...\n"
    marker_room = len(marker.format(n=0)) + 32
    budget = max_c - marker_room
    if budget < 64:
        return s[:max_c] + f"\n...[truncated {len(s) - max_c} chars]"
    h = min(head_n, budget // 2)
    t = min(tail_n, budget - h)
    if h + t == 0 or h + t >= len(s):
        return s[:max_c] + f"\n...[truncated {len(s) - max_c} chars]"
    omitted = len(s) - h - t
    mid = marker.format(n=omitted)
    return s[:h] + mid + s[len(s) - t :]


def tool_content_to_trimmed_str(content: Any) -> str:
    """将 tool 消息的 content 规范为字符串再软裁剪。"""
    if content is None:
        return ""
    if isinstance(content, str):
        raw = content
    else:
        try:
            raw = json.dumps(content, ensure_ascii=False)
        except (TypeError, ValueError):
            raw = str(content)
    return soft_trim_tool_text(raw)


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


_METADATA_LINE_PREFIX = "Message metadata (not user speech): "


def _assistant_projection_char_weight(m: dict) -> int:
    """与 expand 一致：正文 + tool_calls 的 arguments 字符串长度（未再截断）。"""
    w = len(_text_from_content(m.get("content"), 10**9))
    tcs = m.get("tool_calls")
    if not isinstance(tcs, list):
        return w
    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        if not isinstance(fn, dict):
            continue
        args = fn.get("arguments")
        if isinstance(args, str):
            arg_s = args
        else:
            try:
                arg_s = json.dumps(args, ensure_ascii=False)
            except (TypeError, ValueError):
                arg_s = str(args)
        w += len(arg_s)
    return w


def _verbatim_slice_char_count(
    messages: List[dict],
    start: int,
    end: int,
    format_metadata: Callable[[dict], str],
) -> int:
    """messages[start:end) 在进主模型口径下的累计字符（与 _projection_char_weight 一致）。"""
    total = 0
    for i in range(max(0, start), min(end, len(messages))):
        m = messages[i]
        if isinstance(m, dict):
            total += _projection_char_weight(m, format_metadata)
    return total


def _prune_context_summaries_above_exclusive_end(conversation: dict, cap_exclusive_end: int) -> bool:
    """删除 covers_exclusive_end > cap 的归档（覆盖范围更激进的旧摘要）。返回是否改动了列表。"""
    summaries = conversation.get("context_summaries")
    if not isinstance(summaries, list):
        return False
    kept: List[dict] = []
    for s in summaries:
        if not isinstance(s, dict):
            continue
        ex = s.get("covers_exclusive_end")
        if isinstance(ex, int) and ex > cap_exclusive_end:
            continue
        kept.append(s)
    if len(kept) == len(summaries):
        return False
    n_drop = len(summaries) - len(kept)
    conversation["context_summaries"] = kept
    logger.info(
        "context_compress: pruned %s archive record(s) with covers_exclusive_end > %s",
        n_drop,
        cap_exclusive_end,
    )
    return True


def _projection_char_weight(msg: dict, format_metadata: Callable[[dict], str]) -> int:
    """
    单条 canonical 消息在「进主模型」口径下的字符权重：tool 用 L1 后长度；
    user 含 metadata 前置 system 等价长度；assistant 含 tool_calls 参数。
    """
    if not isinstance(msg, dict):
        return 0
    role = msg.get("role") or ""
    if role == "user":
        w = len(_text_from_content(msg.get("content"), 10**9))
        meta = msg.get("metadata")
        if isinstance(meta, dict):
            ms = format_metadata(meta).strip()
            if ms:
                w += len(_METADATA_LINE_PREFIX) + len(ms)
        return w
    if role == "assistant":
        return _assistant_projection_char_weight(msg)
    if role == "tool":
        return len(tool_content_to_trimmed_str(msg.get("content")))
    return len(_text_from_content(msg.get("content"), 10**9))


def serialize_messages_for_summary(
    messages: List[dict],
    start: int,
    end: int,
) -> str:
    """闭区间逻辑：[start, end) 与 Python slice 一致。tool 行使用与主模型相同的软裁剪。"""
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
            s = tool_content_to_trimmed_str(m.get("content"))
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


def _summary_injection_char_len_for_active(messages: List[dict], active: Optional[dict]) -> int:
    """当前 active 摘要注入长度（TAG+正文）；无效或无 active 时为 0。"""
    if not active:
        return 0
    e = active.get("covers_exclusive_end")
    summary_text = (active.get("summary_text") or "").strip()
    if not isinstance(e, int) or e < 0 or not summary_text:
        return 0
    if e > len(messages):
        return 0
    return len(SUMMARY_SYSTEM_TAG) + len(summary_text)


def _try_rehome_context_summary_from_archive(
    conversation: dict,
    msg_len: int,
    *,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> bool:
    """
    在归档中寻找 0 <= covers_exclusive_end <= msg_len 且 **合计** L1 字符数在 [MIN,MAX] 内的记录；
    合计 = primary_system + 该条摘要注入 + 尾部消息。
    若有多个，取 covers_exclusive_end 最大者。成功则设 active 并 prune 掉 e 更大的归档。
    """
    if msg_len <= 0:
        return False
    summaries = conversation.get("context_summaries") or []
    if not isinstance(summaries, list):
        return False
    msgs_raw = conversation.get("messages")
    msgs: List[dict] = msgs_raw if isinstance(msgs_raw, list) else []
    fmt = _default_format_metadata
    lo_c, hi_c = verbatim_bounds()
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))

    best_e: int = -1
    best_id: Optional[str] = None
    best_tail_chars: int = 0
    best_combined: int = 0
    for s in summaries:
        if not isinstance(s, dict):
            continue
        e = s.get("covers_exclusive_end")
        if not isinstance(e, int) or e < 0 or e > msg_len or e == msg_len:
            continue
        st = (s.get("summary_text") or "").strip()
        if len(st) < 40:
            continue
        sid = s.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        inj = len(SUMMARY_SYSTEM_TAG) + len(st)
        tail_chars = _verbatim_slice_char_count(msgs, e, msg_len, fmt)
        combined = prim + tools + inj + tail_chars
        if combined < lo_c or combined > hi_c:
            continue
        if e > best_e:
            best_e = e
            best_id = sid
            best_tail_chars = tail_chars
            best_combined = combined

    if best_id is None:
        return False
    conversation["active_context_summary_id"] = best_id
    _prune_context_summaries_above_exclusive_end(conversation, best_e)
    logger.info(
        "context_compress: rehomed active to summary id=%s covers_exclusive_end=%s "
        "(len=%s tail_chars=%s combined=%s tools=%s char_bounds=[%s,%s])",
        best_id,
        best_e,
        msg_len,
        best_tail_chars,
        best_combined,
        tools,
        lo_c,
        hi_c,
    )
    return True


def repair_stale_context_summary(
    conversation: dict,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> bool:
    """
    修正 active：长度越界时从归档重选；否则若当前 **合计** L1 不在 [MIN,MAX] 也重选。
    重选成功后 prune 更激进的归档；若无候选则清空 active。
    返回是否改动了会话字段（需写回 Redis）。
    """
    summaries = conversation.get("context_summaries")
    if not isinstance(summaries, list):
        conversation["context_summaries"] = []
    msgs = conversation.get("messages") or []
    if not isinstance(msgs, list):
        msgs = []
    L = len(msgs)
    fmt = _default_format_metadata
    lo_c, hi_c = verbatim_bounds()
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))

    active = _get_active_summary(conversation)
    if not active:
        if conversation.get("active_context_summary_id"):
            conversation["active_context_summary_id"] = None
            return True
        return False

    end_exc = active.get("covers_exclusive_end")
    stale_len = (
        not isinstance(end_exc, int)
        or end_exc < 0
        or end_exc > L
        or end_exc == L
    )
    if not stale_len:
        inj = _summary_injection_char_len_for_active(msgs, active)
        tail_c = _verbatim_slice_char_count(msgs, end_exc, L, fmt)
        combined = prim + tools + inj + tail_c
        if lo_c <= combined <= hi_c:
            return False
        logger.info(
            "context_compress: active combined=%s (primary=%s tools=%s inj=%s tail=%s) outside [%s,%s], trying archive rehome",
            combined,
            prim,
            tools,
            inj,
            tail_c,
            lo_c,
            hi_c,
        )
        if _try_rehome_context_summary_from_archive(
            conversation, L, primary_system_l1_chars=prim, tools_schema_l1_chars=tools
        ):
            return True
        logger.info("context_compress: no rehome candidate for out-of-band tail, clearing active")
        conversation["active_context_summary_id"] = None
        return True

    logger.info(
        "context_compress: active stale (covers_exclusive_end=%s len=%s), trying archive rehome",
        end_exc,
        L,
    )
    if _try_rehome_context_summary_from_archive(
        conversation, L, primary_system_l1_chars=prim, tools_schema_l1_chars=tools
    ):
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
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> Tuple[dict, bool]:
    """
    若满足阈值则生成新摘要、归档、更新 active；并写回 Redis。
    canonical messages 永不删除。
    """
    if not context_compress_enabled():
        return conversation, False

    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    repair_stale_context_summary(
        conversation, primary_system_l1_chars=prim, tools_schema_l1_chars=tools
    )
    msgs = conversation.get("messages")
    if not isinstance(msgs, list):
        return conversation, False
    if len(msgs) < 2:
        return conversation, False

    lo_c, hi_c = verbatim_bounds()
    fmt = _default_format_metadata

    active = _get_active_summary(conversation)
    prev_end = 0
    prev_text = ""
    if active and isinstance(active.get("covers_exclusive_end"), int):
        prev_end = max(0, int(active["covers_exclusive_end"]))
        prev_text = (active.get("summary_text") or "").strip()

    prev_inj = len(SUMMARY_SYSTEM_TAG) + len(prev_text) if prev_text else 0
    overhead = prim + tools + prev_inj
    tail_now = _verbatim_slice_char_count(msgs, prev_end, len(msgs), fmt)
    if overhead + tail_now <= hi_c:
        return conversation, False

    new_until = _compute_ideal_covers_exclusive_end(msgs, lo_c, hi_c, fmt, overhead=overhead)
    if new_until <= 0 or new_until >= len(msgs):
        return conversation, False
    if new_until <= prev_end:
        logger.warning(
            "[%s] context_compress: combined=%s > max=%s but ideal covers_exclusive_end=%s "
            "does not advance past prev_end=%s; skip",
            request_id,
            overhead + tail_now,
            hi_c,
            new_until,
            prev_end,
        )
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
    _prune_context_summaries_above_exclusive_end(conversation, new_until)

    try:
        save_merged_conversation(redis_client, redis_key, conversation)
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
        if k in ("timestamp", "device_id", "isMeta", "flops_attachments") or v is None:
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


def _compute_ideal_covers_exclusive_end(
    messages: List[dict],
    min_c: int,
    max_c: int,
    format_metadata: Callable[[dict], str],
    *,
    overhead: int = 0,
) -> int:
    """
    选尾起点下标 n（messages[n:] 逐字进模型，之前并进摘要），使合计 = overhead + suffix[n]。

    在存在 n 满足 min_c <= 合计 <= max_c 时：取 **最大的** 这样的 n（尽量多并进摘要），
    使合计在可行区间内 **尽量低、贴近 min_c**；在每条消息 L1 权重大于 0 时，等价于：
    当前合计 >= min_c，若尾再提前一条（n→n+1，再多并进一条）则合计 < min_c。

    overhead：主 system + tools + 当前摘要注入（压缩过程中对 n 不变的部分）。
    若无 [min_c,max_c] 内切分：先尽量压到 <= max_c，再退化为 >= min_c 的最大 n。
    最后经 tool 协议对齐尾起点（对齐后上述边际性质可能略有偏差）。
    """
    L = len(messages)
    if L <= 0:
        return 0
    oh = max(0, int(overhead))
    mc = max(0, min_c)
    xc = max(mc + 1, max_c)

    suffix = [0] * (L + 1)
    for i in range(L - 1, -1, -1):
        m = messages[i]
        w = _projection_char_weight(m, format_metadata) if isinstance(m, dict) else 0
        suffix[i] = suffix[i + 1] + w

    raw = -1
    for n in range(L - 1, -1, -1):
        s = oh + suffix[n]
        if mc <= s <= xc:
            raw = n
            break

    if raw < 0:
        for n in range(L - 1, -1, -1):
            if oh + suffix[n] <= xc:
                raw = n
                break
    if raw < 0:
        for n in range(L - 1, -1, -1):
            if oh + suffix[n] >= mc:
                raw = n
                break
    if raw < 0:
        raw = 0
    if raw >= L:
        raw = max(0, L - 1)
    return _adjust_tail_start_for_tool_protocol(messages, raw)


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
                        "content": _METADATA_LINE_PREFIX + meta_str,
                    }
                )
            out.append({"role": "user", "content": msg.get("content")})
        else:
            role = msg.get("role")
            content: Any = msg.get("content")
            if role == "tool":
                content = tool_content_to_trimmed_str(content)
            out.append({"role": role, "content": content})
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
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> List[dict]:
    """
    根据 active 摘要构造发给 LLM 的 messages：1 条 system（摘要）+ 尾部逐条展开。
    无 active 或无效时与全量展开等价。
    """
    repair_stale_context_summary(
        conversation,
        primary_system_l1_chars=primary_system_l1_chars,
        tools_schema_l1_chars=tools_schema_l1_chars,
    )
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
