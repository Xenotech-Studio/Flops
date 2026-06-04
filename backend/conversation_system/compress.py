"""
对话上下文压缩：与逐条 Redis 历史共存；仅影响发给 LLM 的 messages 投影。

设计要点：
- context_summaries：归档；选定 active 后会删掉 covers_exclusive_end 大于选定值的归档（更「激进」的旧摘要）
- active_context_summary_id：当前用于 LLM 投影的一条
- covers_exclusive_end = x：摘要覆盖 messages[0:x)，LLM 为 system 摘要 + messages[x:] 逐条展开（经 tool 协议对齐）
- 配置 FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_CHARS / MAX_CHARS（软上限）/ HARD_MAX_CHARS：「进主模型 L1 口径」下合计字符数。
  合计 = 主 system + tools JSON + 当前摘要注入（若有）+ 未压缩消息尾。
  切分与 repair 的区间上界为 **软上限**；**硬上限** 仅用于「是否阻塞等待排空压缩」。
- 可选 FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_CHARS / MIN_TAIL_MESSAGES：verbatim 尾部另需满足
  至少若干 L1 字符与至少若干条 canonical 消息（user/assistant/tool 均计数）；全文不足时按实际放宽。
- 软上限 FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_CHARS：合计超过则 **异步** 派发压缩（已有任务在跑则跳过）。
- 硬上限 FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_CHARS（须 > 软上限）：合计超过则 **阻塞等待**
  当前会话压缩任务跑完（无任务时同步跑一轮 worker），并刷新内存中的摘要字段后再继续主模型请求。
- 切分点仍按 [MIN, 软上限] 计算（尽量使新合计落在该区间），且须满足尾部下限。
- repair：先校验 active 是否长度合法且尾部与合计在约束内；否则在归档中选满足约束的记录里 covers_exclusive_end 最大者，并 prune

启用与阈值：config.py（见 config_sample.py）。

工具结果软裁剪（L1）：仅影响发给主模型与压缩摘要的 tool 文本，Redis 仍存全文。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import litellm

from llm_system.auxiliary_model import (
    auxiliary_task_litellm_bundle,
    get_litellm_model_and_kwargs,
)
from common.proxy_config import llm_proxy_env_for_model
from conversation_system.store import (
    append_compaction_record_and_set_active,
    load_merged_conversation,
    update_root_meta_active_summary_id,
)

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

REINJECT_SYSTEM_TAG = (
    "Restored context — these tool-call outputs from earlier in this conversation are "
    "reproduced verbatim (after L1 soft-trim) for continuity. Their surrounding turns are "
    "compressed into the summary above; this block keeps the actual results addressable.\n\n"
)

# 单一 prompt：每次都从 messages[0..new_until) 的完整 transcript 重新生成，不再喂上一代摘要做 merge —
# 因此不会发生「上一代跳针/退化被 merge 进下一代」的代际衰减。
_FROM_SCRATCH_PROMPT = """You compress a conversation transcript so another assistant can continue working seamlessly from this checkpoint.

LANGUAGE: Write the summary in the SAME LANGUAGE as the bulk of the transcript. If the transcript is predominantly Chinese (Han characters), the summary MUST be in Chinese — do NOT switch to English bullet style. If mixed, follow the primary language; only use the other language inside verbatim quotes.

LENGTH: Aim for a substantial summary — typically 4000–10000 characters for a long transcript. Do not abbreviate aggressively; preserve specificity over brevity. The downstream assistant relies entirely on this summary for everything older than the verbatim tail.

PRESERVE VERBATIM where they appear:
- File paths, document IDs, URLs, model names, error strings, numeric metrics (PSNR / SSIM / sizes / counts / timestamps)
- Every user-stated rule, convention, or agreement — quote the user's own wording (e.g. `用户原话: "..."` / `the user said: "..."`). These are load-bearing for future behavior.
- The user's intent and goal across the most recent turns (do not paraphrase it away)
- Key tool-call results the user later referenced (file reads, command outputs, document reads)

OUTLINE (use these section headings, in this order; keep a heading even if its body is short):

## Goals
## Constraints / preferences  (← include all user-stated rules / conventions / "from now on …" agreements; quote the user)
## Progress (done / in progress / blocked)
## Key decisions
## Open questions / TODOs
## Critical references (paths, IDs, links, key tool-call results — paste enough of each result that the next assistant can use it without re-running the tool)
## Recent context (turn-by-turn summary of the last ~10 user/assistant turns so continuity is preserved)

Transcript:
---
{transcript}
---

Output ONLY the structured summary. No preamble. No closing remarks. Match the transcript's language."""


def context_compress_enabled() -> bool:
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_ENABLED", False)


