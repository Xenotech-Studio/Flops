"""Privacy-preserving aggregate view of persisted LLM call metadata.

The source records live in Redis ``message:*`` blobs.  This module deliberately
only retains numeric aggregates: no message text, identifiers, or conversation
metadata leaves the scanner.  A process-local TTL cache prevents an admin page
refresh from repeatedly SCANing the user database.
"""

from __future__ import annotations

import json
import hashlib
import math
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable, DefaultDict, Dict, Iterable, List, Mapping, Optional, Tuple, cast

from infra.sqlite import get_conn
from infra.time_policy import DEFAULT_USER_TIME_ZONE, normalize_time_zone, parse_instant, zone_for


# Freshness is deliberately short, but the snapshot itself lives longer in
# Redis.  The latter is essential: this product runs uvicorn with --reload,
# so a process-local cache alone is lost whenever somebody edits Python.
_CACHE_TTL_SECONDS = 300
_PERSISTENT_CACHE_RETENTION_SECONDS = 24 * 60 * 60
_REFRESH_LOCK_TTL_SECONDS = 120
_PROGRESS_TTL_SECONDS = 180
_DONE_PROGRESS_TTL_SECONDS = 30
_PROGRESS_UPDATE_MIN_INTERVAL_SECONDS = 0.25
_SCAN_COUNT = 2_000
_MGET_BATCH = 500
_LAYER_PATHS: Tuple[Tuple[str, str], ...] = (
    ("system", "soul"), ("system", "memory"), ("system", "platform"),
    ("system", "runtime"), ("system", "skills"),
    ("root", "tools_schema"),
    ("history", "user"), ("history", "assistant_text"),
    ("history", "assistant_reasoning"), ("history", "tool_calls"),
    ("history", "tool_results"), ("history", "summary"), ("history", "images"),
    ("root", "wire_overhead_estimate"),
)
_SYSTEM_LAYER_KEYS: Tuple[Tuple[str, str], ...] = tuple(
    (name, f"{group}.{name}") for group, name in _LAYER_PATHS if group == "system"
)
_HISTORY_LAYER_KEYS: Tuple[Tuple[str, str], ...] = tuple(
    (name, f"{group}.{name}") for group, name in _LAYER_PATHS if group == "history"
)
_ROOT_LAYER_KEYS: Tuple[Tuple[str, str], ...] = tuple(
    (name, f"{group}.{name}") for group, name in _LAYER_PATHS if group == "root"
)
_ALL_LAYER_KEYS: Tuple[str, ...] = tuple(f"{group}.{name}" for group, name in _LAYER_PATHS)
_LEGACY_NAIVE_ZONE = zone_for(DEFAULT_USER_TIME_ZONE)
_JsonDict = Dict[str, Any]
_cache_lock = threading.Lock()
_cache: Dict[Tuple[int, str, str], Tuple[float, Dict[str, Any]]] = {}


def _persistent_cache_key(
    days: int,
    model_filter: str,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
) -> str:
    """A shared key without putting a potentially arbitrary query value in Redis."""
    model_digest = hashlib.sha256(model_filter.encode("utf-8")).hexdigest()[:16]
    normalized_zone = normalize_time_zone(time_zone)
    zone_digest = hashlib.sha256(normalized_zone.encode("utf-8")).hexdigest()[:12]
    # v3 isolates calendar-day rollups by viewer timezone. Old v1/v2 snapshots
    # cannot be reused because their day labels were fixed to UTC+08:00.
    return f"admin:llm_analytics:v3:{days}:{model_digest}:{zone_digest}"


def _persistent_lock_key(cache_key: str) -> str:
    return f"{cache_key}:refreshing"


def _progress_key(cache_key: str) -> str:
    return f"{cache_key}:progress"


def _decode_snapshot(raw: Any) -> Optional[Tuple[float, Dict[str, Any]]]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    try:
        container = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(container, dict):
        return None
    container = cast(Dict[str, Any], container)
    generated_at = _number(container.get("generated_at"))
    payload = container.get("payload")
    if generated_at is None or not isinstance(payload, dict):
        return None
    return generated_at, cast(Dict[str, Any], payload)


