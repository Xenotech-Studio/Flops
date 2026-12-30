"""Shared context budget and provenance; dynamic owner/node values never enter the static cache."""
from __future__ import annotations

from typing import Any, Dict, Literal, Optional, TypedDict
from typing_extensions import NotRequired

import litellm

from agent.llm_system.model_identity import market_id_of

try:
    import config as _flops_config
except ImportError:
    _flops_config = None

WindowSource = Literal["provider", "third_party_catalog", "node", "admin", "platform_query", "manual", "litellm", "default"]


class ContextWindowInfo(TypedDict):
    tokens: int
    source: WindowSource
    is_fallback: bool
    queried_at: NotRequired[int]


def window_info(tokens: int, source: WindowSource) -> ContextWindowInfo:
    return {"tokens": tokens, "source": source, "is_fallback": source in ("third_party_catalog", "platform_query", "manual", "litellm", "default")}


def default_context_window_info() -> ContextWindowInfo:
    value: Any = getattr(_flops_config, "FLOPS_RING_MODEL_MAX_INPUT_TOKENS_DEFAULT", 200_000)
    try:
        tokens = max(1, int(value))
    except (TypeError, ValueError):
        tokens = 200_000
    return window_info(tokens, "default")


# Cache the number and its provenance together; callers receive a copy.
MODEL_CONTEXT_CACHE: Dict[str, ContextWindowInfo] = {}


def model_context_window_info(
    model_id: Optional[str],
    *,
    runtime_params_map: Optional[Dict[str, Dict[str, Any]]] = None,
    platform_records_map: Optional[Dict[str, Optional[Dict[str, Any]]]] = None,
) -> ContextWindowInfo:
    """Admin → owner catalog / node → shared platform query → manual → LiteLLM → default.

    This is also the budget resolver. No credentials or request identity are stored here.
    """
    default = default_context_window_info()
    mid = (model_id or "").strip()
    if not mid:
        return default
    market = market_id_of(mid)
    if runtime_params_map is not None:
        raw_admin = (runtime_params_map.get(market) or {}).get("num_ctx")
        admin = raw_admin if isinstance(raw_admin, int) and not isinstance(raw_admin, bool) and raw_admin > 0 else None
    else:
        try:
            from agent.llm_system.model_runtime_params import get_model_num_ctx
            admin = get_model_num_ctx(mid)
        except Exception:
            admin = None
    if admin:
        return window_info(admin, "admin")
    cacheable = not market.startswith(("flops/", "siwc/", "codex/", "xingchiapi/"))
    try:
        from agent.llm_system.model_config import manual_context_window_info
        resolved = manual_context_window_info(mid, runtime_params_map=runtime_params_map)
    except Exception:
        resolved = None
    if resolved is not None and resolved["source"] in ("admin", "provider", "third_party_catalog", "node"):
        return resolved
    # Shared directory records are checked before the static cache, on every read.
    # They never substitute another owner's live catalog or grant model access.
    shared: Optional[ContextWindowInfo] = None
    if platform_records_map is not None:
        if market.startswith("siwc/"):
            if market in platform_records_map:
                rec = platform_records_map[market]
                if rec is not None:
                    shared = window_info(rec["tokens"], "platform_query")
                    shared["queried_at"] = rec["queried_at"]
            else:
                from agent.llm_system.platform_context_windows import get_platform_context_window
                shared = get_platform_context_window(mid)
    else:
        from agent.llm_system.platform_context_windows import get_platform_context_window
        shared = get_platform_context_window(mid)
    if shared is not None:
        return shared
    if cacheable and mid in MODEL_CONTEXT_CACHE:
        return MODEL_CONTEXT_CACHE[mid].copy()
    if resolved is None:
        candidates = [mid]
        try:
            from agent.llm_system.auxiliary_model import get_litellm_model_and_kwargs
            lm, _kwargs = get_litellm_model_and_kwargs(mid)
            if lm and lm not in candidates:
                candidates.append(lm)
        except Exception:
            pass
        resolved = default
        for candidate in candidates:
            try:
                info = litellm.get_model_info(candidate)
            except Exception:
                continue
            if not isinstance(info, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                continue
            value = info.get("max_input_tokens") or info.get("max_tokens")
            if isinstance(value, (int, float)) and value > 0:
                try:
                    tokens = int(value)
                except (ValueError, OverflowError):
                    continue
                if tokens > 0:
                    resolved = window_info(tokens, "litellm")
                    break
    if cacheable:
        MODEL_CONTEXT_CACHE[mid] = resolved.copy()
    return resolved