def verbatim_min_chars() -> int:
    """L1 合计（主 system + 摘要注入 + 消息尾）目标下限字符数；默认 8000。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_CHARS", 8_000))


def verbatim_max_chars_limit() -> int:
    """软上限：L1 合计超过则触发（异步）压缩。未配置或非法时默认 100000。"""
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


def verbatim_hard_max_chars() -> int:
    """
    硬上限：L1 合计超过则须等待压缩完成后再继续主请求。
    未配置时默认 软上限 + 50000；非法或 ≤ 软上限时抬到 软上限 + 1。
    """
    soft = verbatim_max_chars_limit()
    if _flops_config is None:
        return max(soft + 1, soft + 50_000)
    v = getattr(_flops_config, "FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_CHARS", None)
    if v is None:
        return max(soft + 1, soft + 50_000)
    try:
        h = int(v)
    except (TypeError, ValueError):
        h = soft + 50_000
    if h <= soft:
        h = soft + 1
    return h


def verbatim_bounds() -> Tuple[int, int]:
    """返回 (MIN, 软上限 MAX)，且保证 MAX > MIN。切分与 repair 区间均对软上限。"""
    mn = verbatim_min_chars()
    mx = verbatim_max_chars_limit()
    if mx <= mn:
        mx = mn + 1
    return mn, mx


def verbatim_min_tail_chars() -> int:
    """verbatim 尾部（tool 对齐后）至少保留的 L1 字符数；0 表示不启用。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_CHARS", 0))


def verbatim_min_tail_messages() -> int:
    """verbatim 尾部至少保留的 canonical 消息条数（任意 role）；0 表示不启用。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_MESSAGES", 0))


def reserved_tail_messages() -> int:
    """
    强制保留为 raw 不被压缩的最近 N 条消息（硬地板）：选 covers_exclusive_end 时 clamp 到
    `len(messages) - N`。与 verbatim_min_tail_messages（按 L1 字符约束尾部）正交：这一条按
    *条数* 兜底，避免大消息把尾部硬塞满后压缩边界仍越界。
    """
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_RESERVED_TAIL_MSGS", 20))


def reinject_tool_results_count() -> int:
    """build LLM messages 时从已压缩区追加注入的最近 tool 结果条数；0 关闭。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_REINJECT_TOOL_READS", 6))


