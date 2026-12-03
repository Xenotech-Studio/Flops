"""Shared provider-directory windows, separate from the six tested capability branches.

Only an explicit admin directory refresh writes here. No completion client, request
credentials, account identity or static fallback values are persisted.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, cast

from infra import redis_clients
from agent.llm_system.context_window import ContextWindowInfo, window_info
from agent.llm_system.model_identity import market_id_of
from agent.llm_system import siwc_tokens

PLATFORM_CONTEXT_WINDOWS_HASH = "flops:model_context_queries"
CATALOG_BASIS = "siwc:GET /v1/models:context_window,max_input_tokens"


def _positive_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _parse_platform_context_record(market: str, raw: Any) -> Optional[Dict[str, Any]]:
    if not raw or not market.startswith("siwc/"):
        return None
    try:
        data: Any = json.loads(raw)
        if not isinstance(data, dict):
            return None
        record = cast(Dict[str, Any], data)
        tokens, queried_at = _positive_int(record.get("tokens")), _positive_int(record.get("queried_at"))
        if (record.get("market_id") != market or record.get("source") != "platform_query"
                or record.get("catalog_basis") != CATALOG_BASIS or not market.startswith("siwc/")
                or tokens is None or queried_at is None):
            return None
        return {"market_id": market, "tokens": tokens, "source": "platform_query",
                "is_fallback": True, "queried_at": queried_at, "catalog_basis": CATALOG_BASIS}
    except Exception:
        # An unavailable/corrupt shared record must preserve the original fallback chain.
        return None


def get_platform_context_record(model_id: str) -> Optional[Dict[str, Any]]:
    """Allowlisted public record, keyed by market/channel, never by credential owner."""
    market = market_id_of(model_id)
    client = redis_clients.redis_client_user
    if client is None or not market.startswith("siwc/"):
        return None
    try:
        raw = client.hget(PLATFORM_CONTEXT_WINDOWS_HASH, market)
    except Exception:
        # An unavailable/corrupt shared record must preserve the original fallback chain.
        return None
    return _parse_platform_context_record(market, raw)


def get_platform_context_records_batch(model_ids: Iterable[str]) -> Dict[str, Optional[Dict[str, Any]]]:
    """Batch-read allowlisted public SIWC platform context records via a single HMGET."""
    unique_siwc: List[str] = []
    seen: set[str] = set()
    for raw_id in model_ids:
        market = market_id_of(raw_id)
        if market.startswith("siwc/") and market not in seen:
            seen.add(market)
            unique_siwc.append(market)
    if not unique_siwc:
        return {}
    client = redis_clients.redis_client_user
    if client is None:
        return {market: None for market in unique_siwc}
    if hasattr(client, "hmget"):
        try:
            raws = client.hmget(PLATFORM_CONTEXT_WINDOWS_HASH, unique_siwc)
        except Exception:
            return {market: None for market in unique_siwc}
        if isinstance(raws, (list, tuple)) and len(raws) == len(unique_siwc):
            return {
                market: _parse_platform_context_record(market, raw)
                for market, raw in zip(unique_siwc, raws)
            }
    return {market: get_platform_context_record(market) for market in unique_siwc}


def get_platform_context_window(model_id: str) -> Optional[ContextWindowInfo]:
    record = get_platform_context_record(model_id)
    if record is None:
        return None
    info = window_info(record["tokens"], "platform_query")
    info["queried_at"] = record["queried_at"]
    return info


def refresh_platform_context_windows(user_id: str) -> Dict[str, Any]:
    """Refresh the authenticated admin's SIWC catalog using the existing serial token manager.

    Read one stored snapshot for both metadata and models_at, exactly as the user
    settings path does. A directory without a real window leaves old shared records intact.
    """
    client = redis_clients.redis_client_user
    if client is None:
        raise RuntimeError("Platform context storage unavailable")
    siwc_tokens.refresh_user_siwc_models(user_id)
    models = siwc_tokens.get_user_siwc_models(user_id)
    records: Dict[str, Dict[str, Any]] = {}
    missing: list[str] = []
    for model in models:
        market = siwc_tokens.SIWC_MARKET_PREFIX + str(model["slug"]).strip()
        info = siwc_tokens.input_window_info_from_catalog(model)
        queried_at = _positive_int(info.get("queried_at"))
        if info["source"] != "provider" or queried_at is None:
            missing.append(market)
            continue
        records[market] = {
            "market_id": market, "tokens": info["tokens"], "queried_at": queried_at,
            "source": "platform_query", "is_fallback": True, "catalog_basis": CATALOG_BASIS,
        }
    if records:
        client.hset(PLATFORM_CONTEXT_WINDOWS_HASH, mapping={
            market: json.dumps(record, ensure_ascii=False) for market, record in records.items()
        })
    return {"provider": "siwc", "status": "updated" if records else "no_window",
            "models": records, "updated_count": len(records), "missing_window_models": missing}
