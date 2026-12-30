"""
对话 token 用量解析与本地参考价估算（MODEL_PRICE_REFERENCE：$/百万 tokens）。

供应商（OpenRouter / MiniMax / 阿里云 DashScope / BoundlessAI 等）若返回 OpenAI 兼容的
usage 或 input/output_tokens，均可汇总；未返回用量的步骤跳过，不估算该步费用。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Dict, Mapping, Optional, Tuple, cast

# 单次 HTTP 聊天请求内：供工具内 litellm 调用把用量记入同一会话的 ConversationUsageTracker
_conversation_usage_tracker_ctx: ContextVar[Optional["ConversationUsageTracker"]] = ContextVar(
    "conversation_usage_tracker",
    default=None,
)


def set_conversation_usage_tracker(tracker: Optional["ConversationUsageTracker"]):
    """返回 token，须在 finally 中 reset_conversation_usage_tracker(token)。"""
    return _conversation_usage_tracker_ctx.set(tracker)


def reset_conversation_usage_tracker(token: Token[Optional["ConversationUsageTracker"]]) -> None:
    _conversation_usage_tracker_ctx.reset(token)


def get_conversation_usage_tracker() -> Optional["ConversationUsageTracker"]:
    return _conversation_usage_tracker_ctx.get()


def report_llm_usage(logical_model_id: str, usage: Optional[Dict[str, Any]]) -> None:
    """
    工具内辅助 LLM（读页/搜索筛选等）将一步用量记入当前请求的 usage tracker。
    logical_model_id 为 MODEL_PRICE_REFERENCE 键（与主对话 add_step 一致）。
    """
    mid = (logical_model_id or "").strip()
    if not mid:
        return
    t = get_conversation_usage_tracker()
    if t is None:
        return
    t.add_step(mid, usage)


def _coerce_int(x: Any) -> int:
    try:
        if x is None:
            return 0
        return int(x)
    except (TypeError, ValueError):
        return 0


def _normalize_usage_object(usage: Any) -> Optional[Dict[str, int]]:
    """将任意 usage 对象规范为 prompt_tokens / completion_tokens / total_tokens。"""
    if usage is None:
        return None
    if isinstance(usage, dict):
        usage = cast(Dict[str, Any], usage)
        pt = _coerce_int(usage.get("prompt_tokens"))
        ct = _coerce_int(usage.get("completion_tokens"))
        tt = _coerce_int(usage.get("total_tokens"))
        if pt == 0 and ct == 0:
            pt = _coerce_int(usage.get("input_tokens"))
            ct = _coerce_int(usage.get("output_tokens"))
    else:
        pt = _coerce_int(getattr(usage, "prompt_tokens", None))
        ct = _coerce_int(getattr(usage, "completion_tokens", None))
        tt = _coerce_int(getattr(usage, "total_tokens", None))
        if pt == 0 and ct == 0:
            pt = _coerce_int(getattr(usage, "input_tokens", None))
            ct = _coerce_int(getattr(usage, "output_tokens", None))
    if tt == 0 and (pt or ct):
        tt = pt + ct
    if pt == 0 and ct == 0 and tt == 0:
        return None
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}


def parse_usage_mapping(usage: Any) -> Optional[Dict[str, int]]:
    """已经取到手的 usage（mapping / 供应商对象）→ 三元 token 计数。

    流式路径用它：四型 ``FinishStreamChunk.usage`` 已经是 mapping，不必再过一遍
    ``parse_usage_from_chunk_or_response`` 的 chunk 寻址。
    """
    return _normalize_usage_object(usage)


def parse_usage_from_chunk_or_response(obj: Any) -> Optional[Dict[str, int]]:
    """
    从流式 chunk、或非流式 completion 响应上解析 usage。
    LiteLLM / OpenAI 兼容：chunk.usage 或 response.usage。
    少数路由会把 usage 挂在 choices[0] 上，一并尝试。
    """
    if obj is None:
        return None
    u = getattr(obj, "usage", None)
    if u is not None:
        parsed = _normalize_usage_object(u)
        if parsed:
            return parsed
    if isinstance(obj, dict):
        obj = cast(Dict[str, Any], obj)
        if obj.get("usage") is not None:
            parsed = _normalize_usage_object(obj.get("usage"))
            if parsed:
                return parsed
    ch = getattr(obj, "choices", None)
    if ch:
        try:
            c0 = ch[0]
        except (IndexError, TypeError):
            c0 = None
        if c0 is not None:
            u2 = getattr(c0, "usage", None)
            if u2 is not None:
                parsed = _normalize_usage_object(u2)
                if parsed:
                    return parsed
    return None


def _reported_token_count(value: Any) -> Optional[int]:
    """Only a reported nonnegative integer is a count; missing/invalid is unknown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value >= 0 and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdecimal():
        return int(value.strip())
    return None