def reinject_budget_chars() -> int:
    """re-inject 块的字符预算（系统消息）。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_REINJECT_BUDGET_CHARS", 24_000))


def quality_gate_enabled() -> bool:
    """生成的新摘要要不要过质量门（语言/长度/跳针）才允许 set active。"""
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_QUALITY_GATE_ENABLED", True)


def max_output_tokens() -> int:
    """压缩调用的 max_tokens；默认 16384（主模型可承受）。"""
    return max(512, _cfg_int("FLOPS_CONTEXT_COMPRESS_MAX_OUTPUT_TOKENS", 16_384))


def max_transcript_chars_for_summary() -> int:
    """
    feed 给压缩 LLM 的 transcript L1 字符上限。新策略「每次从 msg[0] 重头生成」时，长会话
    transcript 可能极大，超过此值则从最早一端做硬截断（前置截断标记）。
    """
    return max(20_000, _cfg_int("FLOPS_CONTEXT_COMPRESS_MAX_TRANSCRIPT_CHARS", 80_000))


# --- 摘要质量检测（gates） ---

def _cjk_char_ratio(s: str) -> float:
    """CJK 统一汉字 + 平假 + 片假 占比，用于检测压缩模型是否擅自把语言切走。"""
    if not s:
        return 0.0
    total = len(s)
    cnt = 0
    for ch in s:
        cp = ord(ch)
        if 0x4E00 <= cp <= 0x9FFF:
            cnt += 1
        elif 0x3040 <= cp <= 0x309F:
            cnt += 1
        elif 0x30A0 <= cp <= 0x30FF:
            cnt += 1
    return cnt / max(1, total)


def _detect_repeated_lines(s: str, *, threshold: int = 3, min_line_len: int = 30) -> Optional[str]:
    """
    返回首条出现 ≥threshold 次的"非短"行（去除两端空白后），表征压缩模型生成时陷入了
    复读机（如 cs[1] 尾部 `…实验路径：` 连续重复）。无重复则返回 None。
    """
    if not s:
        return None
    counts: Dict[str, int] = {}
    for line in s.split("\n"):
        l = line.strip()
        if len(l) < min_line_len:
            continue
        counts[l] = counts.get(l, 0) + 1
        if counts[l] >= threshold:
            return l
    return None


def _quality_gate_check(
    summary_text: str,
    transcript: str,
    *,
    prev_text: str = "",
) -> Optional[str]:
    """
    返回 None 表示通过；否则返回失败原因字符串（写日志用）。检测：
    1) 长度地板：summary < max(800, 0.4 × prev_text 长度)
    2) 语言突变：transcript CJK 占比 > 30% 但 summary CJK 占比掉 25+ 点
    3) 复读机：≥3 次重复的长行
    """
    if not quality_gate_enabled():
        return None
    if not summary_text:
        return "empty_summary"

    floor = 800
    if prev_text:
        floor = max(floor, int(0.4 * len(prev_text)))
    if len(summary_text) < floor:
        return f"too_short(len={len(summary_text)}, floor={floor})"

    tr_cjk = _cjk_char_ratio(transcript)
    sm_cjk = _cjk_char_ratio(summary_text)
    if tr_cjk > 0.30 and sm_cjk + 0.25 < tr_cjk:
        return f"language_shift(transcript_cjk={tr_cjk:.2f}, summary_cjk={sm_cjk:.2f})"

    rep = _detect_repeated_lines(summary_text)
    if rep is not None:
        rep_preview = rep[:80] + ("..." if len(rep) > 80 else "")
        return f"repetition_detected: {rep_preview!r}"

    return None


def context_compress_verbatim_bounds() -> Dict[str, int]:
    """供管理接口等读取生效区间。"""
    mn, mx = verbatim_bounds()
    return {
        "verbatim_min_chars": mn,
        "verbatim_max_chars": mx,
        "verbatim_hard_max_chars": verbatim_hard_max_chars(),
        "verbatim_min_tail_chars": verbatim_min_tail_chars(),
        "verbatim_min_tail_messages": verbatim_min_tail_messages(),
    }


def combined_projection_l1_chars(
    conversation: dict,
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    *,
    format_metadata: Optional[Callable[[dict], str]] = None,
) -> int:
    """
    与 chat_stream 压缩判定同口径的 L1 合计：主 system + tools + 摘要注入 + verbatim 尾。
    （不含 inject_zwsp 等仅 LLM 侧的补丁。）
    """
    fmt = format_metadata or _default_format_metadata
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    msgs_raw = conversation.get("messages")
    msgs: List[dict] = msgs_raw if isinstance(msgs_raw, list) else []
    if not msgs:
        return prim + tools

    tail_start = 0
    inj = 0
    active = _get_active_summary(conversation)
    if active:
        e = active.get("covers_exclusive_end")
        summary_text = (active.get("summary_text") or "").strip()
        if isinstance(e, int) and e >= 0 and e <= len(msgs) and summary_text:
            tail_start = _adjust_tail_start_for_tool_protocol(msgs, e)
            inj = len(SUMMARY_SYSTEM_TAG) + len(summary_text)

    tail_c = _verbatim_slice_char_count(msgs, tail_start, len(msgs), fmt)
    return prim + tools + inj + tail_c


def refresh_compaction_state_from_redis(
    redis_client: Any,
    redis_key: str,
    conversation: dict,
) -> bool:
    """
    仅从 Redis 刷新 context_summaries / active_context_summary_id 到内存 conversation；
    **不**覆盖 messages（避免未落库的新消息丢失）。
    """
    fresh = load_merged_conversation(redis_client, redis_key)
    if not fresh:
        return False
    conversation["context_summaries"] = fresh.get("context_summaries") or []
    conversation["active_context_summary_id"] = fresh.get("active_context_summary_id")
    return True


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
        "verbatim_hard_max_chars": bounds["verbatim_hard_max_chars"],
        "verbatim_min_tail_chars": bounds["verbatim_min_tail_chars"],
        "verbatim_min_tail_messages": bounds["verbatim_min_tail_messages"],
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


def tool_soft_trim_exempt_names() -> set:
    """豁免集合里的 tool 结果**不做**软裁剪——典型 doc_read：其全文是 agent 后续 doc_edit_as_md
    拼 old_string / prefix / suffix 的唯一可信源；中间被省略后 agent 只能凭头尾「脑补」中段，
    给出的 old_string 跟实际文档对不上，整条编辑链路断在 server 端 not-found。
    覆盖：`FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS=doc_read,doc_paper_read,...`（逗号分隔）。"""
    raw = os.environ.get(
        "FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS",
        "doc_read,doc_paper_read",
    )
    return {n.strip() for n in raw.split(",") if n.strip()}


def soft_trim_tool_text(s: str, *, tool_name: Optional[str] = None) -> str:
    """
    超过 max 字符时保留头、尾各一段，中间用省略标记（与 OpenClaw context-pruning 软裁剪同思路）。
    未超长则原样返回。tool_name 在豁免集合里时直接原样返回（如 doc_read）。
    """
    if tool_name and tool_name in tool_soft_trim_exempt_names():
        return s or ""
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


def tool_content_to_trimmed_str(content: Any, *, tool_name: Optional[str] = None) -> str:
    """将 tool 消息的 content 规范为字符串再软裁剪。tool_name 用于豁免判定（见 soft_trim_tool_text）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        raw = content
    else:
        try:
            raw = json.dumps(content, ensure_ascii=False)
        except (TypeError, ValueError):
            raw = str(content)
    return soft_trim_tool_text(raw, tool_name=tool_name)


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


def _suffix_l1_totals(
    messages: List[dict],
    format_metadata: Callable[[dict], str],
) -> List[int]:
    """suffix[i] = messages[i:] 的 L1 累计字符；suffix[len]=0。"""
    L = len(messages)
    suffix = [0] * (L + 1)
    for i in range(L - 1, -1, -1):
        m = messages[i]
        w = _projection_char_weight(m, format_metadata) if isinstance(m, dict) else 0
        suffix[i] = suffix[i + 1] + w
    return suffix


def _tail_verbatim_constraints_met(
    messages: List[dict],
    tail_start: int,
    format_metadata: Callable[[dict], str],
    *,
    suffix: Optional[List[int]] = None,
) -> bool:
    """
    tool 对齐后的尾起点 tail_start：检查是否满足 MIN_TAIL_CHARS / MIN_TAIL_MESSAGES。
    会话不足时按「能保留的全文」放宽（条数取 min(配置, L)；字数取 min(配置, 全文尾 L1)）。
    """
    L = len(messages)
    if tail_start < 0 or tail_start > L:
        return False
    cfg_c = verbatim_min_tail_chars()
    cfg_m = verbatim_min_tail_messages()
    if cfg_c <= 0 and cfg_m <= 0:
        return True
    suf = suffix if suffix is not None else _suffix_l1_totals(messages, format_metadata)
    tail_msgs = L - tail_start
    if cfg_m > 0:
        need_m = min(cfg_m, L)
        if tail_msgs < need_m:
            return False
    if cfg_c > 0:
        whole = suf[0]
        need_c = min(cfg_c, whole)
        if suf[tail_start] < need_c:
            return False
    return True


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


