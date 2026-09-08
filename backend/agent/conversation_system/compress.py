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
import math
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple, cast

import litellm

if TYPE_CHECKING:
    from litellm import Choices, ModelResponse

from agent.llm_system.auxiliary_model import (
    temperature_kwargs,
    auxiliary_task_litellm_bundle,
    get_litellm_model_and_kwargs,
)
from agent.llm_system.proxy_config import llm_proxy_env_for_model
from agent.llm_system.model_identity import market_id_of as _market_id_of
from agent.llm_system.visual_widget_wire import (
    strip_show_visual_widget_code,
    strip_show_visual_widget_code_in_text,
)
from agent.conversation_system.store import (
    append_compaction_record_and_set_active,
    load_merged_conversation,
    update_root_meta_active_summary_id,
)

logger = logging.getLogger(__name__)

try:
    import config as _flops_config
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


def _cfg_num(name: str, default: float) -> float:
    if _flops_config is None:
        return default
    v = getattr(_flops_config, name, default)
    try:
        return float(v)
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


def context_compress_ignore_system_overhead() -> bool:
    """压缩策略判定是否忽略每请求固定系统开销（主 system + tools schema）。

    默认 True：band 选档 / 切分点 / 排空触发都只对『摘要注入 + verbatim 尾』这个
    会话内在量衡量，不把随『打开的工具包』动态变化的固定开销算进去——否则边界随工具包
    抖动，且固定开销 + min-tail 地板一旦逼近 soft 上限会让 repair 永远选不出 active 摘要
    （= 永久全量 verbatim → 同步摘要打满 → 卡死）。阈值因此应理解为『会话历史投影预算』。
    仅影响**判定**；真实发给 LLM 的 messages 内容不受影响。

    百分比方案下默认 False：阈值是『整 prompt vs 模型窗口上限』占比，system 本就占着窗口
    不应被排除；且百分比触发线（窗口×0.66）远高于 固定开销+min-tail，旧『逼近 soft 卡死』
    问题在大窗口下不复存在。
    """
    return _cfg_bool("FLOPS_CONTEXT_COMPRESS_IGNORE_SYSTEM_OVERHEAD", False)


def _approx_tokens_from_chars(chars: int) -> int:
    """**回退**口径：只拿得到字符数（无原文）时，把固定开销粗折成 token。

    纯 latin 折算（chars/4.0）对 CJK-heavy 的主 system（中文 memory / 工具中文描述）
    严重低估（实测 ~0.54）。所以**优先**路径是在拿得到原文处直接跑 estimate_tokens
    （CJK-aware，中英文分别 1.7 / 4.0 字符/tok），由 server 估算后经
    build_context_projection_l1_for_api(primary_system_l1_tokens=, tools_schema_l1_tokens=)
    传入；本函数仅在未传 token 估值时兜底。"""
    c = max(0, int(chars))
    if c == 0:
        return 0
    return int(math.ceil(c / _tok_latin_chars_per_token() * _tok_safety_margin() * _tok_global_calibration()))


_MODEL_MAX_INPUT_CACHE: Dict[str, int] = {}


def ring_model_max_input_tokens_default() -> int:
    """环分母兜底：litellm 查不到模型窗口时用。多数现代模型 ≥200K。"""
    return max(1, _cfg_int("FLOPS_RING_MODEL_MAX_INPUT_TOKENS_DEFAULT", 200_000))


def _admin_num_ctx_for(model_id: str) -> Optional[int]:
    """Admin 运行时参数表里为该模型配的 num_ctx（token）；没配 / Redis 不可用则 None。
    惰性 import 避免启动期环依赖；与 vision_caps 同样每次实时读 Redis（改完立刻生效）。"""
    try:
        from agent.llm_system.model_runtime_params import get_model_num_ctx

        return get_model_num_ctx(model_id)
    except Exception:
        return None


def model_max_input_tokens_for(model_id: Optional[str]) -> int:
    """当前对话所用模型的输入窗口（token）。

    优先级：**Admin 参数表 num_ctx → 资源节点上报 → 人工权威表 MODEL_CONTEXT_WINDOW →
    litellm model_info → 默认 200K**（后三级见 helpers.model_config.manual_context_window）。
    Admin 最优先是因为它是运维当场为某个模型拍的板；节点上报次之，本地模型的真实窗口只有那台
    机器知道；人工表再次之，因为 litellm 的社区静态表对本站 market id 常缺失/错值（如
    minimax-m2.1 被错标 1M、真实仅 204,800 → 直连超限）。
    环形进度的分母也用它：环语义是『离 LLM 承载力还有多远』，对齐模型上下文窗口而非压缩硬上限。
    market id 先按原样查 litellm，再用 get_litellm_model_and_kwargs 解析出真实 id 兜一次。"""
    default = ring_model_max_input_tokens_default()
    mid = (model_id or "").strip()
    if not mid:
        return default
    # Admin 参数表**每次实时读、不进缓存**：运维改完要立刻反映到压缩阈值，缓存住等于要重启进程。
    # 也因此它必须在缓存查询之前——否则先前缓存的静态值会盖掉后来配的 Admin 值。
    admin = _admin_num_ctx_for(mid)
    if admin:
        return admin
    # 资源节点上报同样是动态的（节点换了 OLLAMA_CONTEXT_LENGTH 重连即变），flops/ 一律不缓存。
    # 注意剥 owner：运行时传进来的多是 flops_official:flops/<tag> 这种 owner 限定全 id。
    cacheable = not _market_id_of(mid).startswith("flops/")
    if cacheable:
        cached = _MODEL_MAX_INPUT_CACHE.get(mid)
        if cached is not None:
            return cached
    # 2) 节点上报 → 人工权威表——覆盖 litellm 的缺失/错值。惰性 import 避免潜在环。
    try:
        from agent.llm_system.model_config import manual_context_window
        manual = manual_context_window(mid)
    except Exception:
        manual = None
    if isinstance(manual, int) and manual > 0:
        if cacheable:
            _MODEL_MAX_INPUT_CACHE[mid] = manual
        return manual
    # 3) litellm model_info（原样 id + 解析出的 litellm 真实 id 各兜一次）→ 4) 默认
    candidates = [mid]
    try:
        lm, _kw = get_litellm_model_and_kwargs(mid)
        if lm and lm not in candidates:
            candidates.append(lm)
    except Exception:
        pass
    resolved = default
    for cand in candidates:
        try:
            info = litellm.get_model_info(cand)
        except Exception:
            continue
        if not isinstance(info, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— litellm 外部库返回值，静态 ModelInfo 类型非运行时保证
            continue
        v = info.get("max_input_tokens") or info.get("max_tokens")
        if isinstance(v, (int, float)) and v > 0:
            resolved = int(v)
            break
    if cacheable:
        _MODEL_MAX_INPUT_CACHE[mid] = resolved
    return resolved


def _decision_overhead_tokens(primary_system_l1_chars: int, tools_schema_l1_chars: int) -> int:
    """压缩判定用的固定开销（token 口径）：忽略开关打开时为 0（见 context_compress_ignore_system_overhead）。"""
    if context_compress_ignore_system_overhead():
        return 0
    return _approx_tokens_from_chars(int(primary_system_l1_chars) + int(tools_schema_l1_chars))


def _summary_injection_tokens(summary_text: str) -> int:
    return estimate_tokens(SUMMARY_SYSTEM_TAG + (summary_text or ""))


def _latest_user_regime_b_override(
    messages: List[Dict[str, Any]],
    tail_start: int,
    end: int,
    format_metadata: Callable[[Dict[str, Any]], str],
    *,
    tool_tiers: Optional[Dict[int, str]] = None,
    inj_chars: int = 0,
    overhead_chars: int = 0,
) -> Optional[Tuple[int, int]]:
    """regime B：最新一条 user 消息默认保全，仅当它把尾部顶过 hard 才按剩余字符预算削中段。
    返回 (latest_user_idx, max_chars)——全文已 ≤ 预算时 max_chars 给得高于全文（=不裁）；
    无 user / 未启用 → None。统一走 **char 域**计算，保证 decision(token 计重) 与
    builder(char 软裁) 取到同一裁剪点。tail 其余消息一律按 regime A 计。"""
    if not user_msg_soft_trim_enabled():
        return None
    n = len(messages)
    lo = max(0, tail_start)
    hi = min(end, n)
    latest: Optional[int] = None
    for i in range(hi - 1, lo - 1, -1):
        m = messages[i]
        if isinstance(m, dict) and m.get("role") == "user":  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            latest = i
            break
    if latest is None:
        return None
    others_c = 0
    for i in range(lo, hi):
        if i == latest:
            continue
        m = messages[i]
        if isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            tier = tool_tiers.get(i) if tool_tiers else None
            others_c += _projection_char_weight(m, format_metadata, tier=tier, unit="char")
    budget = (
        verbatim_hard_max_chars()
        - max(0, int(inj_chars))
        - max(0, int(overhead_chars))
        - others_c
        - _USER_REGIME_B_SAFETY_CHARS
    )
    return (latest, max(user_latest_msg_min_chars(), budget))


def combined_projection_decision_tokens(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    *,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
) -> int:
    """
    压缩判定口径的 token 合计：摘要注入 + verbatim 尾（默认不含固定系统开销，
    见 context_compress_ignore_system_overhead）。取代旧的字符合计。
    user 消息 regime A（历史）/ regime B（最新一条按剩余预算保全）、tool_call 参数软裁
    均在此体现，确保判定与 builder 同口径。
    """
    fmt = format_metadata or _default_format_metadata
    overhead = _decision_overhead_tokens(primary_system_l1_chars, tools_schema_l1_chars)
    msgs_raw = conversation.get("messages")
    msgs: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], msgs_raw) if isinstance(msgs_raw, list) else []
    )
    if not msgs:
        return overhead

    L = len(msgs)
    tail_start = 0
    inj = 0
    summary_text = ""
    active = _get_active_summary(conversation)
    if active:
        e = active.get("covers_exclusive_end")
        summary_text = (active.get("summary_text") or "").strip()
        if isinstance(e, int) and e >= 0 and e <= L and summary_text:
            tail_start = _adjust_tail_start_for_tool_protocol(msgs, e)
            inj = _summary_injection_tokens(summary_text)
        else:
            summary_text = ""

    tool_tiers = _compute_tool_tiers(msgs)
    inj_chars = len(SUMMARY_SYSTEM_TAG + summary_text) if (inj and summary_text) else 0
    overhead_chars = (
        0
        if context_compress_ignore_system_overhead()
        else max(0, int(primary_system_l1_chars)) + max(0, int(tools_schema_l1_chars))
    )
    ov = _latest_user_regime_b_override(
        msgs, tail_start, L, fmt,
        tool_tiers=tool_tiers, inj_chars=inj_chars, overhead_chars=overhead_chars,
    )
    latest_idx, latest_max = ov if ov is not None else (None, None)

    tail_c = 0
    for i in range(tail_start, L):
        m = msgs[i]
        if not isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            continue
        umc = latest_max if (latest_idx is not None and i == latest_idx) else None
        tail_c += _projection_char_weight(
            m, fmt, tier=tool_tiers.get(i), unit="token", user_max_chars=umc
        )
    return overhead + inj + tail_c


