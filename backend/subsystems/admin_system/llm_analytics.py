"""Privacy-preserving aggregate view of persisted LLM call metadata.

The source records live in Redis ``message:*`` blobs.  This module deliberately
only retains numeric aggregates: no message text, identifiers, or conversation
metadata leaves the scanner.  A process-local TTL cache prevents an admin page
refresh from repeatedly SCANing the user database.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, DefaultDict, Dict, Iterable, List, Mapping, Optional, Tuple, cast


_CACHE_TTL_SECONDS = 300
_SCAN_COUNT = 2_000
_MGET_BATCH = 500
_LOCAL_TZ = timezone(timedelta(hours=8))
_LAYER_PATHS: Tuple[Tuple[str, str], ...] = (
    ("system", "soul"), ("system", "memory"), ("system", "platform"),
    ("system", "runtime"), ("system", "skills"),
    ("root", "tools_schema"),
    ("history", "user"), ("history", "assistant_text"),
    ("history", "assistant_reasoning"), ("history", "tool_calls"),
    ("history", "tool_results"), ("history", "summary"), ("history", "images"),
    ("root", "wire_overhead_estimate"),
)
_cache_lock = threading.Lock()
_cache: Dict[Tuple[int, str], Tuple[float, Dict[str, Any]]] = {}


def _number(value: Any) -> Optional[float]:
    try:
        answer = float(value)
    except (TypeError, ValueError):
        return None
    return answer if math.isfinite(answer) else None


def _percentile(values: Iterable[float], fraction: float) -> Optional[float]:
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))]


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


def _message_timestamp(message: Dict[str, Any]) -> Optional[float]:
    """Read the legacy message timestamp without relying on message content."""
    for key in ("created_at", "timestamp", "updated_at"):
        value = message.get(key)
        numeric = _number(value)
        if numeric is not None and numeric > 1_000_000_000:
            return numeric
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
    return None


def _market_model(model: Any) -> str:
    value = str(model or "unknown")
    # metadata keeps owner-qualified ids (``steven:provider/model``); those are
    # useful for routing but obscure model comparison, so group the catalog id.
    return value.split(":", 1)[-1] if ":" in value else value


def _family(model: str) -> str:
    lowered = model.lower()
    if "deepseek" in lowered:
        return "DeepSeek"
    if "glm" in lowered or "zhipu" in lowered:
        return "GLM"
    return "其他"


def _layer_value(estimate: Dict[str, Any], group: str, name: str) -> float:
    source: Mapping[str, Any] = estimate if group == "root" else cast(
        Mapping[str, Any], estimate.get(group) if isinstance(estimate.get(group), dict) else {}
    )
    return _number(source.get(name)) or 0.0


def _new_model_row() -> Dict[str, Any]:
    return {
        "requests": 0, "telemetry_requests": 0, "prompt": 0.0, "cached": 0.0,
        "ttft": cast(List[float], []), "relative_errors": cast(List[float], []),
        "residuals": cast(List[float], []),
    }


def _aggregate(redis_client: Any, days: int, model_filter: str) -> Dict[str, Any]:
    now = datetime.now(_LOCAL_TZ)
    start = now - timedelta(days=days)
    start_ts = start.timestamp()
    all_llm = 0
    in_range_llm = 0
    telemetry_count = 0
    prompt_total = 0.0
    cached_total = 0.0
    ttft_values: List[float] = []
    residuals: List[float] = []
    relative_errors: List[float] = []
    layer_totals: DefaultDict[str, float] = defaultdict(float)
    daily: DefaultDict[str, DefaultDict[str, float]] = defaultdict(lambda: defaultdict(float))
    model_rows: DefaultDict[str, Dict[str, Any]] = defaultdict(_new_model_row)

    cursor: Any = 0
    while True:
        cursor, keys = redis_client.scan(cursor=cursor, match="message:*", count=_SCAN_COUNT)
        for offset in range(0, len(keys), _MGET_BATCH):
            for raw in redis_client.mget(keys[offset:offset + _MGET_BATCH]):
                if not raw:
                    continue
                try:
                    decoded = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(decoded, dict):
                    continue
                record = cast(Dict[str, Any], decoded)
                metadata_raw = record.get("metadata")
                if not isinstance(metadata_raw, dict):
                    continue
                metadata = cast(Dict[str, Any], metadata_raw)
                llm_raw = metadata.get("llm")
                if not isinstance(llm_raw, dict):
                    continue
                llm = cast(Dict[str, Any], llm_raw)
                all_llm += 1
                timestamp = _message_timestamp(record)
                if timestamp is None or timestamp < start_ts:
                    continue
                model = _market_model(llm.get("model"))
                if model_filter and model != model_filter:
                    continue
                in_range_llm += 1
                day = datetime.fromtimestamp(timestamp, _LOCAL_TZ).strftime("%Y-%m-%d")
                row = model_rows[model]
                row["requests"] += 1
                daily[day]["requests"] += 1
                prompt = _number(llm.get("prompt_tokens")) or 0.0
                cached = _number(llm.get("cached_tokens")) or 0.0
                prompt_total += prompt
                cached_total += cached
                row["prompt"] += prompt
                row["cached"] += cached
                daily[day]["prompt_tokens"] += prompt
                daily[day]["cached_tokens"] += cached
                ttft = _number(llm.get("time_to_first_token_ms"))
                if ttft is not None:
                    ttft_values.append(ttft)
                    row["ttft"].append(ttft)
                    daily[day]["ttft_sum"] += ttft
                    daily[day]["ttft_count"] += 1

                estimate_raw = llm.get("context_token_estimate_v1")
                if not isinstance(estimate_raw, dict):
                    continue
                estimate = cast(Dict[str, Any], estimate_raw)
                telemetry_count += 1
                row["telemetry_requests"] += 1
                daily[day]["telemetry_requests"] += 1
                for group, name in _LAYER_PATHS:
                    layer_totals[f"{group}.{name}"] += _layer_value(estimate, group, name)
                total = _number(estimate.get("estimate_total"))
                if prompt > 0 and total is not None:
                    residual = prompt - total
                    relative = (total - prompt) / prompt
                    residuals.append(residual)
                    relative_errors.append(relative)
                    row["residuals"].append(residual)
                    row["relative_errors"].append(relative)
                    daily[day]["residual_sum"] += residual
                    daily[day]["residual_count"] += 1
        if cursor == 0 or cursor == "0":
            break

    budget_total = sum(layer_totals.values())
    budget: List[Dict[str, Any]] = []
    for group, name in _LAYER_PATHS:
        key = f"{group}.{name}"
        value = layer_totals[key]
        budget.append({
            "key": key, "group": "wire_overhead" if group == "root" and name == "wire_overhead_estimate" else group,
            "name": name, "tokens": round(value),
            "share": _round(value / budget_total if budget_total else 0.0, 5),
        })

    dates = [(start + timedelta(days=index)).strftime("%Y-%m-%d") for index in range(days + 1)]
    trends: List[Dict[str, Any]] = []
    for day in dates:
        item = daily[day]
        trends.append({
            "date": day,
            "requests": int(item["requests"]),
            "prompt_tokens": round(item["prompt_tokens"]),
            "cache_hit_rate": _round(item["cached_tokens"] / item["prompt_tokens"] if item["prompt_tokens"] else 0.0, 5),
            "avg_ttft_ms": _round(item["ttft_sum"] / item["ttft_count"] if item["ttft_count"] else None),
            "avg_provider_minus_estimate": _round(item["residual_sum"] / item["residual_count"] if item["residual_count"] else None),
        })
    models: List[Dict[str, Any]] = []
    for model, row in model_rows.items():
        requests = row["requests"]
        models.append({
            "model": model, "family": _family(model), "requests": requests,
            "telemetry_requests": row["telemetry_requests"],
            "avg_prompt_tokens": _round(row["prompt"] / requests if requests else 0),
            "cache_hit_rate": _round(row["cached"] / row["prompt"] if row["prompt"] else 0),
            "ttft_p50_ms": _round(_percentile(row["ttft"], .5)),
            "ttft_p90_ms": _round(_percentile(row["ttft"], .9)),
            "relative_error_p50": _round(_percentile(row["relative_errors"], .5), 5),
            "relative_error_p90": _round(_percentile(row["relative_errors"], .9), 5),
            "provider_minus_estimate_p50": _round(_percentile(row["residuals"], .5)),
        })
    # Sort by prompt volume (the most useful cost proxy), not by an identifier.
    models.sort(key=lambda item: (-item["avg_prompt_tokens"] * item["requests"], item["model"]))
    return {
        "range": {"days": days, "start": start.isoformat(), "end": now.isoformat(), "model": model_filter or None},
        "overview": {
            "requests": in_range_llm, "telemetry_requests": telemetry_count,
            "telemetry_coverage": _round(telemetry_count / in_range_llm if in_range_llm else 0.0, 5),
            "prompt_tokens": round(prompt_total), "cached_tokens": round(cached_total),
            "cache_hit_rate": _round(cached_total / prompt_total if prompt_total else 0.0, 5),
            "ttft_avg_ms": _round(sum(ttft_values) / len(ttft_values) if ttft_values else None),
            "ttft_p50_ms": _round(_percentile(ttft_values, .5)), "ttft_p90_ms": _round(_percentile(ttft_values, .9)),
        },
        "accuracy": {
            "samples": len(relative_errors),
            "provider_minus_estimate_mean": _round(sum(residuals) / len(residuals) if residuals else None),
            "provider_minus_estimate_p50": _round(_percentile(residuals, .5)),
            "provider_minus_estimate_p90": _round(_percentile(residuals, .9)),
            "relative_error_mean": _round(sum(relative_errors) / len(relative_errors) if relative_errors else None, 5),
            "relative_error_p50": _round(_percentile(relative_errors, .5), 5),
            "relative_error_p90": _round(_percentile(relative_errors, .9), 5),
        },
        "budget": budget, "trends": trends, "models": models,
        "scan": {"all_llm_records_seen": all_llm, "cache_ttl_seconds": _CACHE_TTL_SECONDS},
    }


def get_llm_analytics(redis_client: Any, days: int = 7, model_filter: str = "", force: bool = False) -> Dict[str, Any]:
    """Return a cached numeric snapshot.  Call this from a thread, not an ASGI loop."""
    days = max(1, min(int(days), 31))
    model_filter = str(model_filter or "").strip()
    key = (days, model_filter)
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and not force and now - cached[0] < _CACHE_TTL_SECONDS:
            answer = dict(cached[1])
            answer["cache"] = {"hit": True, "age_seconds": round(now - cached[0], 1)}
            return answer
        answer = _aggregate(redis_client, days, model_filter)
        _cache[key] = (now, answer)
    returned = dict(answer)
    returned["cache"] = {"hit": False, "age_seconds": 0}
    return returned