def _build_from_scratch_transcript(messages: List[dict], new_until: int) -> str:
    """
    构造从 messages[0:new_until) 的完整 transcript，作为 _FROM_SCRATCH_PROMPT 的输入。
    若超过 max_transcript_chars_for_summary()，从最早一端做硬截断（保留最近端 + 前置截断
    标记），换取 cs[N] 不再依赖 cs[N-1]（断代际衰减）。
    """
    cap = max_transcript_chars_for_summary()
    end = max(0, min(int(new_until), len(messages)))
    if end <= 0:
        return ""

    # 反向累加字符直到接近 cap，记 start_index
    suffix = _suffix_l1_totals(messages, _default_format_metadata)
    full_size = suffix[0] - suffix[end] if end <= len(suffix) - 1 else suffix[0]
    if full_size <= cap:
        return serialize_messages_for_summary(messages, 0, end)

    # 二分 / 线性扫描找最大 start 使得 messages[start:end) 字符 <= cap
    start = 0
    for i in range(0, end):
        size_from_i = suffix[i] - suffix[end] if end <= len(suffix) - 1 else (suffix[i] - 0)
        if size_from_i <= cap:
            start = i
            break

    # 截断标记 + serialize
    body = serialize_messages_for_summary(messages, start, end)
    if start > 0:
        prelude = (
            f"[Earlier {start} message(s) truncated due to transcript cap "
            f"({full_size} chars > {cap}); their content is NOT included in this compaction "
            f"run. The downstream agent only sees the summary derived from messages[{start}:{end}). "
            f"Use the existing 'Critical references' / 'Recent context' sections to mention "
            f"anything in those earlier messages you still know about from prior context.]\n\n"
        )
        return prelude + body
    return body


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
    suffix = _suffix_l1_totals(msgs, fmt)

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
        ts = _adjust_tail_start_for_tool_protocol(msgs, e)
        if not _tail_verbatim_constraints_met(msgs, ts, fmt, suffix=suffix):
            continue
        tail_chars = _verbatim_slice_char_count(msgs, ts, msg_len, fmt)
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
        tail_start = _adjust_tail_start_for_tool_protocol(msgs, end_exc)
        tail_c = _verbatim_slice_char_count(msgs, tail_start, L, fmt)
        combined = prim + tools + inj + tail_c
        tail_ok = _tail_verbatim_constraints_met(msgs, tail_start, fmt)
        if lo_c <= combined <= hi_c and tail_ok:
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
    """
    压缩调用走 **主模型**（与用户日常对话同模型），不再用 auxiliary "title" 小快模型。
    小模型在长中文 transcript → 摘要这一对里历史上会犯三件事：（1）整段切到英文 bullet；
    （2）尾部跳针重复；（3）4096 max_tokens 强行截断把信息抹光。主模型 + 16384 max_tokens
    一次性挡住前两件，第三件配合更大输出窗口。
    """
    mid = (main_model_id or "").strip()
    if not mid:
        # 极少数路径上层没传 main_model_id 时回退到 title 辅助；同时记 warning。
        bundle = auxiliary_task_litellm_bundle("", "title")
        logger.warning(
            "context_compress: no main_model_id supplied; falling back to auxiliary 'title' model "
            "(quality will degrade — caller should pass conversation's main_model_id)"
        )
        litellm_model = bundle.litellm_model
        kwargs: Dict[str, Any] = dict(api_key=bundle.api_key)
        if bundle.api_base:
            kwargs["api_base"] = bundle.api_base
        if not bundle.api_key:
            raise RuntimeError("No API key for context compress fallback model")
    else:
        litellm_model, kw = get_litellm_model_and_kwargs(mid)
        kwargs = {}
        api_key = (kw.get("api_key") or "").strip()
        if not api_key:
            raise RuntimeError(f"No API key for compress main model {mid!r}")
        kwargs["api_key"] = api_key
        if kw.get("api_base"):
            kwargs["api_base"] = kw["api_base"]

    # 压缩在主对话 proxy context 之前跑：按模型 scoped 设/还原 proxy env
    with llm_proxy_env_for_model(mid):
        resp = litellm.completion(
            model=litellm_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You compress conversation transcripts into faithful, language-preserving "
                        "structured notes. Output only the requested sections. NEVER switch the output "
                        "language away from the transcript's primary language (in particular, do not "
                        "translate Chinese conversations into English summaries)."
                    ),
                },
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=max_output_tokens(),
            **kwargs,
        )
    choice = resp.choices[0].message
    text = getattr(choice, "content", None) or ""
    if isinstance(text, list):
        text = "".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in text
        )
    return (text or "").strip()