def refresh_compaction_state_from_redis(
    redis_client: Any,
    redis_key: str,
    conversation: Dict[str, Any],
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


def build_context_projection_l1_for_api(
    conversation: Dict[str, Any],
    *,
    primary_system_l1_chars: Optional[int] = None,
    tools_schema_l1_chars: Optional[int] = None,
    primary_system_l1_tokens: Optional[int] = None,
    tools_schema_l1_tokens: Optional[int] = None,
    model_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    只读：计算当前会话在「进主模型 L1 口径」下的投影规模，供 GET 会话等 JSON 附加字段。
    不参与 Redis 持久化；与 chat_stream 中 build_llm_messages_with_context_projection 的口径一致
    （不调用 repair，避免在只读 API 上改写会话）。

    chat_stream 首条主 system / tools JSON 的字符数由 server 估算（_estimate_chat_*），经
    primary_system_l1_chars / tools_schema_l1_chars 传入。两者 char 与 token 双口径**都**并入
    total（四项求和）—— 此前 token 口径只算 summary+tail，漏了 system+tools，是环显著偏低的回归。
    传 None 表示该项未能估算，按 0 计且不写对应 char 字段（token 字段恒写 0）。
    """
    msgs_raw = conversation.get("messages")
    msgs: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], msgs_raw) if isinstance(msgs_raw, list) else []
    )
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

    # 与 decision / builder 同口径：tail 计入 user regime A/B 软裁 + tool_call 软裁，
    # 否则圆环会把"被 regime B 保全的最新大粘贴"按 regime A 缩小，重蹈误导覆辙。
    _tool_tiers = _compute_tool_tiers(msgs)
    # 只读端点不含 system/tools 开销（与历史一致，由 server 在响应里另并入）→ overhead_chars=0
    _ov = _latest_user_regime_b_override(
        msgs, tail_start, len(msgs), fmt,
        tool_tiers=_tool_tiers, inj_chars=summary_injection, overhead_chars=0,
    )
    _lidx, _lmax = _ov if _ov is not None else (None, None)

    def _tail_weight(unit: str) -> int:
        tot = 0
        for i in range(tail_start, len(msgs)):
            m = msgs[i]
            if not isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
                continue
            umc = _lmax if (_lidx is not None and i == _lidx) else None
            tot += _projection_char_weight(
                m, fmt, tier=_tool_tiers.get(i), unit=unit, user_max_chars=umc
            )
        return tot

    tail_chars = _tail_weight("char")

    # token 口径（与现在的压缩判定同口径；char 字段保留供旧展示）
    tail_tokens = _tail_weight("token")
    summary_injection_tok = _summary_injection_tokens(
        (active.get("summary_text") or "").strip()
    ) if (active and summary_injection) else 0

    # server 侧固定开销（首条主 system + tools JSON）。char 与 token 两路口径都四项求和，
    # 对齐——否则 token 口径少算 system+tools（实测 ~4.5K~19K tok）使环显著偏低（回归根因）。
    prim_chars = int(primary_system_l1_chars or 0)
    tools_chars = int(tools_schema_l1_chars or 0)
    # 优先用 server 传入的 CJK-aware token 估值（estimate_tokens 跑真原文）；
    # 未传时回退到 latin 粗折（对中文 system 会低估，见 _approx_tokens_from_chars）。
    prim_tokens = (
        int(primary_system_l1_tokens)
        if primary_system_l1_tokens is not None
        else _approx_tokens_from_chars(prim_chars)
    )
    tools_tokens = (
        int(tools_schema_l1_tokens)
        if tools_schema_l1_tokens is not None
        else _approx_tokens_from_chars(tools_chars)
    )

    total_projection = summary_injection + tail_chars + prim_chars + tools_chars
    total_projection_tok = (
        summary_injection_tok + tail_tokens + prim_tokens + tools_tokens
    )

    out: Dict[str, Any] = {
        "compress_enabled": enabled,
        "verbatim_tail_l1_chars": tail_chars,
        "verbatim_min_chars": bounds["verbatim_min_chars"],
        "verbatim_max_chars": bounds["verbatim_max_chars"],
        "verbatim_hard_max_chars": bounds["verbatim_hard_max_chars"],
        "verbatim_min_tail_chars": bounds["verbatim_min_tail_chars"],
        "verbatim_min_tail_messages": bounds["verbatim_min_tail_messages"],
        "summary_injection_l1_chars": summary_injection,
        "tools_schema_l1_chars": tools_chars,
        "total_projection_l1_chars": total_projection,
        # —— token 口径（判定真正依据）——
        "decision_unit": "token",
        "verbatim_tail_tokens": tail_tokens,
        "verbatim_max_tokens": verbatim_max_tokens_limit(model_id),
        "verbatim_hard_max_tokens": verbatim_hard_max_tokens(model_id),
        "verbatim_min_tail_tokens": verbatim_min_tail_tokens(model_id),
        "summary_injection_tokens": summary_injection_tok,
        "primary_system_tokens": prim_tokens,
        "tools_schema_tokens": tools_tokens,
        "total_projection_tokens": total_projection_tok,
        # 模型上下文窗口（输入侧）。环形进度的分母用它——环 = (system+messages) / 模型承载力。
        # 与压缩判定用的 verbatim_hard_max_tokens 是两套口径：前者看『还能装多少』，后者决定何时压缩。
        "model_max_input_tokens": model_max_input_tokens_for(model_id),
    }
    # primary_system_l1_chars 仅在估出时写（与历史一致；None 表示未估算）。
    if primary_system_l1_chars is not None:
        out["primary_system_l1_chars"] = int(primary_system_l1_chars)
    return out


def tool_soft_trim_enabled() -> bool:
    """是否对 role=tool 的 content 做头尾保留、中间省略（主模型与压缩摘要均适用）。"""
    return _cfg_bool("FLOPS_TOOL_SOFT_TRIM_ENABLED", True)


def tool_soft_trim_max_chars() -> int:
    return max(200, _cfg_int("FLOPS_TOOL_SOFT_TRIM_MAX_CHARS", 4000))


def tool_soft_trim_head_chars() -> int:
    return max(0, _cfg_int("FLOPS_TOOL_SOFT_TRIM_HEAD_CHARS", 1500))


def tool_soft_trim_tail_chars() -> int:
    return max(0, _cfg_int("FLOPS_TOOL_SOFT_TRIM_TAIL_CHARS", 1500))


def tool_soft_trim_exempt_names() -> Set[str]:
    """豁免集合里的 tool 结果**不做**软裁剪——典型 doc_read：其全文是 agent 后续 doc_edit_as_md
    拼 old_string / prefix / suffix 的唯一可信源；中间被省略后 agent 只能凭头尾「脑补」中段，
    给出的 old_string 跟实际文档对不上，整条编辑链路断在 server 端 not-found。
    覆盖：`FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS=doc_read,doc_paper_read,...`（逗号分隔）。"""
    raw = os.environ.get(
        "FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS",
        "doc_read,doc_paper_read",
    )
    return {n.strip() for n in raw.split(",") if n.strip()}


def soft_trim_tool_text(
    s: str,
    *,
    tool_name: Optional[str] = None,
    max_chars_override: Optional[int] = None,
) -> str:
    """
    超过 max 字符时保留头、尾各一段，中间用省略标记（与 OpenClaw context-pruning 软裁剪同思路）。
    未超长则原样返回。tool_name 在豁免集合里时直接原样返回（如 doc_read）。

    max_chars_override：分级裁剪用——「最近 N 条」tool 结果给更大预算（见 _tool_text_for_tier）。
    给定 override 时头/尾按预算自适应填满（而非固定 1500/1500），尽量多保留近端工具产物。

    省略标记里写明「重跑该工具可取回原文」：模型据此知道中段是可恢复的，不必凭头尾脑补中段。
    """
    if tool_name and tool_name in tool_soft_trim_exempt_names():
        return s or ""
    if not tool_soft_trim_enabled() or not s:
        return s
    if max_chars_override is not None and max_chars_override > 0:
        max_c = max_chars_override
        # 大预算档：头尾各占预算的一半，下面 budget 再统一钳
        head_n = tail_n = max_c
    else:
        max_c = tool_soft_trim_max_chars()
        head_n = tool_soft_trim_head_chars()
        tail_n = tool_soft_trim_tail_chars()
    if len(s) <= max_c:
        return s
    marker = "\n...[middle omitted {n} chars — re-run the tool for the full result]...\n"
    marker_room = len(marker.format(n=0)) + 32
    budget = max_c - marker_room
    if budget < 64:
        return s[:max_c] + f"\n...[truncated {len(s) - max_c} chars — re-run the tool for full output]"
    h = min(head_n, budget // 2)
    t = min(tail_n, budget - h)
    if h + t == 0 or h + t >= len(s):
        return s[:max_c] + f"\n...[truncated {len(s) - max_c} chars — re-run the tool for full output]"
    omitted = len(s) - h - t
    mid = marker.format(n=omitted)
    return s[:h] + mid + s[len(s) - t :]


def _tool_content_to_raw_str(content: Any) -> str:
    """把 tool 消息 content 规范成字符串（不裁剪）。分级渲染与 stub 计数共用。

    这里顺手剥掉 show_visual 的 widget_code（图卡代码只给前端 iframe 渲染，回喂模型没用
    又极占上下文）。**必须在软裁剪之前**——一旦被 soft_trim 截成半截字符串，JSON 就解析
    不出来、也就剥不掉了。放在这个口子上，读时分级渲染（_tool_text_for_tier，含 stub 的
    len 判定）、字符计数（_projection_char_weight）与压缩摘要 transcript 三处口径天然一致。
    widget_title 保留：图卡回注的用户消息带【图卡·title】前缀，模型靠它做溯源。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return strip_show_visual_widget_code_in_text(content)
    try:
        return json.dumps(strip_show_visual_widget_code(content), ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def tool_content_to_trimmed_str(content: Any, *, tool_name: Optional[str] = None) -> str:
    """将 tool 消息的 content 规范为字符串再软裁剪。tool_name 用于豁免判定（见 soft_trim_tool_text）。"""
    return soft_trim_tool_text(_tool_content_to_raw_str(content), tool_name=tool_name)


# ============================================================================
# 读时分级裁剪（按 tool 结果新旧分档）+ 图片读时策略
#
# 设计：tool 结果的「档位」是**全局属性**——按它距整段 messages 尾部的 tool 结果条数定档，
# 与切分起点无关。因此 counter（_projection_char_weight 口径）与 builder（expand）共用同一
# 张 tier 映射即可永远对齐；下游计数函数在未显式传入时**惰性**自算同一张表，老调用点零改动。
#
#   full（最近 N 条）   → 大预算软裁剪（默认 16000），近端工具产物尽量保真
#   std （中段）        → 标准软裁剪（默认 4000，沿用原行为）
#   stub（足够老）      → 整段降为一行占位（带「重跑可取回」恢复提示）
#
# 图片：只保留投影里最近 K 张图，更早的 image 块替换为文本占位（builder-only；图片在 L1 字符
# 口径里本就按 0 计，stub 只会让真实 payload 变小，方向安全）。
# ============================================================================

_TOOL_STUB_TEMPLATE = (
    "[old tool result elided · ~{n} chars · re-run the tool to retrieve the full output]"
)
_IMAGE_STUB_TEXT = (
    "[old image elided to save context · only the most recent images are kept inline]"
)
_MIDDLE_OMIT_MARKER = (
    "\n...[middle omitted {n} chars · full content retained server-side]...\n"
)
# regime B（最新一条 user 消息按剩余预算保全）算预算时留的字符安全垫，避免恰好压线。
_USER_REGIME_B_SAFETY_CHARS = 4_000


def _middle_omit_trim(s: str, max_chars: int) -> str:
    """通用「留头尾、中段省略」软裁——与 soft_trim_tool_text 同思路，但不挂 tool 豁免/开关，
    供 user 消息、tool_call 参数复用。未超长原样返回；原文永远只在投影态裁,落库不变。"""
    if not s or max_chars <= 0 or len(s) <= max_chars:
        return s
    marker_room = len(_MIDDLE_OMIT_MARKER.format(n=len(s))) + 8
    budget = max_chars - marker_room
    if budget < 64:
        return s[:max_chars] + f"\n...[truncated {len(s) - max_chars} chars · full content retained server-side]"
    h = budget // 2
    t = budget - h
    omitted = len(s) - h - t
    return s[:h] + _MIDDLE_OMIT_MARKER.format(n=omitted) + s[len(s) - t :]


def _trim_user_content(content: Any, max_chars: int) -> Any:
    """对 user content 做 regime A/B 软裁：str 直接裁；list 形态只裁 text 块、保留图片块
    （图片由 _apply_image_recency_policy 另行处理）。max_chars<=0 或未启用时原样返回。"""
    if not user_msg_soft_trim_enabled() or max_chars <= 0 or content is None:
        return content
    if isinstance(content, str):
        return _middle_omit_trim(content, max_chars)
    if isinstance(content, list):
        content = cast(List[Any], content)
        out: List[Any] = []
        for b in content:
            if not isinstance(b, dict):
                out.append(b)
                continue
            b = cast(Dict[str, Any], b)
            if b.get("type") == "text" and isinstance(b.get("text"), str):
                out.append({**b, "text": _middle_omit_trim(b["text"], max_chars)})
            else:
                out.append(b)
        return out
    return content


def _trim_tool_calls_args(tool_calls: Any, max_chars: int) -> Any:
    """对 assistant tool_calls 的 function.arguments 做软裁（留头尾、中段省略），
    id / name / 结构原样保留——不破 tool-call 协议配对。未启用/无超长时原样返回引用。"""
    if not toolcall_args_soft_trim_enabled() or max_chars <= 0:
        return tool_calls
    if not isinstance(tool_calls, list):
        return tool_calls
    tool_calls = cast(List[Any], tool_calls)
    changed = False
    out: List[Any] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            out.append(tc)
            continue
        tc = cast(Dict[str, Any], tc)
        fn = tc.get("function")
        if not isinstance(fn, dict):
            out.append(tc)
            continue
        fn = cast(Dict[str, Any], fn)
        args = fn.get("arguments")
        if isinstance(args, str) and len(args) > max_chars:
            new_fn = {**fn, "arguments": _middle_omit_trim(args, max_chars)}
            out.append({**tc, "function": new_fn})
            changed = True
        else:
            out.append(tc)
    return out if changed else tool_calls


def proj_recency_grading_enabled() -> bool:
    return _cfg_bool("FLOPS_CONTEXT_PROJ_RECENCY_GRADING", True)


def proj_recent_tool_full_count() -> int:
    """尾部最近 N 条 tool 结果走大预算档；0 关闭 full 档。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_PROJ_RECENT_TOOL_FULL_COUNT", 3))


def proj_recent_tool_full_max_chars() -> int:
    """full 档软裁剪预算（须 ≥ 标准档，否则退回标准档）。"""
    return max(
        tool_soft_trim_max_chars(),
        _cfg_int("FLOPS_CONTEXT_PROJ_RECENT_TOOL_MAX_CHARS", 16_000),
    )


def proj_tool_stub_after_count() -> int:
    """从尾部数，第 N 条之后的 tool 结果降为一行占位；0 关闭 stub 档。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_PROJ_TOOL_STUB_AFTER_COUNT", 24))


def proj_tool_stub_min_chars() -> int:
    """原文短于此值的 tool 结果即便落在 stub 档也原样保留（占位比正文还长没意义）。"""
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_PROJ_TOOL_STUB_MIN_CHARS", 400))


def proj_recent_image_keep() -> int:
    """投影里保留为活图的最近图片张数；其余替换为文本占位。负值=不处理。"""
    return _cfg_int("FLOPS_CONTEXT_PROJ_RECENT_IMAGE_KEEP", 2)


# --- user 消息 / tool_call 参数 读时软裁（与 tool 结果分级同思路，补齐"非 tool 内容无裁剪路径"的洞）---

def user_msg_soft_trim_enabled() -> bool:
    """是否对 role=user 的文本做"留头尾、中段省略"读时软裁（原文落库不变）。"""
    return _cfg_bool("FLOPS_USER_MSG_SOFT_TRIM_ENABLED", True)


def user_msg_soft_trim_max_chars() -> int:
    """regime A：历史(非最新)user 消息软裁预算。默认 600——短意图天然不触发，只削大粘贴。"""
    return max(0, _cfg_int_nonneg("FLOPS_USER_MSG_SOFT_TRIM_MAX_CHARS", 600))


def user_latest_msg_min_chars() -> int:
    """regime B：最新一条 user 消息无论剩余预算多紧也至少保留的字符数（地板）。默认 4000。"""
    return max(0, _cfg_int_nonneg("FLOPS_USER_LATEST_MSG_MIN_CHARS", 4_000))


def toolcall_args_soft_trim_enabled() -> bool:
    """是否对 assistant tool_call 的 arguments 做读时软裁（id/name/配对保留）。"""
    return _cfg_bool("FLOPS_TOOLCALL_ARGS_SOFT_TRIM_ENABLED", True)


def toolcall_args_soft_trim_max_chars() -> int:
    """assistant tool_call 参数软裁预算。默认 4000——防 write_file/doc_edit 贴大块占满尾部。"""
    return max(0, _cfg_int("FLOPS_TOOLCALL_ARGS_SOFT_TRIM_MAX_CHARS", 4_000))


def _compute_tool_tiers(messages: List[Dict[str, Any]]) -> Dict[int, str]:
    """
    全局给每条 role=tool 消息定档（full/std/stub），key=msg_idx；非 tool 不入表。
    从尾部往前数 tool 结果条数 seen：seen<full_n → full；seen≥stub_after → stub；其余 std。
    grading 关闭时返回空表（全部按 std 走，等价原行为）。
    """
    if not proj_recency_grading_enabled():
        return {}
    full_n = proj_recent_tool_full_count()
    stub_after = proj_tool_stub_after_count()
    tiers: Dict[int, str] = {}
    seen = 0
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "tool":  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            continue
        if seen < full_n:
            tiers[i] = "full"
        elif stub_after > 0 and seen >= stub_after:
            tiers[i] = "stub"
        else:
            tiers[i] = "std"
        seen += 1
    return tiers


def _tool_text_for_tier(
    content: Any, tier: Optional[str], *, tool_name: Optional[str] = None
) -> str:
    """按档渲染 tool 结果文本。豁免工具（doc_read 等）永不 stub、永不裁（锚点编辑需全文）。"""
    if tool_name and tool_name in tool_soft_trim_exempt_names():
        return _tool_content_to_raw_str(content)
    if tier == "stub":
        raw = _tool_content_to_raw_str(content)
        if len(raw) <= proj_tool_stub_min_chars():
            return tool_content_to_trimmed_str(content, tool_name=tool_name)
        return _TOOL_STUB_TEMPLATE.format(n=len(raw))
    if tier == "full":
        return soft_trim_tool_text(
            _tool_content_to_raw_str(content),
            tool_name=tool_name,
            max_chars_override=proj_recent_tool_full_max_chars(),
        )
    return tool_content_to_trimmed_str(content, tool_name=tool_name)


def _is_image_block(b: Any) -> bool:
    if not isinstance(b, dict):
        return False
    b = cast(Dict[str, Any], b)
    return b.get("type") in ("image", "image_url") or "image_url" in b


def _apply_image_recency_policy(llm_msgs: List[Dict[str, Any]], keep: int) -> List[Dict[str, Any]]:
    """
    只保留 llm_msgs 里最近 keep 张图为活图，更早的 image 块替换成文本占位。
    keep<0 关闭；图片总数 ≤ keep 时原样返回。仅作用于 list 形态的 content。
    """
    if keep < 0:
        return llm_msgs
    positions: List[Tuple[int, int]] = []
    for mi, m in enumerate(llm_msgs):
        c = m.get("content")
        if isinstance(c, list):
            c = cast(List[Any], c)
            for bj, b in enumerate(c):
                if _is_image_block(b):
                    positions.append((mi, bj))
    if len(positions) <= keep:
        return llm_msgs
    drop = set(positions[: len(positions) - keep] if keep > 0 else positions)
    out: List[Dict[str, Any]] = []
    for mi, m in enumerate(llm_msgs):
        c = m.get("content")
        if not isinstance(c, list):
            out.append(m)
            continue
        c = cast(List[Any], c)
        touched = False
        new_c: List[Any] = []
        for bj, b in enumerate(c):
            if (mi, bj) in drop:
                new_c.append({"type": "text", "text": _IMAGE_STUB_TEXT})
                touched = True
            else:
                new_c.append(b)
        out.append({**m, "content": new_c} if touched else m)
    return out


# ============================================================================
# Token 计量（取代字符计量做压缩判定）
#
# 取证：claudecode / openclaw 两套成熟系统在压缩**判定热路径**上都不跑真 tokenizer，
# 而是 chars/ratio 粗估 + 图片 flat 常数 + 保守系数（CC 还用上一轮真实 usage 锚定前缀、
# 只估增量）。我们照搬这套，并补上两家都缺、而中文场景最要命的 **CJK 感知**——
# 中文用 len/4 会把 token 低估近 2 倍。
#
#   tokens ≈ ceil( (CJK字符/CJK_RATIO + 其余字符/LATIN_RATIO) × 安全系数 × 全局校准 )
#   图片块按 flat 常数计（base64 真长度无意义，见 CC 注释）。
#
# 全局校准 FLOPS_TOK_GLOBAL_CALIBRATION：先留一个手调旋钮纠系统性偏差；按对话真实
# usage_stats.prompt_tokens 自动反推的 per-conversation 校准是后续增量（需 server 侧写回）。
# ============================================================================

# CJK / 全角标点 / 假名 / 谚文等「一字≈一 token 量级」的码段
_CJK_RE = re.compile(
    r"[　-〿぀-ヿ㐀-䶿一-鿿"
    r"豈-﫿＀-￯가-힯]"
)


def _tok_cjk_chars_per_token() -> float:
    return max(0.5, float(_cfg_num("FLOPS_TOK_CJK_CHARS_PER_TOKEN", 1.7)))


def _tok_latin_chars_per_token() -> float:
    return max(1.0, float(_cfg_num("FLOPS_TOK_LATIN_CHARS_PER_TOKEN", 4.0)))


def _tok_image_tokens() -> int:
    return max(0, _cfg_int_nonneg("FLOPS_TOK_IMAGE_TOKENS", 1500))


def _tok_safety_margin() -> float:
    return max(1.0, float(_cfg_num("FLOPS_TOK_SAFETY_MARGIN", 1.15)))


def _tok_global_calibration() -> float:
    return max(0.1, float(_cfg_num("FLOPS_TOK_GLOBAL_CALIBRATION", 1.0)))


def estimate_tokens(text: str) -> int:
    """CJK 感知的 token 估算（× 安全系数 × 全局校准）。空串 → 0。"""
    if not text:
        return 0
    n = len(text)
    # sub 在 C 层一次扫完，比逐字符快得多
    other = len(_CJK_RE.sub("", text))
    cjk = n - other
    raw = cjk / _tok_cjk_chars_per_token() + other / _tok_latin_chars_per_token()
    return int(math.ceil(raw * _tok_safety_margin() * _tok_global_calibration()))


def _weigh_text(s: str, unit: str) -> int:
    """unit='token' → estimate_tokens；否则字符数。"""
    if not s:
        return 0
    return estimate_tokens(s) if unit == "token" else len(s)


def _content_text_and_image_count(content: Any) -> Tuple[str, int]:
    """把 user/assistant 的 content 拆成 (拼接文本, 图片块数)。"""
    if content is None:
        return "", 0
    if isinstance(content, str):
        return content, 0
    if isinstance(content, list):
        content = cast(List[Any], content)
        parts: List[str] = []
        imgs = 0
        for b in content:
            if isinstance(b, dict):
                b = cast(Dict[str, Any], b)
                if _is_image_block(b):
                    imgs += 1
                else:
                    t = b.get("text")
                    if isinstance(t, str):
                        parts.append(t)
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts), imgs
    return str(content), 0


def _image_weight(img_count: int, unit: str) -> int:
    """图片块权重：token 口径按 flat 常数计；char 口径维持历史（0，不进字符预算）。"""
    if unit != "token" or img_count <= 0:
        return 0
    return img_count * _tok_image_tokens()


# 判定阈值：token 口径。**纯百分比驱动**——触发线 = 模型窗口 × max_window_fraction()，
# 压缩目标 = 模型窗口 × min_window_fraction()，二者天然形成滞后区间（默认 33%→66%）防抖。
# 绝对值 *_MAX_TOKENS / *_HARD_MAX_TOKENS 退居兜底：仅在拿不到 model_id 或窗口过小
# （< small_window_floor()）时用，避免小窗口下可行带塌缩死锁。
# verbatim_bounds() / verbatim_hard_max_chars() / verbatim_min_tail_chars() 仍是字符口径，
# 供展示端点与 transcript 估长用；判定一律走下面的 *_tok。
def max_window_fraction() -> float:
    """触发压缩的模型窗口占比；默认 0.66。越界（非 (0,1]）回退默认。"""
    f = _cfg_num("FLOPS_CONTEXT_MAX_WINDOW_FRACTION", 0.66)
    if not (0.0 < f <= 1.0):
        return 0.66
    return f


def min_window_fraction() -> float:
    """压缩后目标的模型窗口占比；默认 0.33。越界回退默认；并强制 < max_window_fraction()。"""
    f = _cfg_num("FLOPS_CONTEXT_MIN_WINDOW_FRACTION", 0.33)
    if not (0.0 < f <= 1.0):
        f = 0.33
    mx = max_window_fraction()
    if f >= mx:
        # 目标必须严格低于触发线，否则滞后区间塌缩 → 抖动/死循环。clamp 到触发线一半。
        f = mx * 0.5
    return f


def small_window_floor() -> int:
    """模型窗口低于此值（token）时百分比方案才退回绝对兜底。

    从 100K 降到 20K：旧 100K 地板会把『已知的中小窗口』（如 qwen-max 真实 30,720）误判为
    不可用 → 换成更大的绝对兜底 soft 64K / hard 80K，反而**超过真实窗口 → 必超限**。
    降到 20K 后，[20K, 100K) 的已知窗口改走百分比方案（窗口×0.66 触发 / ×0.95 硬闸），
    始终落在真实窗口内。仅当窗口 < 20K（极小或不可查）才用绝对兜底——此时百分比带会与
    绝对 min-tail(20K) 塌缩，绝对兜底确实更稳。"""
    return max(1, _cfg_int("FLOPS_CONTEXT_SMALL_WINDOW_FLOOR_TOKENS", 20_000))


def _model_window_usable(model_id: Optional[str]) -> int:
    """可用于百分比方案的模型窗口；0 表示不可用（无 model_id 或窗口 < floor）→ 走绝对兜底。
    已知的中小窗口（≥ floor，如 qwen-max 30K）直接返回真窗走百分比，不再丢弃换更大的绝对兜底。"""
    if not model_id:
        return 0
    window = model_max_input_tokens_for(model_id)
    if window < small_window_floor():
        return 0
    return window


def verbatim_max_tokens_limit(model_id: Optional[str] = None) -> int:
    """软触发线（token）：合计超过即（异步）压缩。
    有 model_id 且窗口 ≥ small_window_floor() → 模型窗口 × max_window_fraction()；
    否则回退绝对值（窗口不可查 / 太小时兜底，原 200K 字符 ÷ blended ratio ≈ 64K）。"""
    window = _model_window_usable(model_id)
    if window > 0:
        return max(1, int(window * max_window_fraction()))
    return max(1, _cfg_int("FLOPS_CONTEXT_COMPRESS_VERBATIM_MAX_TOKENS", 64_000))


def verbatim_min_tokens() -> int:
    return max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TOKENS", 0))


def verbatim_hard_max_tokens(model_id: Optional[str] = None) -> int:
    """硬上限（token）：合计超过须排空压缩后再调主模型。由软触发线派生（不暴露第三个旋钮）：
    百分比方案下 = max(soft+1, 窗口×0.95)；绝对兜底下 = max(soft+1, 配置绝对值)。"""
    soft = verbatim_max_tokens_limit(model_id)
    window = _model_window_usable(model_id)
    if window > 0:
        return max(soft + 1, int(window * 0.95))
    v = _cfg_int("FLOPS_CONTEXT_COMPRESS_VERBATIM_HARD_MAX_TOKENS", 80_000)  # 250K字符÷3.1
    return max(soft + 1, v)


#: min-tail 相对模型窗口的上限占比。小窗口下把绝对 min-tail 压到窗口内，防可行带塌缩（见下）。
_MIN_TAIL_WINDOW_FRACTION = 0.25


def verbatim_min_tail_tokens(model_id: Optional[str] = None) -> int:
    """逐字尾部下限（token）。绝对配置值 20K，但**受模型窗口封顶**（窗口 × 0.25）。

    为什么要封顶：min-tail 是绝对值地板，而触发线/目标是窗口百分比。窗口一小，两者就打架——
    以本地 flops 模型 20,480 为例，未封顶时 min_tail(20,000) 已经超过软触发线(13,516)，
    切分点判定 `_tail_verbatim_constraints_met` 永远要求「尾部 ≥ 20K token」，等价于**只能全量
    verbatim**：压不动 → 一路涨到硬闸 19,456 → 每次都排空同步压缩、每次又切不出合法点 = 卡死。
    同样的账在 dashscope/qwen-max（30,720）上也成立（floor_hi 30,000 > trigger 20,275）。
    封顶后 20,480 → min_tail 5,120，与 target_hi 9,120 / trigger 13,516 / hard 19,456 层层递增。
    大窗口（≥80K）下 窗口×0.25 ≥ 20K，取配置值本身，**行为不变**。"""
    base = max(0, _cfg_int_nonneg("FLOPS_CONTEXT_COMPRESS_VERBATIM_MIN_TAIL_TOKENS", 20_000))
    window = _model_window_usable(model_id)
    if window <= 0:
        return base
    return max(0, min(base, int(window * _MIN_TAIL_WINDOW_FRACTION)))


def verbatim_bounds_tok(model_id: Optional[str] = None) -> Tuple[int, int]:
    """repair / rehome 判定『active 是否还在可接受区间』用：(下限, 上限)。
    上限 = 软触发线（百分比或绝对，与 plan 的 trigger 同源），从而落在 [下限, 触发线] 区间内的
    active 不被重做——这正是 33%→66% 滞后的实现（不在此处用 min_frac 收窄，否则会反复 rehome）。"""
    mn = verbatim_min_tokens()
    mx = verbatim_max_tokens_limit(model_id)
    if mx <= mn:
        mx = mn + 1
    return mn, mx


def _compaction_plan_thresholds(model_id: Optional[str]) -> Tuple[int, int, int]:
    """返回 (trigger, target_lo, target_hi)，token 口径，供 _plan_new_compaction 用。

    - 窗口可用（≥ floor）：百分比方案。trigger=窗口×max_frac；target_hi=窗口×min_frac（切分目标
      天花板，即 _compute_ideal 的 max_c）；target_lo=max(0, target_hi - slack)（地板，即 min_c）。
      小窗口护栏：target_hi 必须高出 min-tail 地板足够余量，否则可行带塌缩 → clamp 抬到
      min_tail + margin（但不超过 trigger-1）。
    - 窗口不可用：绝对兜底。trigger=target_hi=软触发线(soft)，target_lo=verbatim_min_tokens()
      —— 退化为旧的单带 [min, soft] + soft 触发，行为与百分比方案上线前完全一致。"""
    trigger = verbatim_max_tokens_limit(model_id)
    window = _model_window_usable(model_id)
    if window <= 0:
        return trigger, verbatim_min_tokens(), trigger
    target_hi = max(1, int(window * min_window_fraction()))
    # 小窗口护栏：min-tail 是绝对值地板，target_hi 必须留出余量容纳它，否则切不出合法点
    min_tail = verbatim_min_tail_tokens(model_id)
    margin = max(4_000, min_tail // 2)
    floor_hi = min_tail + margin
    if target_hi < floor_hi:
        target_hi = min(trigger - 1, floor_hi) if trigger - 1 > floor_hi else floor_hi
    slack = max(1, target_hi // 4)
    target_lo = max(0, target_hi - slack)
    return trigger, target_lo, target_hi


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text_from_content(content: Any, max_chars: int = 8000) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        s = content
    elif isinstance(content, list):
        content = cast(List[Any], content)
        parts: List[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block = cast(Dict[str, Any], block)
            if block.get("type") == "text":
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


def _assistant_projection_char_weight(m: Dict[str, Any], *, unit: str = "char") -> int:
    """与 expand 一致：正文 + tool_calls 的 arguments（未再截断）。unit 决定字符/ token 口径。"""
    text, imgs = _content_text_and_image_count(m.get("content"))
    w = _weigh_text(text, unit) + _image_weight(imgs, unit)
    tcs = m.get("tool_calls")
    if not isinstance(tcs, list):
        return w
    tcs = cast(List[Any], tcs)
    for tc in tcs:
        if not isinstance(tc, dict):
            continue
        tc = cast(Dict[str, Any], tc)
        fn_raw = tc.get("function")
        fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
        args = fn.get("arguments")
        if isinstance(args, str):
            arg_s = args
        else:
            try:
                arg_s = json.dumps(args, ensure_ascii=False)
            except (TypeError, ValueError):
                arg_s = str(args)
        # 与 builder 同口径：tool_call 参数读时软裁后再计重。
        if toolcall_args_soft_trim_enabled():
            arg_s = _middle_omit_trim(arg_s, toolcall_args_soft_trim_max_chars())
        w += _weigh_text(arg_s, unit)
    return w


def _verbatim_slice_char_count(
    messages: List[Dict[str, Any]],
    start: int,
    end: int,
    format_metadata: Callable[[Dict[str, Any]], str],
    *,
    tool_tiers: Optional[Dict[int, str]] = None,
    unit: str = "char",
) -> int:
    """messages[start:end) 在进主模型口径下的累计权重（unit='token' 走 token 估算，否则字符）。
    tool_tiers 未传时惰性自算同一张分级表，保证与 builder 同口径。"""
    if tool_tiers is None:
        tool_tiers = _compute_tool_tiers(messages)
    total = 0
    for i in range(max(0, start), min(end, len(messages))):
        m = messages[i]
        if isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            total += _projection_char_weight(m, format_metadata, tier=tool_tiers.get(i), unit=unit)
    return total


def _suffix_l1_totals(
    messages: List[Dict[str, Any]],
    format_metadata: Callable[[Dict[str, Any]], str],
    *,
    tool_tiers: Optional[Dict[int, str]] = None,
    unit: str = "char",
) -> List[int]:
    """suffix[i] = messages[i:] 的累计权重；suffix[len]=0。unit 决定字符/ token 口径。"""
    if tool_tiers is None:
        tool_tiers = _compute_tool_tiers(messages)
    L = len(messages)
    suffix = [0] * (L + 1)
    for i in range(L - 1, -1, -1):
        m = messages[i]
        w = (
            _projection_char_weight(m, format_metadata, tier=tool_tiers.get(i), unit=unit)
            if isinstance(m, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            else 0
        )
        suffix[i] = suffix[i + 1] + w
    return suffix


def _tail_verbatim_constraints_met(
    messages: List[Dict[str, Any]],
    tail_start: int,
    format_metadata: Callable[[Dict[str, Any]], str],
    *,
    suffix: Optional[List[int]] = None,
    tool_tiers: Optional[Dict[int, str]] = None,
    unit: str = "char",
    model_id: Optional[str] = None,
) -> bool:
    """
    tool 对齐后的尾起点 tail_start：检查是否满足 MIN_TAIL（字符或 token，按 unit）/ MIN_TAIL_MESSAGES。
    会话不足时按「能保留的全文」放宽（条数取 min(配置, L)；量取 min(配置, 全文尾累计)）。

    model_id 只影响 token 口径的 MIN_TAIL：小窗口模型下 min-tail 受窗口封顶，
    见 verbatim_min_tail_tokens（不传 = 沿用绝对配置值）。
    """
    L = len(messages)
    if tail_start < 0 or tail_start > L:
        return False
    cfg_c = verbatim_min_tail_tokens(model_id) if unit == "token" else verbatim_min_tail_chars()
    cfg_m = verbatim_min_tail_messages()
    if cfg_c <= 0 and cfg_m <= 0:
        return True
    suf = (
        suffix
        if suffix is not None
        else _suffix_l1_totals(messages, format_metadata, tool_tiers=tool_tiers, unit=unit)
    )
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


def _prune_context_summaries_above_exclusive_end(conversation: Dict[str, Any], cap_exclusive_end: int) -> bool:
    """删除 covers_exclusive_end > cap 的归档（覆盖范围更激进的旧摘要）。返回是否改动了列表。"""
    summaries_raw = conversation.get("context_summaries")
    if not isinstance(summaries_raw, list):
        return False
    summaries = cast(List[Any], summaries_raw)
    kept: List[Dict[str, Any]] = []
    for s in summaries:
        if not isinstance(s, dict):
            continue
        s = cast(Dict[str, Any], s)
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


def _projection_char_weight(
    msg: Dict[str, Any],
    format_metadata: Callable[[Dict[str, Any]], str],
    *,
    tier: Optional[str] = None,
    unit: str = "char",
    user_max_chars: Optional[int] = None,
) -> int:
    """
    单条 canonical 消息在「进主模型」口径下的权重：unit='token' 走 CJK 感知 token 估算
    （图片块按 flat 常数计），否则字符。tool 用分级后文本；user 含 metadata 前置 system
    等价长度；assistant 含 tool_calls 参数。tier 与 builder 共用 _tool_text_for_tier 保持同口径。

    user_max_chars：user 文本软裁预算。None → 用 regime A 默认（user_msg_soft_trim_max_chars）；
    显式传入用于 regime B（最新一条 user 按剩余预算）。与 builder 的 _trim_user_content 同口径。
    """
    if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
        return 0
    role = msg.get("role") or ""
    if role == "user":
        content = msg.get("content")
        if user_msg_soft_trim_enabled():
            budget = (
                user_max_chars
                if user_max_chars is not None
                else user_msg_soft_trim_max_chars()
            )
            content = _trim_user_content(content, budget)
        text, imgs = _content_text_and_image_count(content)
        w = _weigh_text(text, unit) + _image_weight(imgs, unit)
        meta = msg.get("metadata")
        if isinstance(meta, dict):
            meta = cast(Dict[str, Any], meta)
            ms = format_metadata(meta).strip()
            if ms:
                w += _weigh_text(_METADATA_LINE_PREFIX + ms, unit)
        return w
    if role == "assistant":
        return _assistant_projection_char_weight(msg, unit=unit)
    if role == "tool":
        return _weigh_text(_tool_text_for_tier(msg.get("content"), tier), unit)
    text, imgs = _content_text_and_image_count(msg.get("content"))
    return _weigh_text(text, unit) + _image_weight(imgs, unit)


def serialize_messages_for_summary(
    messages: List[Dict[str, Any]],
    start: int,
    end: int,
) -> str:
    """闭区间逻辑：[start, end) 与 Python slice 一致。tool 行使用与主模型相同的软裁剪。"""
    lines: List[str] = []
    for i in range(max(0, start), min(end, len(messages))):
        m = messages[i]
        if not isinstance(m, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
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
                tcs = cast(List[Any], tcs)
                for tc in tcs[:20]:
                    if not isinstance(tc, dict):
                        continue
                    tc = cast(Dict[str, Any], tc)
                    fn_raw = tc.get("function")
                    fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
                    name = fn.get("name") or ""
                    args = fn.get("arguments") or ""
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


def _build_from_scratch_transcript(messages: List[Dict[str, Any]], new_until: int) -> str:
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


def _get_active_summary(conversation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    aid = conversation.get("active_context_summary_id")
    if not aid or not isinstance(aid, str):
        return None
    summaries_raw: Any = conversation.get("context_summaries") or []
    summaries: List[Any] = cast(List[Any], summaries_raw) if isinstance(summaries_raw, list) else []
    for s in summaries:
        if not isinstance(s, dict):
            continue
        s = cast(Dict[str, Any], s)
        if s.get("id") == aid:
            return s
    return None


def _try_rehome_context_summary_from_archive(
    conversation: Dict[str, Any],
    msg_len: int,
    *,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    model_id: Optional[str] = None,
) -> bool:
    """
    在归档中寻找 0 <= covers_exclusive_end <= msg_len 且 **合计** L1 token 数在 [MIN,触发线] 内的记录；
    合计 = primary_system + 该条摘要注入 + 尾部消息。区间上限用百分比触发线（见 verbatim_bounds_tok）。
    若有多个，取 covers_exclusive_end 最大者。成功则设 active 并 prune 掉 e 更大的归档。
    """
    if msg_len <= 0:
        return False
    summaries_raw: Any = conversation.get("context_summaries") or []
    if not isinstance(summaries_raw, list):
        return False
    summaries = cast(List[Any], summaries_raw)
    msgs_raw = conversation.get("messages")
    msgs: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], msgs_raw) if isinstance(msgs_raw, list) else []
    )
    fmt = _default_format_metadata
    lo_c, hi_c = verbatim_bounds_tok(model_id)
    overhead = _decision_overhead_tokens(primary_system_l1_chars, tools_schema_l1_chars)
    suffix = _suffix_l1_totals(msgs, fmt, unit="token")

    best_e: int = -1
    best_id: Optional[str] = None
    best_tail_chars: int = 0
    best_combined: int = 0
    for s in summaries:
        if not isinstance(s, dict):
            continue
        s = cast(Dict[str, Any], s)
        e = s.get("covers_exclusive_end")
        if not isinstance(e, int) or e < 0 or e > msg_len or e == msg_len:
            continue
        st: str = (s.get("summary_text") or "").strip()
        if len(st) < 40:
            continue
        sid = s.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        inj = _summary_injection_tokens(st)
        ts = _adjust_tail_start_for_tool_protocol(msgs, e)
        if not _tail_verbatim_constraints_met(msgs, ts, fmt, suffix=suffix, unit="token", model_id=model_id):
            continue
        tail_chars = _verbatim_slice_char_count(msgs, ts, msg_len, fmt, unit="token")
        combined = overhead + inj + tail_chars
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
        "(len=%s tail_tok=%s combined_tok=%s overhead_tok=%s token_bounds=[%s,%s])",
        best_id,
        best_e,
        msg_len,
        best_tail_chars,
        best_combined,
        overhead,
        lo_c,
        hi_c,
    )
    return True


def repair_stale_context_summary(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    *,
    model_id: Optional[str] = None,
) -> bool:
    """
    修正 active：长度越界时从归档重选；否则若当前 **合计** L1 不在 [MIN,触发线] 也重选。
    区间上限取百分比触发线（与 plan 同源），保证 [min_frac,max_frac] 滞后区间内不被反复重做。
    重选成功后 prune 更激进的归档；若无候选则清空 active。
    返回是否改动了会话字段（需写回 Redis）。
    """
    summaries = conversation.get("context_summaries")
    if not isinstance(summaries, list):
        conversation["context_summaries"] = []
    msgs_raw: Any = conversation.get("messages") or []
    msgs: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], msgs_raw) if isinstance(msgs_raw, list) else []
    )
    L = len(msgs)
    fmt = _default_format_metadata
    lo_c, hi_c = verbatim_bounds_tok(model_id)
    overhead = _decision_overhead_tokens(primary_system_l1_chars, tools_schema_l1_chars)

    active = _get_active_summary(conversation)
    if not active:
        # active 丢失（id 为空或指向已被 prune 的记录）：归档里若有合规摘要，直接选一条
        # 免 LLM 的廉价恢复。否则一旦 active 丢了就只能干等下一次 worker 重新摘要，期间整段
        # 退化为全量 verbatim（正是这条 6499 对话卡死的直接原因）。
        had_stale_id = bool(conversation.get("active_context_summary_id"))
        if _try_rehome_context_summary_from_archive(
            conversation,
            L,
            primary_system_l1_chars=primary_system_l1_chars,
            tools_schema_l1_chars=tools_schema_l1_chars,
            model_id=model_id,
        ):
            return True
        if had_stale_id:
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
        end_exc = cast(int, end_exc)
        inj = _summary_injection_tokens((active.get("summary_text") or "").strip())
        tail_start = _adjust_tail_start_for_tool_protocol(msgs, end_exc)
        tail_c = _verbatim_slice_char_count(msgs, tail_start, L, fmt, unit="token")
        combined = overhead + inj + tail_c
        tail_ok = _tail_verbatim_constraints_met(msgs, tail_start, fmt, unit="token", model_id=model_id)
        if lo_c <= combined <= hi_c and tail_ok:
            return False
        logger.info(
            "context_compress: active combined_tok=%s (overhead=%s inj=%s tail=%s) outside [%s,%s], trying archive rehome",
            combined,
            overhead,
            inj,
            tail_c,
            lo_c,
            hi_c,
        )
        if _try_rehome_context_summary_from_archive(
            conversation, L,
            primary_system_l1_chars=primary_system_l1_chars,
            tools_schema_l1_chars=tools_schema_l1_chars,
            model_id=model_id,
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
        conversation, L,
        primary_system_l1_chars=primary_system_l1_chars,
        tools_schema_l1_chars=tools_schema_l1_chars,
        model_id=model_id,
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
        resp = cast(
            "ModelResponse",
            litellm.completion(  # pyright: ignore[reportUnknownMemberType]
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
                **temperature_kwargs(litellm_model, 0.2),
                max_tokens=max_output_tokens(),
                **kwargs,
            ),
        )
    # 未传 stream=True，choices[0] 运行时恒为 Choices（非 StreamingChoices）；
    # ModelResponse.choices 的类型标注是 List[Union[Choices, StreamingChoices]]
    choice = cast("Choices", resp.choices[0]).message
    text = getattr(choice, "content", None) or ""
    if isinstance(text, list):
        text = cast(List[Any], text)
        parts: List[str] = []
        for b in text:
            if isinstance(b, dict):
                b = cast(Dict[str, Any], b)
                parts.append(b.get("text", ""))
            else:
                parts.append(str(b))
        text = "".join(parts)
    return (text or "").strip()


def _plan_new_compaction(
    conversation: Dict[str, Any],
    primary_system_l1_chars: int,
    tools_schema_l1_chars: int,
    *,
    model_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    只读：判断是否需要触发新的压缩 + 计算切分点。返回 None 表示不需要；否则返回:
        {"prev_end": int, "prev_text": str, "new_until": int}

    **纯百分比驱动**（model_id 给得到模型窗口时）：
      trigger   = 窗口 × max_window_fraction()  —— 触发线（合计超过才压）
      target_hi = 窗口 × min_window_fraction()  —— 切分目标天花板（_compute_ideal 的 max_c）
      target_lo = target_hi - slack             —— 切分目标地板（_compute_ideal 的 min_c）
    天然形成 min_frac→max_frac 滞后区间：压到 ~target_hi 后要重新涨到 trigger 才会再压。
    拿不到窗口时退回绝对兜底（见 _compaction_plan_thresholds），行为与上线前一致。

    `prev_text` 仅用于质量门做长度地板比较；新策略不再喂上一代摘要做 merge，而是每次都从
    messages[0..new_until) 的完整 transcript 重头生成摘要（详见 _run_compaction_worker_sync），
    从而避免代际衰减（cs[N-1] 的跳针/退化被原样污染进 cs[N]）。

    `prev_end` 仍然导出，供同步入口校验"新 new_until 必须严格大于上一代覆盖范围"。
    """
    if not context_compress_enabled():
        return None
    msgs_raw = conversation.get("messages")
    if not isinstance(msgs_raw, list):
        return None
    msgs: List[Dict[str, Any]] = cast(List[Dict[str, Any]], msgs_raw)
    if len(msgs) < 2:
        return None

    fmt = _default_format_metadata
    trigger, target_lo, target_hi = _compaction_plan_thresholds(model_id)
    overhead_fixed = _decision_overhead_tokens(primary_system_l1_chars, tools_schema_l1_chars)

    active = _get_active_summary(conversation)
    prev_end = 0
    prev_text = ""
    if active and isinstance(active.get("covers_exclusive_end"), int):
        prev_end = max(0, int(active["covers_exclusive_end"]))
        prev_text = (active.get("summary_text") or "").strip()

    prev_inj = _summary_injection_tokens(prev_text) if prev_text else 0
    overhead = overhead_fixed + prev_inj
    tail_now = _verbatim_slice_char_count(msgs, prev_end, len(msgs), fmt, unit="token")
    if overhead + tail_now <= trigger:
        return None

    new_until = _compute_ideal_covers_exclusive_end(
        msgs, target_lo, target_hi, fmt, overhead=overhead, model_id=model_id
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
    meta: Dict[str, Any],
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
    hard = verbatim_hard_max_tokens(main_model_id)
    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))
    fmt = _default_format_metadata

    def _combined() -> int:
        return combined_projection_decision_tokens(
            meta, prim, tools, format_metadata=fmt
        )

    if _combined() <= hard:
        return

    logger.info(
        "[%s] context_compress: combined_tok=%s > hard_max_tok=%s, draining before LLM",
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

        refresh_compaction_state_from_redis(redis_client, redis_key, meta)
        dirty = repair_stale_context_summary(
            meta, primary_system_l1_chars=prim, tools_schema_l1_chars=tools,
            model_id=main_model_id,
        )
        if dirty:
            try:
                update_root_meta_active_summary_id(
                    redis_client, redis_key, meta.get("active_context_summary_id")
                )
            except Exception as e:
                logger.warning(
                    "[%s] context_compress hard-drain repair save failed: %s",
                    request_id,
                    e,
                )

        if _combined() <= hard:
            return

        if _plan_new_compaction(meta, prim, tools, model_id=main_model_id) is None:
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
    conversation_hint: Optional[Dict[str, Any]] = None,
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
            conversation_hint, primary_system_l1_chars, tools_schema_l1_chars,
            model_id=main_model_id,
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

    # contextvar fence: 加密 conv 在 worker 线程里必须能拿到 K_conv，否则 load_merged
    # 已经把 messages 留成 ciphertext sentinel 形态，喂给 LLM 出来的会是"对没法识别的
    # 文本做总结"——错误摘要静默落库。
    # asyncio.to_thread 用 contextvars.copy_context() 透传上下文是当前 Python（3.9+）
    # 的契约，但没文档保证未来不变；这里硬 assert 让破坏者立即 crash 而不是静默劣化。
    if conv.get("encrypted"):
        from flops_agent.crypto.crypto_context import get_active_kconv
        assert get_active_kconv() is not None, (
            "K_conv missing in compaction worker — contextvars broken "
            "(asyncio.to_thread should copy_context); refusing to summarize ciphertext"
        )

    prim = max(0, int(primary_system_l1_chars))
    tools = max(0, int(tools_schema_l1_chars))

    repair_dirty = repair_stale_context_summary(
        conv, primary_system_l1_chars=prim, tools_schema_l1_chars=tools,
        model_id=main_model_id,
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

    plan = _plan_new_compaction(conv, prim, tools, model_id=main_model_id)
    if plan is None:
        return "skip:not_needed"

    msgs_raw: Any = conv.get("messages") or []
    msgs: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], msgs_raw) if isinstance(msgs_raw, list) else []
    )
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
    conversation: Dict[str, Any],
    *,
    main_model_id: str,
    redis_client: Any,
    redis_key: str,
    request_id: str = "",
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
) -> Tuple[Dict[str, Any], bool]:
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
        conversation, primary_system_l1_chars=prim, tools_schema_l1_chars=tools,
        model_id=main_model_id,
    )

    plan = _plan_new_compaction(conversation, prim, tools, model_id=main_model_id)
    if plan is None:
        return conversation, False
    msgs_raw: Any = conversation.get("messages") or []
    msgs: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], msgs_raw) if isinstance(msgs_raw, list) else []
    )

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

    summaries_raw = conversation.get("context_summaries")
    summaries: List[Dict[str, Any]] = (
        cast(List[Dict[str, Any]], summaries_raw) if isinstance(summaries_raw, list) else []
    )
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


def _default_format_metadata(meta: Dict[str, Any]) -> str:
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


def _adjust_tail_start_for_tool_protocol(messages: List[Dict[str, Any]], start_idx: int) -> int:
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
    messages: List[Dict[str, Any]],
    min_c: int,
    max_c: int,
    format_metadata: Callable[[Dict[str, Any]], str],
    *,
    overhead: int = 0,
    model_id: Optional[str] = None,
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

    # 切分点判定走 token 口径（与 plan 传入的 token 边界/overhead 一致）
    suffix = _suffix_l1_totals(messages, format_metadata, unit="token")

    def _tot_and_tail(n: int) -> Tuple[int, int]:
        ts = _adjust_tail_start_for_tool_protocol(messages, n)
        return oh + suffix[ts], ts

    raw = -1
    for n in range(upper_n_inclusive, -1, -1):
        tot, ts = _tot_and_tail(n)
        if not _tail_verbatim_constraints_met(
                messages, ts, format_metadata, suffix=suffix, unit="token", model_id=model_id
            ):
            continue
        if mc <= tot <= xc:
            raw = n
            break

    if raw < 0:
        for n in range(upper_n_inclusive, -1, -1):
            tot, ts = _tot_and_tail(n)
            if not _tail_verbatim_constraints_met(
                messages, ts, format_metadata, suffix=suffix, unit="token", model_id=model_id
            ):
                continue
            if tot <= xc:
                raw = n
                break
    if raw < 0:
        for n in range(upper_n_inclusive, -1, -1):
            tot, ts = _tot_and_tail(n)
            if not _tail_verbatim_constraints_met(
                messages, ts, format_metadata, suffix=suffix, unit="token", model_id=model_id
            ):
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
    messages: List[Dict[str, Any]],
    *,
    start_idx: int = 0,
    end_idx: Optional[int] = None,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
    tool_tiers: Optional[Dict[int, str]] = None,
    grade: bool = True,
    user_trim_overrides: Optional[Dict[int, int]] = None,
) -> List[Dict[str, Any]]:
    """与 server.py chat_stream 中逐条展开逻辑保持一致（user metadata -> 前置 system）。
    tool 结果按分级（full/std/stub）裁剪；user 文本 / tool_call 参数按读时软裁；最后对整段做
    图片读时策略（只留最近 K 张图）。tool_tiers 未传时惰性自算（与 counter 同口径）。

    user_trim_overrides：{msg_idx: max_chars} 覆盖某条 user 的软裁预算（regime B 用最新一条
    的剩余预算）；未命中的 user 走 regime A 默认。与 counter 的 _trim_user_content 同口径。

    grade=False：关闭分级、user/tool_call 软裁与图片策略——用于「expanded」全量导出口径，
    保持其历史「最大保真、不做投影压缩」的契约。"""
    fmt = format_metadata or _default_format_metadata
    if not grade:
        tool_tiers = {}
    elif tool_tiers is None:
        tool_tiers = _compute_tool_tiers(messages)

    def _user_budget(i: int) -> Optional[int]:
        """该 user 消息读时软裁预算；None=不裁（grade=False 或未启用）。"""
        if not grade or not user_msg_soft_trim_enabled():
            return None
        if user_trim_overrides and i in user_trim_overrides:
            return user_trim_overrides[i]
        return user_msg_soft_trim_max_chars()
    end = len(messages) if end_idx is None else min(end_idx, len(messages))
    # tool_call_id → tool name 索引：soft-trim 时按 tool 名走豁免（如 doc_read 不裁）。
    # 必须扫全 messages，不能只扫窗口——本轮的 tool 结果可能引用更早的 assistant tool_call。
    tc_id_to_name: Dict[str, str] = {}
    for _m in messages:
        if not isinstance(_m, dict) or _m.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            continue
        _tcs = _m.get("tool_calls")
        if not isinstance(_tcs, list):
            continue
        _tcs = cast(List[Any], _tcs)
        for _tc in _tcs:
            if not isinstance(_tc, dict):
                continue
            _tc = cast(Dict[str, Any], _tc)
            _tcid = _tc.get("id")
            _fn_raw = _tc.get("function")
            _fn: Dict[str, Any] = cast(Dict[str, Any], _fn_raw) if isinstance(_fn_raw, dict) else {}
            _name = _fn.get("name")
            if isinstance(_tcid, str) and isinstance(_name, str):
                tc_id_to_name[_tcid] = _name
    out: List[Dict[str, Any]] = []
    for idx in range(max(0, start_idx), end):
        msg = messages[idx]
        if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            continue
        if (
            msg.get("role") == "user"
            and "metadata" in msg
            and isinstance((_meta_val := msg["metadata"]), dict)
        ):
            _meta_val = cast(Dict[str, Any], _meta_val)
            meta_str = fmt(_meta_val)
            if meta_str:
                out.append(
                    {
                        "role": "system",
                        "content": _METADATA_LINE_PREFIX + meta_str,
                    }
                )
            _ub = _user_budget(idx)
            _uc = msg.get("content")
            out.append(
                {"role": "user", "content": _trim_user_content(_uc, _ub) if _ub is not None else _uc}
            )
        else:
            role = msg.get("role")
            content: Any = msg.get("content")
            if role == "tool":
                _tcid = msg.get("tool_call_id")
                _tname = tc_id_to_name.get(_tcid) if isinstance(_tcid, str) else None
                content = _tool_text_for_tier(
                    content, tool_tiers.get(idx), tool_name=_tname
                )
            elif role == "user":
                _ub = _user_budget(idx)
                if _ub is not None:
                    content = _trim_user_content(content, _ub)
            out.append({"role": role, "content": content})
            llm_msg = out[-1]
            if "tool_calls" in msg:
                llm_msg["tool_calls"] = (
                    _trim_tool_calls_args(msg["tool_calls"], toolcall_args_soft_trim_max_chars())
                    if grade
                    else msg["tool_calls"]
                )
            if "tool_call_id" in msg:
                llm_msg["tool_call_id"] = msg["tool_call_id"]
    if not grade:
        return out
    return _apply_image_recency_policy(out, proj_recent_image_keep())


def _gather_recent_tool_results_for_reinject(
    messages: List[Dict[str, Any]],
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
    tc_lookup: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    for i in range(upper):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            continue
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        tcs = cast(List[Any], tcs)
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            tc = cast(Dict[str, Any], tc)
            tcid = tc.get("id")
            if isinstance(tcid, str) and tcid:
                tc_lookup[tcid] = (i, tc)

    picked: List[Tuple[int, str, str]] = []
    used = 0
    for i in range(upper - 1, -1, -1):
        m = messages[i]
        if not isinstance(m, dict) or m.get("role") != "tool":  # pyright: ignore[reportUnnecessaryIsInstance] —— 会话历史来自 Redis/JSON 持久化，可能含旧版/畸形记录
            continue
        text = tool_content_to_trimmed_str(m.get("content"))
        if len(text.strip()) < 200:
            continue
        tcid = m.get("tool_call_id")
        tc_info = tc_lookup.get(tcid) if isinstance(tcid, str) else None
        if tc_info is not None:
            _, tc = tc_info
            fn_raw = tc.get("function")
            fn: Dict[str, Any] = cast(Dict[str, Any], fn_raw) if isinstance(fn_raw, dict) else {}
            name = fn.get("name") or "?"
            args_raw = fn.get("arguments") or ""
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
    messages: List[Dict[str, Any]],
    conversation: Dict[str, Any],
    *,
    format_metadata: Optional[Callable[[Dict[str, Any]], str]] = None,
    primary_system_l1_chars: int = 0,
    tools_schema_l1_chars: int = 0,
    model_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    根据 active 摘要构造发给 LLM 的 messages：1 条 system（摘要）+ 可选 1 条 system
    （重新注入最近 K 条已压缩区的 tool 结果）+ 尾部逐条展开。无 active 或无效时与全量展开等价。

    Tool 结果重注入：摘要会把工具调用的产物压成抽象 bullet（"Done: read avengers log"），
    而对话延续往往需要那些产物的实际内容。这里把已压缩区里最近 K 条 role=tool 结果以系统消息
    形式补回——不破坏 tool-call 协议（不伪造 tool_calls 配对），明示是"restored context"。

    model_id：传入则 repair 的可接受区间走百分比触发线（与 plan 同源），避免 builder 与 plan
    用不同上限把 active 反复 rehome。
    """
    repair_stale_context_summary(
        conversation,
        primary_system_l1_chars=primary_system_l1_chars,
        tools_schema_l1_chars=tools_schema_l1_chars,
        model_id=model_id,
    )
    # 全局分级表算一次，counter（repair 内）与 builder 共用，确保口径一致。
    fmt = format_metadata or _default_format_metadata
    tool_tiers = _compute_tool_tiers(messages)
    _oh_chars = (
        0
        if context_compress_ignore_system_overhead()
        else max(0, int(primary_system_l1_chars)) + max(0, int(tools_schema_l1_chars))
    )

    def _regime_b_overrides(t_start: int, inj_chars: int) -> Optional[Dict[int, int]]:
        ov = _latest_user_regime_b_override(
            messages, t_start, len(messages), fmt,
            tool_tiers=tool_tiers, inj_chars=inj_chars, overhead_chars=_oh_chars,
        )
        return {ov[0]: ov[1]} if ov is not None else None

    active = _get_active_summary(conversation)
    if not active:
        return expand_canonical_to_llm_messages(
            messages, format_metadata=format_metadata, tool_tiers=tool_tiers,
            user_trim_overrides=_regime_b_overrides(0, 0),
        )

    end_exc = active.get("covers_exclusive_end")
    summary_text = (active.get("summary_text") or "").strip()
    if not isinstance(end_exc, int) or end_exc < 0 or not summary_text:
        return expand_canonical_to_llm_messages(
            messages, format_metadata=format_metadata, tool_tiers=tool_tiers,
            user_trim_overrides=_regime_b_overrides(0, 0),
        )
    if end_exc > len(messages):
        return expand_canonical_to_llm_messages(
            messages, format_metadata=format_metadata, tool_tiers=tool_tiers,
            user_trim_overrides=_regime_b_overrides(0, 0),
        )

    tail_start = _adjust_tail_start_for_tool_protocol(messages, end_exc)
    tail = expand_canonical_to_llm_messages(
        messages,
        start_idx=tail_start,
        format_metadata=format_metadata,
        tool_tiers=tool_tiers,
        user_trim_overrides=_regime_b_overrides(
            tail_start, len(SUMMARY_SYSTEM_TAG + summary_text)
        ),
    )
    prefix_msgs: List[Dict[str, Any]] = [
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