def _read_persistent_snapshot(redis_client: Any, cache_key: str) -> Optional[Tuple[float, Dict[str, Any]]]:
    try:
        return _decode_snapshot(redis_client.get(cache_key))
    except Exception:
        # The dashboard should retain its original local-cache behaviour if a
        # Redis operation is transiently unavailable; its source scan will
        # surface the real connection error if Redis is actually down.
        return None


def _write_persistent_snapshot(redis_client: Any, cache_key: str, payload: Dict[str, Any]) -> None:
    container = {"generated_at": time.time(), "payload": payload}
    try:
        redis_client.set(
            cache_key,
            json.dumps(container, ensure_ascii=False, separators=(",", ":")),
            ex=_PERSISTENT_CACHE_RETENTION_SECONDS,
        )
    except Exception:
        # The in-process result is still useful; do not fail an otherwise
        # successful admin request only because the cross-reload cache failed.
        return


def _remember_local(key: Tuple[int, str, str], payload: Dict[str, Any]) -> None:
    with _cache_lock:
        _cache[key] = (time.monotonic(), payload)


def _with_cache_info(payload: Dict[str, Any], *, tier: str, age_seconds: float, stale: bool = False,
                     refreshing: bool = False) -> Dict[str, Any]:
    answer = dict(payload)
    answer["cache"] = {
        "hit": tier != "cold",
        "tier": tier,
        "age_seconds": round(max(0.0, age_seconds), 1),
        "stale": stale,
        "refreshing": refreshing,
    }
    return answer


def _try_acquire_refresh_lock(redis_client: Any, lock_key: str) -> bool:
    try:
        return bool(redis_client.set(lock_key, "1", nx=True, ex=_REFRESH_LOCK_TTL_SECONDS))
    except Exception:
        return False


def _release_refresh_lock(redis_client: Any, lock_key: str) -> None:
    try:
        redis_client.delete(lock_key)
    except Exception:
        pass


def _write_progress(redis_client: Any, progress_key: str, payload: Dict[str, Any], *, done: bool = False) -> None:
    """Publish numeric-only, short-lived scan progress for the admin UI."""
    try:
        redis_client.set(
            progress_key,
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            ex=_DONE_PROGRESS_TTL_SECONDS if done else _PROGRESS_TTL_SECONDS,
        )
    except Exception:
        # Progress is observational only; a Redis hiccup must not abort the
        # aggregation that is producing the actual dashboard response.
        return


def get_llm_analytics_progress(
    redis_client: Any,
    days: int = 7,
    model_filter: str = "",
    time_zone: str = DEFAULT_USER_TIME_ZONE,
) -> Dict[str, Any]:
    """Read the current per-query progress record, without inspecting messages."""
    days = max(1, min(int(days), 31))
    model_filter = str(model_filter or "").strip()
    time_zone = normalize_time_zone(time_zone)
    try:
        raw = redis_client.get(_progress_key(_persistent_cache_key(days, model_filter, time_zone)))
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        payload = json.loads(raw) if isinstance(raw, str) else None
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        return {"active": False}
    return cast(Dict[str, Any], payload)


def _number(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        answer = float(value)
        return answer if math.isfinite(answer) else None
    try:
        answer = float(value)
    except (TypeError, ValueError):
        return None
    return answer if math.isfinite(answer) else None


def _percentile_sorted(ordered: List[float], fraction: float) -> Optional[float]:
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))]


def _percentile(values: Iterable[float], fraction: float) -> Optional[float]:
    return _percentile_sorted(sorted(values), fraction)


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