def _plan_new_compaction(
    conversation: dict,
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
) -> Optional[Dict[str, Any]]:
    """
    只读：判断是否需要触发新的压缩 + 计算切分点。返回 None 表示不需要；否则返回:
        {"prev_end": int, "prev_text": str, "new_until": int}

    `prev_text` 仅用于质量门做长度地板比较；新策略不再喂上一代摘要做 merge，而是每次都从
    messages[0..new_until) 的完整 transcript 重头生成摘要（详见 _run_compaction_worker_sync），
    从而避免代际衰减（cs[N-1] 的跳针/退化被原样污染进 cs[N]）。

    `prev_end` 仍然导出，供同步入口校验"新 new_until 必须严格大于上一代覆盖范围"。
    """
    if not context_compress_enabled():
        return None
    msgs = conversation.get("messages")
    if not isinstance(msgs, list) or len(msgs) < 2:
        return None

    fmt = _default_format_metadata
    lo_c, hi_c = verbatim_bounds()
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))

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
        return None

    new_until = _compute_ideal_covers_exclusive_end(
        msgs, lo_c, hi_c, fmt, overhead=overhead
    )
    if new_until <= 0 or new_until >= len(msgs):
        return None
    if new_until <= prev_end:
        return None
    return {"prev_end": prev_end, "prev_text": prev_text, "new_until": new_until}


# ---------------------------------------------------------------------------
# 异步压缩调度（fire-and-forget）：
# - 同一会话同时只允许一个压缩任务进行中；新调度发现仍在跑则直接跳过。
# - 后台任务：重新 load Redis 拿最新 conversation -> repair -> plan -> 调辅助 LLM ->
#   通过 append_compaction_record_and_set_active 增量写回，**不**写 message:* 子键，
#   避免与并发主请求互相覆盖造成消息丢失。
# - 当前实现仅做进程内去重；多 worker 部署需在 _try_acquire_inflight 前再加 Redis 锁。
# ---------------------------------------------------------------------------

_inflight_lock = threading.Lock()
_inflight_tasks: Dict[str, "asyncio.Task[Any]"] = {}


def _inflight_key(user_id: str, conversation_id: str) -> str:
    return f"{user_id}:{conversation_id}"


def is_compaction_running(user_id: str, conversation_id: str) -> bool:
    """供观测/测试使用：当前会话是否有进行中的压缩任务。"""
    with _inflight_lock:
        t = _inflight_tasks.get(_inflight_key(user_id, conversation_id))
        return bool(t and not t.done())


def borrow_inflight_compaction_task(
    user_id: str, conversation_id: str
) -> Optional["asyncio.Task[Any]"]:
    """取出当前会话进行中的压缩 Task（可能已完成）；用于硬上限处 await。须在锁外 await。"""
    with _inflight_lock:
        return _inflight_tasks.get(_inflight_key(user_id, conversation_id))


async def await_context_compaction_if_past_hard_limit(
    *,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    redis_key: str,
    conversation: dict,
    main_model_id: str,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    request_id: str = "",
    max_drain_rounds: int = 12,
) -> None:
    """
    L1 合计 > 硬上限时：先 await 已在跑的压缩任务；若无则同步跑一轮 worker；
    再从 Redis 刷新摘要字段到内存（不覆盖 messages），必要时 repair。
    循环直到合计 ≤ 硬上限或无法继续规划压缩。
    """
    if not context_compress_enabled():
        return
    hard = verbatim_hard_max_chars()
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    fmt = _default_format_metadata

    def _combined() -> int:
        return combined_projection_l1_chars(
            conversation, prim, tools, format_metadata=fmt
        )

    if _combined() <= hard:
        return

    logger.info(
        "[%s] context_compress: L1 combined=%s > hard_max=%s, draining before LLM",
        request_id,
        _combined(),
        hard,
    )

    rounds = max(1, int(max_drain_rounds))
    for i in range(rounds):
        if _combined() <= hard:
            return

        t = borrow_inflight_compaction_task(user_id, conversation_id)
        if t is not None and not t.done():
            try:
                await t
            except asyncio.CancelledError:
                logger.info(
                    "[%s] context_compress: inflight compaction cancelled", request_id
                )
        else:
            result = await asyncio.to_thread(
                _run_compaction_worker_sync,
                redis_client=redis_client,
                redis_key=redis_key,
                main_model_id=main_model_id,
                primary_system_l1_chars=prim,
                tools_schema_l1_chars=tools,
                request_id=f"{request_id}:hard-drain-{i}",
            )
            logger.info(
                "[%s] context_compress hard-drain sync worker: %s", request_id, result
            )

        refresh_compaction_state_from_redis(redis_client, redis_key, conversation)
        dirty = repair_stale_context_summary(
            conversation, primary_system_l1_chars=prim, tools_schema_l1_chars=tools
        )
        if dirty:
            try:
                update_root_meta_active_summary_id(
                    redis_client, redis_key, conversation.get("active_context_summary_id")
                )
            except Exception as e:
                logger.warning(
                    "[%s] context_compress hard-drain repair save failed: %s",
                    request_id,
                    e,
                )

        if _combined() <= hard:
            return

        if _plan_new_compaction(conversation, prim, tools) is None:
            logger.warning(
                "[%s] context_compress: combined=%s still > hard=%s; no further compaction plan",
                request_id,
                _combined(),
                hard,
            )
            return

    logger.warning(
        "[%s] context_compress: combined=%s still > hard=%s after %s drain rounds",
        request_id,
        _combined(),
        hard,
        rounds,
    )