def extract_context_cache_stats_from_usage(usage: Any) -> Dict[str, Any]:
    """
    从供应商返回的 usage 中提取与 Prompt/上下文缓存相关的字段。
    百炼 DashScope（OpenAI 兼容）：usage.prompt_tokens_details.cached_tokens、
    cache_creation_input_tokens。其它供应商若返回同类结构也会被记录。
    """
    result: Dict[str, Any] = {
        "cached_tokens": None,
        "cache_creation_input_tokens": None,
        "prompt_tokens_details": None,
        "usage_present": usage is not None,
    }
    if usage is None:
        return result

    ptd: Any = None
    udict: Optional[Dict[str, Any]] = None
    if isinstance(usage, dict):
        udict = cast(Dict[str, Any], usage)
        ptd = udict.get("prompt_tokens_details")
        if ptd is None:
            ptd = udict.get("input_tokens_details")
    elif hasattr(usage, "model_dump"):
        try:
            dumped: Any = usage.model_dump()
            udict = dumped
            ptd = dumped.get("prompt_tokens_details") if dumped else None
            if ptd is None and dumped:
                ptd = dumped.get("input_tokens_details")
        except Exception:
            ptd = getattr(usage, "prompt_tokens_details", None)
    else:
        ptd = getattr(usage, "prompt_tokens_details", None)

    if ptd is None:
        ptd = getattr(cast(Any, usage), "input_tokens_details", None)

    details_dict: Optional[Dict[str, Any]] = None
    if isinstance(ptd, dict):
        details_dict = dict(cast(Dict[str, Any], ptd))
    elif ptd is not None and hasattr(ptd, "model_dump"):
        try:
            details_dict = dict(ptd.model_dump())
        except Exception:
            details_dict = None
    if details_dict is None and ptd is not None:
        ptd_obj = cast(Any, ptd)
        details_dict = {}
        for key in ("cached_tokens", "cache_creation_input_tokens", "cache_write_tokens"):
            if hasattr(ptd_obj, key):
                details_dict[key] = getattr(ptd_obj, key, None)

    if details_dict:
        result["prompt_tokens_details"] = details_dict
        result["cached_tokens"] = _reported_token_count(details_dict.get("cached_tokens"))
        result["cache_creation_input_tokens"] = _reported_token_count(
            details_dict.get("cache_creation_input_tokens")
        )
        if result["cache_creation_input_tokens"] is None:
            result["cache_creation_input_tokens"] = _reported_token_count(details_dict.get("cache_write_tokens"))

    # Explicit zero has priority too; an absent metric may use a provider alias.
    for key in ("cache_read_input_tokens", "prompt_cache_hit_tokens"):
        if result["cached_tokens"] is None:
            value = udict.get(key) if udict is not None else getattr(cast(Any, usage), key, None)
            result["cached_tokens"] = _reported_token_count(value)
    if result["cache_creation_input_tokens"] is None:
        value = udict.get("cache_creation_input_tokens") if udict is not None else getattr(cast(Any, usage), "cache_creation_input_tokens", None)
        result["cache_creation_input_tokens"] = _reported_token_count(value)

    return result


def context_cache_effect_label(cache_stats: Mapping[str, Any], explicit_cache_attempted: bool) -> str:
    """
    人类可读：本步缓存语义（依赖供应商是否返回 prompt_tokens_details）。
    """
    if not cache_stats.get("usage_present"):
        return "usage_not_returned_in_stream"
    hit = _coerce_int(cache_stats.get("cached_tokens"))
    created = _coerce_int(cache_stats.get("cache_creation_input_tokens"))
    if hit > 0:
        return "hit_cached_prefix"
    if created > 0:
        return "created_cache_block"
    if explicit_cache_attempted:
        return "explicit_markers_sent_no_cache_metrics_or_miss"
    return "no_explicit_attempt"