def _created_at_timestamp(value: Any) -> Optional[float]:
    """Parse SQLite ``created_at`` value directly without JSON re-wrapping or redundant float throws."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if len(text) >= 10 and text[4] == "-":
            try:
                if text[-1] in ("Z", "z"):
                    return datetime.fromisoformat(text[:-1] + "+00:00").timestamp()
                dt = datetime.fromisoformat(text)
                if dt.tzinfo is not None and dt.utcoffset() is not None:
                    return dt.timestamp()
                return dt.replace(tzinfo=_LEGACY_NAIVE_ZONE).timestamp()
            except (ValueError, OSError, OverflowError):
                return None
        numeric = _number(text)
        if numeric is not None and numeric > 1_000_000_000:
            try:
                return parse_instant(numeric).timestamp()
            except (ValueError, OSError, OverflowError):
                pass
        try:
            return parse_instant(text).timestamp()
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if math.isfinite(numeric) and numeric > 1_000_000_000:
            try:
                return parse_instant(numeric).timestamp()
            except (ValueError, OSError, OverflowError):
                pass
    return None


def _message_timestamp(message: Dict[str, Any]) -> Optional[float]:
    """Read the legacy message timestamp without relying on message content."""
    for key in ("created_at", "timestamp", "updated_at"):
        ts = _created_at_timestamp(message.get(key))
        if ts is not None:
            return ts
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


def _aggregate(
    redis_client: Any,
    days: int,
    model_filter: str,
    progress_callback: Optional[Callable[[int, Optional[int], int, int, bool], None]] = None,
    *,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    time_zone = normalize_time_zone(time_zone)
    local_zone = zone_for(time_zone)
    current = parse_instant(now).astimezone(local_zone) if now is not None else datetime.now(local_zone)
    start = current - timedelta(days=days)
    start_ts = start.timestamp()
    all_llm = 0
    in_range_llm = 0
    telemetry_count = 0
    prompt_total = 0.0
    cached_total = 0.0
    ttft_values: List[float] = []
    residuals: List[float] = []
    relative_errors: List[float] = []
    layer_totals: Dict[str, float] = {k: 0.0 for k in _ALL_LAYER_KEYS}
    daily: DefaultDict[str, DefaultDict[str, float]] = defaultdict(lambda: defaultdict(float))
    model_rows: DefaultDict[str, Dict[str, Any]] = defaultdict(_new_model_row)
    # This is deliberately collected before applying model_filter.  The UI
    # selector must remain stable after selecting one model.
    available_models: set[str] = set()
    # Every modern IANA timezone offset & DST transition aligns to 15-minute (900s) boundaries.
    day_cache: Dict[int, str] = {}

    scan_total_estimate: Optional[int] = None
    if progress_callback:
        try:
            # 数据源改为 SQLite（SoT）——message:* body 已退役，不再扫 Redis。
            scan_total_estimate = int(get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE is_canonical = 1 AND metadata_json LIKE '%\"llm\"%'"
            ).fetchone()[0])
        except Exception:
            scan_total_estimate = None
    scanned_keys = 0
    if progress_callback:
        progress_callback(scanned_keys, scan_total_estimate, all_llm, in_range_llm, False)

    # 数据源：SQLite messages.metadata_json（SoT）。message:* body 已退役。
    # 只计 is_canonical=1（有效轮）；orphan（regenerate/截断丢弃的旧轮）不计，避免 token 重复累计。
    _cur = get_conn().execute(
        "SELECT metadata_json, created_at FROM messages "
        "WHERE is_canonical = 1 AND metadata_json LIKE '%\"llm\"%'"
    )
    loads_json = json.loads
    parse_ts = _created_at_timestamp
    to_num = _number
    from_ts = datetime.fromtimestamp
    sys_keys = _SYSTEM_LAYER_KEYS
    hist_keys = _HISTORY_LAYER_KEYS
    root_keys = _ROOT_LAYER_KEYS
    while True:
        _rows = _cur.fetchmany(_SCAN_COUNT)
        if not _rows:
            break
        for offset in range(0, len(_rows), _MGET_BATCH):
            batch = _rows[offset:offset + _MGET_BATCH]
            for mj, ca in batch:
                if not mj:
                    continue
                try:
                    metadata_raw = loads_json(mj)
                except (TypeError, ValueError):
                    continue
                if not isinstance(metadata_raw, dict):
                    continue
                metadata = cast(_JsonDict, metadata_raw)
                llm_raw = metadata.get("llm")
                if not isinstance(llm_raw, dict):
                    continue
                llm = cast(_JsonDict, llm_raw)
                all_llm += 1
                timestamp = parse_ts(ca)
                if timestamp is None or timestamp < start_ts:
                    continue
                model = _market_model(llm.get("model"))
                available_models.add(model)
                if model_filter and model != model_filter:
                    continue
                in_range_llm += 1
                if timestamp >= 1_000_000_000:
                    bucket = int(timestamp // 900)
                    day = day_cache.get(bucket)
                    if day is None:
                        day = from_ts(timestamp, local_zone).strftime("%Y-%m-%d")
                        day_cache[bucket] = day
                else:
                    day = from_ts(timestamp, local_zone).strftime("%Y-%m-%d")
                row = model_rows[model]
                day_row = daily[day]
                row["requests"] += 1
                day_row["requests"] += 1
                prompt = to_num(llm.get("prompt_tokens")) or 0.0
                cached = to_num(llm.get("cached_tokens")) or 0.0
                prompt_total += prompt
                cached_total += cached
                row["prompt"] += prompt
                row["cached"] += cached
                day_row["prompt_tokens"] += prompt
                day_row["cached_tokens"] += cached
                ttft = to_num(llm.get("time_to_first_token_ms"))
                if ttft is not None:
                    ttft_values.append(ttft)
                    row["ttft"].append(ttft)
                    day_row["ttft_sum"] += ttft
                    day_row["ttft_count"] += 1

                estimate_raw = llm.get("context_token_estimate_v1")
                if not isinstance(estimate_raw, dict):
                    continue
                estimate = cast(_JsonDict, estimate_raw)
                telemetry_count += 1
                row["telemetry_requests"] += 1
                day_row["telemetry_requests"] += 1
                sys_raw = estimate.get("system")
                if isinstance(sys_raw, dict):
                    sys_est = cast(_JsonDict, sys_raw)
                    for name, key in sys_keys:
                        val = to_num(sys_est.get(name))
                        if val:
                            layer_totals[key] += val
                hist_raw = estimate.get("history")
                if isinstance(hist_raw, dict):
                    hist_est = cast(_JsonDict, hist_raw)
                    for name, key in hist_keys:
                        val = to_num(hist_est.get(name))
                        if val:
                            layer_totals[key] += val
                for name, key in root_keys:
                    val = to_num(estimate.get(name))
                    if val:
                        layer_totals[key] += val
                total = to_num(estimate.get("estimate_total"))
                if prompt > 0 and total is not None:
                    residual = prompt - total
                    relative = (total - prompt) / prompt
                    residuals.append(residual)
                    relative_errors.append(relative)
                    row["residuals"].append(residual)
                    row["relative_errors"].append(relative)
                    day_row["residual_sum"] += residual
                    day_row["residual_count"] += 1
            scanned_keys += len(batch)
            if progress_callback:
                progress_callback(scanned_keys, scan_total_estimate, all_llm, in_range_llm, False)

    if progress_callback:
        progress_callback(scanned_keys, scan_total_estimate, all_llm, in_range_llm, True)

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
        row_ttft = cast(List[float], row["ttft"])
        row_rel = cast(List[float], row["relative_errors"])
        row_res = cast(List[float], row["residuals"])
        row_ttft.sort()
        row_rel.sort()
        row_res.sort()
        models.append({
            "model": model, "family": _family(model), "requests": requests,
            "telemetry_requests": row["telemetry_requests"],
            "avg_prompt_tokens": _round(row["prompt"] / requests if requests else 0),
            "cache_hit_rate": _round(row["cached"] / row["prompt"] if row["prompt"] else 0),
            "ttft_p50_ms": _round(_percentile_sorted(row_ttft, .5)),
            "ttft_p90_ms": _round(_percentile_sorted(row_ttft, .9)),
            "relative_error_p50": _round(_percentile_sorted(row_rel, .5), 5),
            "relative_error_p90": _round(_percentile_sorted(row_rel, .9), 5),
            "provider_minus_estimate_p50": _round(_percentile_sorted(row_res, .5)),
        })
    # Sort by prompt volume (the most useful cost proxy), not by an identifier.
    models.sort(key=lambda item: (-item["avg_prompt_tokens"] * item["requests"], item["model"]))
    # Compute sums in original insertion order before sorting for exact ULP parity.
    ttft_avg = sum(ttft_values) / len(ttft_values) if ttft_values else None
    residual_mean = sum(residuals) / len(residuals) if residuals else None
    relative_error_mean = sum(relative_errors) / len(relative_errors) if relative_errors else None
    ttft_values.sort()
    residuals.sort()
    relative_errors.sort()
    return {
        "range": {
            "days": days,
            "start": start.isoformat(),
            "end": current.isoformat(),
            "model": model_filter or None,
            "time_zone": time_zone,
        },
        "overview": {
            "requests": in_range_llm, "telemetry_requests": telemetry_count,
            "telemetry_coverage": _round(telemetry_count / in_range_llm if in_range_llm else 0.0, 5),
            "prompt_tokens": round(prompt_total), "cached_tokens": round(cached_total),
            "cache_hit_rate": _round(cached_total / prompt_total if prompt_total else 0.0, 5),
            "ttft_avg_ms": _round(ttft_avg),
            "ttft_p50_ms": _round(_percentile_sorted(ttft_values, .5)), "ttft_p90_ms": _round(_percentile_sorted(ttft_values, .9)),
        },
        "accuracy": {
            "samples": len(relative_errors),
            "provider_minus_estimate_mean": _round(residual_mean),
            "provider_minus_estimate_p50": _round(_percentile_sorted(residuals, .5)),
            "provider_minus_estimate_p90": _round(_percentile_sorted(residuals, .9)),
            "relative_error_mean": _round(relative_error_mean, 5),
            "relative_error_p50": _round(_percentile_sorted(relative_errors, .5), 5),
            "relative_error_p90": _round(_percentile_sorted(relative_errors, .9), 5),
        },
        "budget": budget, "trends": trends, "models": models,
        "available_models": sorted(available_models),
        "scan": {"all_llm_records_seen": all_llm, "cache_ttl_seconds": _CACHE_TTL_SECONDS},
    }


def _refresh_snapshot(
    redis_client: Any,
    days: int,
    model_filter: str,
    time_zone: str,
    local_key: Tuple[int, str, str],
    persistent_key: str,
    lock_key: str,
) -> Dict[str, Any]:
    """Do the expensive scan once, then publish the numeric result to both tiers."""
    progress_key = _progress_key(persistent_key)
    last_emit_at = 0.0
    last_percent: Optional[int] = None

    def report_progress(scanned: int, total_estimate: Optional[int], llm_seen: int,
                        in_range: int, done: bool) -> None:
        nonlocal last_emit_at, last_percent
        if done:
            percent = 100
        elif total_estimate and total_estimate > 0:
            # DBSIZE includes a small number of non-message keys, so it is an
            # upper-bound estimate rather than a promise of exact completion.
            percent = min(99, max(0, int(scanned * 100 / total_estimate)))
        else:
            percent = 0
        now = time.monotonic()
        if not done and percent == last_percent and now - last_emit_at < _PROGRESS_UPDATE_MIN_INTERVAL_SECONDS:
            return
        last_emit_at = now
        last_percent = percent
        _write_progress(redis_client, progress_key, {
            "active": not done,
            "stage": "complete" if done else "scanning",
            "percent": percent,
            "scanned_keys": scanned,
            "estimated_total_keys": total_estimate,
            "llm_metadata_seen": llm_seen,
            "in_range_records": in_range,
        }, done=done)

    try:
        answer = _aggregate(
            redis_client,
            days,
            model_filter,
            progress_callback=report_progress,
            time_zone=time_zone,
        )
        _remember_local(local_key, answer)
        _write_persistent_snapshot(redis_client, persistent_key, answer)
        return answer
    except Exception:
        _write_progress(redis_client, progress_key, {
            "active": False, "stage": "failed", "percent": 0,
        }, done=True)
        raise
    finally:
        _release_refresh_lock(redis_client, lock_key)


def _start_background_refresh(
    redis_client: Any,
    days: int,
    model_filter: str,
    time_zone: str,
    local_key: Tuple[int, str, str],
    persistent_key: str,
    lock_key: str,
) -> None:
    # A stale analytics snapshot is far more useful than a 20–30 second blank
    # page.  The Redis NX lock makes this single-flight across reload workers.
    worker = threading.Thread(
        target=_refresh_snapshot,
        args=(redis_client, days, model_filter, time_zone, local_key, persistent_key, lock_key),
        name="llm-analytics-refresh",
        daemon=True,
    )
    worker.start()


def get_llm_analytics(
    redis_client: Any,
    days: int = 7,
    model_filter: str = "",
    force: bool = False,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
) -> Dict[str, Any]:
    """Return an aggregate-only snapshot without repeatedly SCANing Redis.

    Call this from a thread, not an ASGI loop.  Fresh snapshots use the local
    cache first.  A Redis-backed snapshot survives ``uvicorn --reload`` and
    separate workers; once it is older than five minutes it is returned
    immediately while exactly one background worker refreshes it.
    """
    days = max(1, min(int(days), 31))
    model_filter = str(model_filter or "").strip()
    time_zone = normalize_time_zone(time_zone)
    local_key = (days, model_filter, time_zone)
    persistent_key = _persistent_cache_key(days, model_filter, time_zone)
    lock_key = _persistent_lock_key(persistent_key)
    now_monotonic = time.monotonic()

    if not force:
        with _cache_lock:
            cached = _cache.get(local_key)
        if cached and now_monotonic - cached[0] < _CACHE_TTL_SECONDS:
            return _with_cache_info(
                cached[1], tier="memory", age_seconds=now_monotonic - cached[0]
            )

        persistent = _read_persistent_snapshot(redis_client, persistent_key)
        if persistent:
            generated_at, payload = persistent
            age = time.time() - generated_at
            if age < _CACHE_TTL_SECONDS:
                _remember_local(local_key, payload)
                return _with_cache_info(payload, tier="redis", age_seconds=age)

            refreshing = _try_acquire_refresh_lock(redis_client, lock_key)
            if refreshing:
                _start_background_refresh(
                    redis_client, days, model_filter, time_zone, local_key, persistent_key, lock_key
                )
            return _with_cache_info(
                payload, tier="redis", age_seconds=age, stale=True, refreshing=refreshing
            )

    # No snapshot exists yet (or an administrator explicitly requested a
    # refresh).  This is the only request path that waits for the full SCAN.
    # An explicit refresh intentionally bypasses the five-minute freshness
    # window, but still republishes a shared snapshot for all workers.
    lock_acquired = _try_acquire_refresh_lock(redis_client, lock_key)
    if not lock_acquired and not force:
        # Another worker is generating the first snapshot.  Wait for that
        # result rather than letting concurrent page opens multiply a full-db
        # scan.  A timeout falls back to this request's own scan for liveness.
        deadline = time.monotonic() + _REFRESH_LOCK_TTL_SECONDS
        while time.monotonic() < deadline:
            time.sleep(0.2)
            persistent = _read_persistent_snapshot(redis_client, persistent_key)
            if persistent:
                generated_at, payload = persistent
                age = time.time() - generated_at
                _remember_local(local_key, payload)
                return _with_cache_info(payload, tier="redis", age_seconds=age)
        lock_acquired = _try_acquire_refresh_lock(redis_client, lock_key)

    # If Redis locking itself is unavailable, retain the previous behaviour:
    # a successful request still returns a result instead of failing closed.
    answer = _refresh_snapshot(
        redis_client, days, model_filter, time_zone, local_key, persistent_key,
        lock_key if lock_acquired else "",
    )
    return _with_cache_info(answer, tier="cold", age_seconds=0)