def schedule_async_compaction_if_idle(
    *,
    user_id: str,
    conversation_id: str,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    request_id: str = "",
    conversation_hint: Optional[dict] = None,
) -> str:
    """
    若未启用、当前不需要压缩或已有进行中的任务，则不派发；否则在 event loop 中起后台 task。

    返回字符串状态：
        "disabled" / "no_event_loop" / "not_needed" / "running" / "scheduled"

    `conversation_hint`：调用方手中的内存版 conversation 仅用于「初步」判定是否需要压缩，
    避免不必要的 task 派发；后台任务内部仍会 **重新 load Redis** 重新计算切分点，所以
    与该 hint 不一致也安全（hint 偏旧不会导致漏压，最多多调度一次但被 plan==None 跳过）。
    """
    if not context_compress_enabled():
        return "disabled"
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return "no_event_loop"

    if isinstance(conversation_hint, dict):
        plan_hint = _plan_new_compaction(
            conversation_hint, primary_system_l1_chars, tools_schema_l1_chars
        )
        if plan_hint is None:
            return "not_needed"

    inflight_key = _inflight_key(user_id, conversation_id)
    with _inflight_lock:
        existing = _inflight_tasks.get(inflight_key)
        if existing is not None and not existing.done():
            return "running"
        task = loop.create_task(
            _async_compaction_runner(
                inflight_key=inflight_key,
                redis_client=redis_client,
                redis_key=redis_key,
                main_model_id=main_model_id,
                primary_system_l1_chars=primary_system_l1_chars,
                tools_schema_l1_chars=tools_schema_l1_chars,
                request_id=request_id,
            )
        )
        _inflight_tasks[inflight_key] = task

    def _done(t: "asyncio.Task[Any]") -> None:
        with _inflight_lock:
            cur = _inflight_tasks.get(inflight_key)
            if cur is t:
                _inflight_tasks.pop(inflight_key, None)
        if t.cancelled():
            logger.info(
                "[%s] async context_compress task cancelled (key=%s)",
                request_id,
                inflight_key,
            )
            return
        exc = t.exception()
        if exc is not None:
            logger.warning(
                "[%s] async context_compress task raised: %s",
                request_id,
                exc,
                exc_info=False,
            )

    task.add_done_callback(_done)
    return "scheduled"


async def _async_compaction_runner(
    *,
    inflight_key: str,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    request_id: str,
) -> None:
    started = datetime.now(timezone.utc)
    try:
        result = await asyncio.to_thread(
            _run_compaction_worker_sync,
            redis_client=redis_client,
            redis_key=redis_key,
            main_model_id=main_model_id,
            primary_system_l1_chars=primary_system_l1_chars,
            tools_schema_l1_chars=tools_schema_l1_chars,
            request_id=request_id,
        )
    except Exception as e:
        logger.warning(
            "[%s] async context_compress worker raised: %s (key=%s)",
            request_id,
            e,
            inflight_key,
            exc_info=False,
        )
        return
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    logger.info(
        "[%s] async context_compress finished: %s (key=%s elapsed=%.2fs)",
        request_id,
        result,
        inflight_key,
        elapsed,
    )