def build_llm_call_meta(
    model: Optional[str],
    usage: Optional[Mapping[str, Any]],
    cache_stats: Optional[Mapping[str, Any]] = None,
    finish_reason: Optional[str] = None,
    step: Optional[int] = None,
    duration_s: Optional[float] = None,
    request_params: Optional[Mapping[str, Any]] = None,
    time_to_first_token_ms: Optional[int] = None,
    thinking_time_ms: Optional[int] = None,
    text_generation_ms: Optional[int] = None,
    context_token_estimate: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """单次 LLM 调用（agent loop 里的一步）的精简元信息。

    体积很小（~10 个标量，JSON < 200B），每条 assistant 消息都记一份，挂到
    ``msg['metadata']['llm']``，供前端「消息详情」弹窗展示本条消息用了哪个模型、
    这次调用消耗多少 token、cache 命中率等。没有 usage 也返回（至少带 model /
    step / finish_reason），保证前端渲染口径统一。

    ``cached_tokens`` 缺失时为 None；仅已报告的缓存数可计算 ``cache_hit_rate``。
    分母为本次 prompt_tokens（prompt=0 时省略），旧消息不回写。
    ``step`` 传人类可读的 1-based 序号。``duration_s`` 为本步墙钟秒，落库成 duration_ms。
    """
    u = dict(usage or {})
    cs = dict(cache_stats or {})
    pt = _coerce_int(u.get("prompt_tokens"))
    ct = _coerce_int(u.get("completion_tokens"))
    tt = _coerce_int(u.get("total_tokens")) or (pt + ct)
    cached = _reported_token_count(cs.get("cached_tokens"))
    cache_created = _reported_token_count(cs.get("cache_creation_input_tokens"))
    meta: Dict[str, Any] = {
        "model": ((model or "").strip() or None),
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": tt,
        "cached_tokens": cached,
        "cache_creation_input_tokens": cache_created,
    }
    # Preserve only published numeric write-lifetime fields, never arbitrary usage metadata.
    details = cs.get("prompt_tokens_details")
    if isinstance(details, dict):
        write_details = cast(Dict[str, Any], details).get("cache_write_tokens_details")
        if isinstance(write_details, dict):
            safe_writes = {key: count for key, value in cast(Dict[str, Any], write_details).items()
                           if key in ("ttl_30m_tokens", "ttl_12h_tokens")
                           and (count := _reported_token_count(value)) is not None}
            if safe_writes:
                meta["cache_write_tokens_details"] = safe_writes
    if step is not None:
        try:
            meta["step"] = int(step)
        except (TypeError, ValueError):
            pass
    if pt > 0 and cached is not None:
        meta["cache_hit_rate"] = round(cached / pt, 4)
    if finish_reason:
        meta["finish_reason"] = str(finish_reason)
    if duration_s is not None:
        try:
            meta["duration_ms"] = int(round(float(duration_s) * 1000))
        except (TypeError, ValueError):
            pass
    if time_to_first_token_ms is not None:
        try:
            meta["time_to_first_token_ms"] = int(time_to_first_token_ms)
        except (TypeError, ValueError):
            pass
    # thinking 耗时：None 表示无 thinking 阶段，不写入 → 前端不显示这一项
    if thinking_time_ms is not None:
        try:
            meta["thinking_time_ms"] = int(thinking_time_ms)
        except (TypeError, ValueError):
            pass
    if text_generation_ms is not None:
        try:
            meta["text_generation_ms"] = int(text_generation_ms)
        except (TypeError, ValueError):
            pass
    # 请求参数（白名单过滤，不落 messages/api_key 等敏感字段）
    rp = dict(request_params or {})
    if rp.get("api_base"):
        meta["api_base"] = str(rp["api_base"])
    if rp.get("temperature") is not None:
        meta["temperature"] = rp["temperature"]
    if rp.get("max_tokens") is not None:
        meta["max_tokens"] = rp["max_tokens"]
    if rp.get("thinking"):
        meta["thinking"] = rp["thinking"]
    if rp.get("tools_count") is not None:
        meta["tools_count"] = rp["tools_count"]
    if rp.get("context_emergency_trimmed_fields") is not None:
        try:
            meta["context_emergency_trimmed_fields"] = max(
                0, int(rp["context_emergency_trimmed_fields"])
            )
        except (TypeError, ValueError):
            pass
    if rp.get("extra_headers") is not None:
        meta["extra_headers"] = bool(rp["extra_headers"])
    if isinstance(context_token_estimate, Mapping):
        # 仅接收调用方已归一化的纯数字 ledger；不在 metering 层接触 messages/tools 原文。
        meta["context_token_estimate_v1"] = dict(context_token_estimate)
    return meta


def extract_context_cache_stats_from_stream_chunk(chunk: Any) -> Dict[str, Any]:
    u = getattr(chunk, "usage", None)
    if u is None and isinstance(chunk, dict):
        u = cast(Dict[str, Any], chunk).get("usage")
    return extract_context_cache_stats_from_usage(u)


def has_known_price(model_price_reference: Dict[str, Any], logical_model_id: str) -> bool:
    """该模型在本地价表（或本地穿透 flops/ 免费约定）中是否具备已知参考价。
    未收录价目的第三方模型返回 False，避免在用量统计与前端详情中被误标为「免费」。"""
    from agent.llm_system.model_identity import market_id_of

    if logical_model_id in model_price_reference:
        ref = model_price_reference[logical_model_id]
        return ref == 0 or isinstance(ref, dict)
    market = market_id_of(logical_model_id)
    if market in model_price_reference:
        ref = model_price_reference[market]
        return ref == 0 or isinstance(ref, dict)
    if market.startswith(("flops/", "flopslocal/")):
        return True
    return False


def estimate_reference_cost_usd(
    model_price_reference: Dict[str, Any],
    logical_model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """按本地 MODEL_PRICE_REFERENCE 估算美元成本（input/output 为 $/百万 tokens）。
    价表以 market_id 为键，先剥 owner（``<user>:`` / ``flops_official:``）再查。"""
    from agent.llm_system.model_identity import market_id_of

    ref = model_price_reference.get(logical_model_id)
    if ref is None:
        ref = model_price_reference.get(market_id_of(logical_model_id))
    if ref == 0:
        return 0.0
    if not isinstance(ref, dict):
        return 0.0
    ref = cast(Dict[str, Any], ref)
    inp = float(ref.get("input", 0))
    out = float(ref.get("output", 0))
    return (max(0, prompt_tokens) * inp + max(0, completion_tokens) * out) / 1_000_000.0


def merge_usage_stats(
    existing: Optional[Dict[str, Any]],
    request_delta: Optional[Dict[str, Any]],
    model_price_reference: Dict[str, Any],
) -> Dict[str, Any]:
    """
    合并历史 usage_stats 与本次请求增量（含 by_model），并按参考价重算 estimated_cost_usd。
    """
    out: Dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "by_model": {},
    }
    for part in (existing, request_delta):
        if not part:
            continue
        out["prompt_tokens"] += int(part.get("prompt_tokens") or 0)
        out["completion_tokens"] += int(part.get("completion_tokens") or 0)
        out["total_tokens"] += int(part.get("total_tokens") or 0)
        for mid, m in cast(Dict[str, Any], part.get("by_model") or {}).items():
            if not isinstance(m, dict):
                continue
            m = cast(Dict[str, Any], m)
            bm = out["by_model"].setdefault(
                mid,
                {"prompt_tokens": 0, "completion_tokens": 0},
            )
            bm["prompt_tokens"] += int(m.get("prompt_tokens") or 0)
            bm["completion_tokens"] += int(m.get("completion_tokens") or 0)
    # 重算每模型与总价（避免重复累计 estimated）；区分已知免费(0.0)与未收录价目(None + price_unknown)
    total_cost = 0.0
    known_models = 0
    unknown_models = 0
    for mid, bm in out["by_model"].items():
        pt = int(bm.get("prompt_tokens") or 0)
        ct = int(bm.get("completion_tokens") or 0)
        if has_known_price(model_price_reference, mid):
            cost = estimate_reference_cost_usd(model_price_reference, mid, pt, ct)
            bm["estimated_cost_usd"] = round(cost, 8)
            bm.pop("price_unknown", None)
            total_cost += cost
            known_models += 1
        else:
            bm["estimated_cost_usd"] = None
            bm["price_unknown"] = True
            unknown_models += 1
    if unknown_models > 0 and known_models == 0:
        out["estimated_cost_usd"] = None
        out["price_unknown"] = True
    else:
        out["estimated_cost_usd"] = round(total_cost, 8)
        if unknown_models > 0:
            out["price_unknown"] = True
    return out


def stream_extra_kwargs_for_usage(logical_model_id: str) -> Dict[str, Any]:
    """
    传给 litellm.completion(stream=True) 的额外参数，尽量让流式响应带上 usage。

    默认对所有模型传 stream_options.include_usage=True（OpenAI 标准参数，主流供应商全部支持；
    litellm 对 native Anthropic 等自行处理该参数）。历史上这里曾是"已确认兼容白名单"，但每接
    新供应商就要手动加一行，漏加 = 流式静默丢 usage（token/cache 统计全空），故翻转为默认全开。
    已知不兼容的供应商加进 _STREAM_USAGE_EXCLUDED_MARKET_PREFIXES（当前为空；若某网关对未知
    参数报 400，把它的 market 前缀加进去即可）。
    """
    from agent.llm_system.model_identity import market_id_of

    mid = market_id_of((logical_model_id or "").strip())
    if any(mid.startswith(p) for p in _STREAM_USAGE_EXCLUDED_MARKET_PREFIXES):
        return {}
    return {"stream_options": {"include_usage": True}}


# 已知不支持 stream_options.include_usage 的供应商前缀（market_id，剥 owner 后）。
# 原则：默认全开；仅当某供应商对未知参数显式报错（非忽略）时才加进来。
_STREAM_USAGE_EXCLUDED_MARKET_PREFIXES: Tuple[str, ...] = ()


class ConversationUsageTracker:
    """单次 HTTP 对话请求内：按逻辑模型 id 累计各步 LLM usage。"""

    def __init__(self, model_price_reference: Dict[str, Any]):
        self._ref = model_price_reference
        self._totals: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self._by_model: Dict[str, Dict[str, int]] = {}

    def add_step(self, logical_model_id: str, usage: Optional[Dict[str, Any]]) -> None:
        if not usage:
            return
        mid = (logical_model_id or "").strip() or "unknown"
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        tt = int(usage.get("total_tokens") or 0)
        if tt == 0 and (pt or ct):
            tt = pt + ct
        if pt == 0 and ct == 0 and tt == 0:
            return
        self._totals["prompt_tokens"] += pt
        self._totals["completion_tokens"] += ct
        self._totals["total_tokens"] += tt
        bm = self._by_model.setdefault(mid, {"prompt_tokens": 0, "completion_tokens": 0})
        bm["prompt_tokens"] += pt
        bm["completion_tokens"] += ct

    def to_dict(self) -> Dict[str, Any]:
        """与 merge_usage_stats 的 request_delta 形状一致。"""
        if not self._totals["prompt_tokens"] and not self._totals["completion_tokens"]:
            return {}
        out: Dict[str, Any] = {
            "prompt_tokens": self._totals["prompt_tokens"],
            "completion_tokens": self._totals["completion_tokens"],
            "total_tokens": self._totals["total_tokens"],
            # 逐个内层字典拷贝，避免下面写 estimated_cost_usd 时污染 self._by_model 的原始计数对象
            "by_model": {mid: dict(bm) for mid, bm in self._by_model.items()},
        }
        total_cost = 0.0
        known_models = 0
        unknown_models = 0
        for mid, bm in out["by_model"].items():
            if has_known_price(self._ref, mid):
                cost = estimate_reference_cost_usd(
                    self._ref,
                    mid,
                    int(bm.get("prompt_tokens") or 0),
                    int(bm.get("completion_tokens") or 0),
                )
                bm["estimated_cost_usd"] = round(cost, 8)
                total_cost += cost
                known_models += 1
            else:
                bm["estimated_cost_usd"] = None
                bm["price_unknown"] = True
                unknown_models += 1
        if unknown_models > 0 and known_models == 0:
            out["estimated_cost_usd"] = None
            out["price_unknown"] = True
        else:
            out["estimated_cost_usd"] = round(total_cost, 8)
            if unknown_models > 0:
                out["price_unknown"] = True
        return out


__all__ = [
    "ConversationUsageTracker",
    "context_cache_effect_label",
    "estimate_reference_cost_usd",
    "extract_context_cache_stats_from_stream_chunk",
    "extract_context_cache_stats_from_usage",
    "get_conversation_usage_tracker",
    "has_known_price",
    "merge_usage_stats",
    "parse_usage_from_chunk_or_response",
    "parse_usage_mapping",
    "report_llm_usage",
    "reset_conversation_usage_tracker",
    "set_conversation_usage_tracker",
    "stream_extra_kwargs_for_usage",
]
