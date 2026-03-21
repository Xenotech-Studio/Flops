"""
对话 token 用量解析与本地参考价估算（MODEL_PRICE_REFERENCE：$/百万 tokens）。

供应商（OpenRouter / MiniMax / 阿里云 DashScope / BoundlessAI 等）若返回 OpenAI 兼容的
usage 或 input/output_tokens，均可汇总；未返回用量的步骤跳过，不估算该步费用。
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Dict, Optional

# 单次 HTTP 聊天请求内：供工具内 litellm 调用把用量记入同一会话的 ConversationUsageTracker
_conversation_usage_tracker_ctx: ContextVar[Optional["ConversationUsageTracker"]] = ContextVar(
    "conversation_usage_tracker",
    default=None,
)


def set_conversation_usage_tracker(tracker: Optional["ConversationUsageTracker"]):
    """返回 token，须在 finally 中 reset_conversation_usage_tracker(token)。"""
    return _conversation_usage_tracker_ctx.set(tracker)


def reset_conversation_usage_tracker(token) -> None:
    _conversation_usage_tracker_ctx.reset(token)


def get_conversation_usage_tracker() -> Optional["ConversationUsageTracker"]:
    return _conversation_usage_tracker_ctx.get()


def report_llm_usage(logical_model_id: str, usage: Optional[dict]) -> None:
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


def estimate_reference_cost_usd(
    model_price_reference: dict,
    logical_model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """按本地 MODEL_PRICE_REFERENCE 估算美元成本（input/output 为 $/百万 tokens）。"""
    ref = model_price_reference.get(logical_model_id)
    if ref == 0:
        return 0.0
    if not isinstance(ref, dict):
        return 0.0
    inp = float(ref.get("input", 0))
    out = float(ref.get("output", 0))
    return (max(0, prompt_tokens) * inp + max(0, completion_tokens) * out) / 1_000_000.0


def merge_usage_stats(
    existing: Optional[dict],
    request_delta: Optional[dict],
    model_price_reference: dict,
) -> dict:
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
        for mid, m in (part.get("by_model") or {}).items():
            if not isinstance(m, dict):
                continue
            bm = out["by_model"].setdefault(
                mid,
                {"prompt_tokens": 0, "completion_tokens": 0},
            )
            bm["prompt_tokens"] += int(m.get("prompt_tokens") or 0)
            bm["completion_tokens"] += int(m.get("completion_tokens") or 0)
    # 重算每模型与总价（避免重复累计 estimated）
    total_cost = 0.0
    for mid, bm in out["by_model"].items():
        pt = int(bm.get("prompt_tokens") or 0)
        ct = int(bm.get("completion_tokens") or 0)
        cost = estimate_reference_cost_usd(model_price_reference, mid, pt, ct)
        bm["estimated_cost_usd"] = round(cost, 8)
        total_cost += cost
    out["estimated_cost_usd"] = round(total_cost, 8)
    return out


def stream_extra_kwargs_for_usage(logical_model_id: str) -> dict:
    """
    传给 litellm.completion(stream=True) 的额外参数，尽量让流式响应带上 usage。
    OpenAI 兼容栈（OpenRouter、Boundless 走 openai/ + 自定义 base）通常支持 stream_options。
    其它供应商若忽略未知字段，由 LiteLLM 处理；若报错可再收窄。
    """
    mid = (logical_model_id or "").strip()
    if (
        mid.startswith("openrouter/")
        or mid.startswith("boundlessai/")
        or mid.startswith("dashscope/")
        or mid.startswith("minimax/")
    ):
        # OpenAI 兼容流式：末包（或独立 usage chunk）带上 usage。
        # 若不传，主对话步常为 None，仅工具内 report_llm_usage 的「小模型」有计数，by_model 会偏成 turbo 等辅模型。
        return {"stream_options": {"include_usage": True}}
    return {}


class ConversationUsageTracker:
    """单次 HTTP 对话请求内：按逻辑模型 id 累计各步 LLM usage。"""

    def __init__(self, model_price_reference: dict):
        self._ref = model_price_reference
        self._totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self._by_model: Dict[str, Dict[str, int]] = {}

    def add_step(self, logical_model_id: str, usage: Optional[dict]) -> None:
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

    def to_dict(self) -> dict:
        """与 merge_usage_stats 的 request_delta 形状一致。"""
        if not self._totals["prompt_tokens"] and not self._totals["completion_tokens"]:
            return {}
        out = {
            "prompt_tokens": self._totals["prompt_tokens"],
            "completion_tokens": self._totals["completion_tokens"],
            "total_tokens": self._totals["total_tokens"],
            "by_model": dict(self._by_model),
        }
        total_cost = 0.0
        for mid, bm in out["by_model"].items():
            cost = estimate_reference_cost_usd(
                self._ref,
                mid,
                int(bm.get("prompt_tokens") or 0),
                int(bm.get("completion_tokens") or 0),
            )
            bm["estimated_cost_usd"] = round(cost, 8)
            total_cost += cost
        out["estimated_cost_usd"] = round(total_cost, 8)
        return out


__all__ = [
    "ConversationUsageTracker",
    "estimate_reference_cost_usd",
    "get_conversation_usage_tracker",
    "merge_usage_stats",
    "parse_usage_from_chunk_or_response",
    "report_llm_usage",
    "reset_conversation_usage_tracker",
    "set_conversation_usage_tracker",
    "stream_extra_kwargs_for_usage",
]