def _run_compaction_worker_sync(
    *,
    redis_client: Any,
    redis_key: str,
    main_model_id: str,
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    request_id: str,
) -> str:
    """
    工作线程：
      1. 从 Redis 重新 load 最新合并态（含主请求并发追加的消息）
      2. repair（仅可能改 active_context_summary_id；用单字段写）
      3. plan + LLM 出摘要 + 增量写新归档（不动 messages）
    """
    if not context_compress_enabled():
        return "disabled"
    conv = load_merged_conversation(redis_client, redis_key)
    if not conv:
        return "skip:no_conversation"

    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))

    repair_dirty = repair_stale_context_summary(
        conv, primary_system_l1_chars=prim, tools_schema_l1_chars=tools
    )
    if repair_dirty:
        try:
            update_root_meta_active_summary_id(
                redis_client, redis_key, conv.get("active_context_summary_id")
            )
        except Exception as e:
            logger.warning(
                "[%s] async context_compress repair save failed: %s",
                request_id,
                e,
                exc_info=False,
            )

    plan = _plan_new_compaction(conv, prim, tools)
    if plan is None:
        return "skip:not_needed"

    msgs = conv.get("messages") or []
    transcript = _build_from_scratch_transcript(msgs, plan["new_until"])
    if len(transcript.strip()) < 200:
        return "skip:short_transcript"

    try:
        user_prompt = _FROM_SCRATCH_PROMPT.format(transcript=transcript)
        summary_text = _call_summary_llm(user_prompt, main_model_id)
    except Exception as e:
        logger.warning(
            "[%s] async context_compress LLM failed: %s",
            request_id,
            e,
            exc_info=False,
        )
        return "skip:llm_error"

    if not summary_text or len(summary_text) < 80:
        return "skip:empty_summary"

    gate_fail = _quality_gate_check(
        summary_text, transcript, prev_text=plan["prev_text"]
    )
    if gate_fail:
        logger.warning(
            "[%s] context_compress quality gate REJECTED new summary: %s "
            "(transcript_len=%s summary_len=%s prev_len=%s) — keeping current active",
            request_id,
            gate_fail,
            len(transcript),
            len(summary_text),
            len(plan["prev_text"]),
        )
        return f"skip:quality_gate:{gate_fail}"

    new_id = f"cs-{uuid.uuid4().hex[:12]}"
    old_active_id = conv.get("active_context_summary_id")
    record = {
        "id": new_id,
        "created_at": _utc_iso(),
        "summary_text": summary_text,
        "covers_exclusive_end": plan["new_until"],
        "supersedes": old_active_id if isinstance(old_active_id, str) else None,
    }

    try:
        ok = append_compaction_record_and_set_active(
            redis_client,
            redis_key,
            record=record,
            prune_above_exclusive_end=plan["new_until"],
            new_active_id=new_id,
        )
    except Exception as e:
        logger.warning(
            "[%s] async context_compress save failed: %s",
            request_id,
            e,
            exc_info=False,
        )
        return "skip:save_error"

    if not ok:
        return "skip:save_skipped"

    return f"ok:new_id={new_id} covers_exclusive_end={plan['new_until']}"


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
    [DEPRECATED-同步入口，保留供旧调用方使用]
    新代码请用 schedule_async_compaction_if_idle，避免在请求路径上阻塞 agent 循环。

    本函数保持原有契约：满足阈值时同步生成新摘要、增量写归档（不再覆盖 messages 子键），
    并把改动同步到内存 conversation。canonical messages 永不删除。
    """
    if not context_compress_enabled():
        return conversation, False

    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    repair_stale_context_summary(
        conversation, primary_system_l1_chars=prim, tools_schema_l1_chars=tools
    )

    plan = _plan_new_compaction(conversation, prim, tools)
    if plan is None:
        return conversation, False
    msgs = conversation.get("messages") or []

    transcript = _build_from_scratch_transcript(msgs, plan["new_until"])
    if len(transcript.strip()) < 200:
        return conversation, False

    try:
        user_prompt = _FROM_SCRATCH_PROMPT.format(transcript=transcript)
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

    gate_fail = _quality_gate_check(
        summary_text, transcript, prev_text=plan["prev_text"]
    )
    if gate_fail:
        logger.warning(
            "[%s] context_compress quality gate REJECTED new summary: %s "
            "(transcript_len=%s summary_len=%s prev_len=%s)",
            request_id,
            gate_fail,
            len(transcript),
            len(summary_text),
            len(plan["prev_text"]),
        )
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
        "covers_exclusive_end": plan["new_until"],
        "supersedes": old_active_id if isinstance(old_active_id, str) else None,
    }
    summaries.append(record)
    conversation["active_context_summary_id"] = new_id
    _prune_context_summaries_above_exclusive_end(conversation, plan["new_until"])

    try:
        ok = append_compaction_record_and_set_active(
            redis_client,
            redis_key,
            record=record,
            prune_above_exclusive_end=plan["new_until"],
            new_active_id=new_id,
        )
        if not ok:
            logger.warning(
                "[%s] context_compress: append_compaction_record skipped (no conv key?)",
                request_id,
            )
            return conversation, False
        logger.info(
            "[%s] context_compress: new summary id=%s covers_exclusive_end=%s archived=%s",
            request_id,
            new_id,
            plan["new_until"],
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
    选切分点下标 n（摘要覆盖 messages[0:n)，经 tool 对齐后尾部逐字进模型），使合计 ≈ overhead + suffix[tail_start]。

    在存在 n 满足 min_c <= 合计 <= max_c 且满足 MIN_TAIL_* 时：取 **最大的** 这样的 n（尽量多并进摘要）。
    合计用对齐后的尾起点 tail_start = adjust(n) 对应的 suffix[tail_start] 估算。

    overhead：主 system + tools + 当前摘要注入（压缩过程中对 n 不变的部分）。
    若无 [min_c,max_c] 内切分：先尽量压到 <= max_c，再退化为 >= min_c 的最大 n（均须满足尾部下限）。
    返回值经 tool 协议对齐（与历史行为一致）。

    **Reserved tail floor**（防失忆地板）：候选 n 不允许超过 `L - reserved_tail_messages()`，
    保证最近 N 条 raw 消息永远不会被压缩进摘要。Claude Code 的 partial compaction 同思路。
    """
    L = len(messages)
    if L <= 0:
        return 0
    oh = max(0, int(overhead))
    mc = max(0, min_c)
    xc = max(mc + 1, max_c)

    reserved_n = reserved_tail_messages()
    # 候选上界：既要 < L，又要为最近 reserved_n 条留位；会话整体很短时退化到 L-1 即可
    upper_n_inclusive = max(0, L - 1 - reserved_n) if L > reserved_n else max(0, L - 1)

    suffix = _suffix_l1_totals(messages, format_metadata)

    def _tot_and_tail(n: int) -> Tuple[int, int]:
        ts = _adjust_tail_start_for_tool_protocol(messages, n)
        return oh + suffix[ts], ts

    raw = -1
    for n in range(upper_n_inclusive, -1, -1):
        tot, ts = _tot_and_tail(n)
        if not _tail_verbatim_constraints_met(messages, ts, format_metadata, suffix=suffix):
            continue
        if mc <= tot <= xc:
            raw = n
            break

    if raw < 0:
        for n in range(upper_n_inclusive, -1, -1):
            tot, ts = _tot_and_tail(n)
            if not _tail_verbatim_constraints_met(messages, ts, format_metadata, suffix=suffix):
                continue
            if tot <= xc:
                raw = n
                break
    if raw < 0:
        for n in range(upper_n_inclusive, -1, -1):
            tot, ts = _tot_and_tail(n)
            if not _tail_verbatim_constraints_met(messages, ts, format_metadata, suffix=suffix):
                continue
            if tot >= mc:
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
    # tool_call_id → tool name 索引：soft-trim 时按 tool 名走豁免（如 doc_read 不裁）。
    # 必须扫全 messages，不能只扫窗口——本轮的 tool 结果可能引用更早的 assistant tool_call。
    tc_id_to_name: Dict[str, str] = {}
    for _m in messages:
        if not isinstance(_m, dict) or _m.get("role") != "assistant":
            continue
        _tcs = _m.get("tool_calls")
        if not isinstance(_tcs, list):
            continue
        for _tc in _tcs:
            if not isinstance(_tc, dict):
                continue
            _tcid = _tc.get("id")
            _fn = _tc.get("function") if isinstance(_tc.get("function"), dict) else {}
            _name = _fn.get("name") if isinstance(_fn, dict) else None
            if isinstance(_tcid, str) and isinstance(_name, str):
                tc_id_to_name[_tcid] = _name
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
                _tcid = msg.get("tool_call_id")
                _tname = tc_id_to_name.get(_tcid) if isinstance(_tcid, str) else None
                content = tool_content_to_trimmed_str(content, tool_name=_tname)
            out.append({"role": role, "content": content})
            llm_msg = out[-1]
            if "tool_calls" in msg:
                llm_msg["tool_calls"] = msg["tool_calls"]
            if "tool_call_id" in msg:
                llm_msg["tool_call_id"] = msg["tool_call_id"]
    return out


def _gather_recent_tool_results_for_reinject(
    messages: List[dict],
    covers_exclusive_end: int,
    *,
    k: int,
    budget_chars: int,
) -> List[Tuple[int, str, str]]:
    """
    从 messages[0:covers_exclusive_end) 的"已压缩区"反向扫，挑最近 k 条 role=tool 的
    工具结果，配以其 parent assistant 的 tool_call 名称/参数作 label。预算总 char 数。
    返回按原会话时序升序的 [(msg_idx, label, trimmed_text), ...]。
    """
    if k <= 0 or budget_chars <= 0 or covers_exclusive_end <= 0:
        return []
    upper = min(int(covers_exclusive_end), len(messages))
    # 建一次 tool_call_id -> (assistant_idx, tc dict) 索引
    tc_lookup: Dict[str, Tuple[int, dict]] = {}
    for i in range(upper):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tcid = tc.get("id")
            if isinstance(tcid, str) and tcid:
                tc_lookup[tcid] = (i, tc)

    picked: List[Tuple[int, str, str]] = []
    used = 0
    for i in range(upper - 1, -1, -1):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        text = tool_content_to_trimmed_str(m.get("content"))
        if len(text.strip()) < 200:
            continue
        tcid = m.get("tool_call_id")
        tc_info = tc_lookup.get(tcid) if isinstance(tcid, str) else None
        if tc_info is not None:
            _, tc = tc_info
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = (fn.get("name") or "?") if isinstance(fn, dict) else "?"
            args_raw = (fn.get("arguments") or "") if isinstance(fn, dict) else ""
            if not isinstance(args_raw, str):
                try:
                    args_raw = json.dumps(args_raw, ensure_ascii=False)
                except (TypeError, ValueError):
                    args_raw = str(args_raw)
            if len(args_raw) > 240:
                args_raw = args_raw[:240] + "..."
            label = f"{name}({args_raw})"
        else:
            label = f"tool_call_id={tcid or '?'}"

        item_size = len(label) + len(text) + 64
        if used + item_size > budget_chars:
            break
        picked.append((i, label, text))
        used += item_size
        if len(picked) >= k:
            break

    picked.sort(key=lambda t: t[0])
    return picked


def _format_reinject_system_content(items: List[Tuple[int, str, str]]) -> Optional[str]:
    if not items:
        return None
    parts: List[str] = [REINJECT_SYSTEM_TAG]
    for idx, label, text in items:
        parts.append(f"## [msg #{idx}] {label}")
        parts.append(text)
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def build_llm_messages_with_context_projection(
    messages: List[dict],
    conversation: dict,
    *,
    format_metadata: Optional[Callable[[dict], str]] = None,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> List[dict]:
    """
    根据 active 摘要构造发给 LLM 的 messages：1 条 system（摘要）+ 可选 1 条 system
    （重新注入最近 K 条已压缩区的 tool 结果）+ 尾部逐条展开。无 active 或无效时与全量展开等价。

    Tool 结果重注入：摘要会把工具调用的产物压成抽象 bullet（"Done: read avengers log"），
    而对话延续往往需要那些产物的实际内容。这里把已压缩区里最近 K 条 role=tool 结果以系统消息
    形式补回——不破坏 tool-call 协议（不伪造 tool_calls 配对），明示是"restored context"。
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
    prefix_msgs: List[dict] = [
        {"role": "system", "content": SUMMARY_SYSTEM_TAG + summary_text},
    ]

    k = reinject_tool_results_count()
    budget = reinject_budget_chars()
    if k > 0 and budget > 0:
        picks = _gather_recent_tool_results_for_reinject(
            messages, end_exc, k=k, budget_chars=budget
        )
        content = _format_reinject_system_content(picks)
        if content:
            prefix_msgs.append({"role": "system", "content": content})

    return prefix_msgs + tail
