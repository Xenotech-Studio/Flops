"""User token usage grouped by the viewer's persisted IANA timezone.

New writes are timestamped numeric events, so changing a preference can
repartition them without retiming the underlying instant and DST-length days
remain correct.  Historic v1 UTC-day aggregates are read and clearly marked;
their lost per-request timestamps cannot be reconstructed safely.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

from agent.usage_system.metering import merge_usage_stats
from infra.time_policy import get_user_time_zone, parse_instant, utc_now, zone_for

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

USAGE_KEY_PREFIX = "flops_usage_v1"
USAGE_EVENT_KEY_PREFIX = "flops_usage_v2:events"
USAGE_EVENT_RETENTION_DAYS = 400


def _day_key(user_id: str, date_str: str) -> str:
    return f"{USAGE_KEY_PREFIX}:day:{user_id}:{date_str}"


def _event_key(user_id: str) -> str:
    return f"{USAGE_EVENT_KEY_PREFIX}:{user_id}"


def _decode_json(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return cast(Dict[str, Any], value) if isinstance(value, dict) else None


def _merge_stored_usage(existing: Optional[Dict[str, Any]], delta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge already-priced records without requiring today's mutable price table."""
    out: Dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "by_model": {},
    }
    for part in (existing, delta):
        if not isinstance(part, dict):
            continue
        out["prompt_tokens"] += int(part.get("prompt_tokens") or 0)
        out["completion_tokens"] += int(part.get("completion_tokens") or 0)
        out["total_tokens"] += int(part.get("total_tokens") or 0)
        out["estimated_cost_usd"] += float(part.get("estimated_cost_usd") or 0)
        by_model = part.get("by_model")
        if not isinstance(by_model, dict):
            continue
        for model_id, raw_model in cast(Dict[str, Any], by_model).items():
            if not isinstance(raw_model, dict):
                continue
            model_usage = cast(Dict[str, Any], raw_model)
            model = out["by_model"].setdefault(
                str(model_id),
                {"prompt_tokens": 0, "completion_tokens": 0, "estimated_cost_usd": 0.0},
            )
            model["prompt_tokens"] += int(model_usage.get("prompt_tokens") or 0)
            model["completion_tokens"] += int(model_usage.get("completion_tokens") or 0)
            model["estimated_cost_usd"] += float(model_usage.get("estimated_cost_usd") or 0)
    out["estimated_cost_usd"] = round(float(out["estimated_cost_usd"]), 8)
    for model in out["by_model"].values():
        model["estimated_cost_usd"] = round(float(model["estimated_cost_usd"]), 8)
    return out


def accumulate_user_usage_for_request(
    redis_client: "Optional[SyncRedisLike]",
    user_id: str,
    model_price_reference: Dict[str, Any],
    request_delta: Optional[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> None:
    """
    Persist one timestamped numeric usage event. Calendar grouping happens on
    read through the user's current IANA timezone.
    """
    if not redis_client or not user_id or not request_delta:
        return
    pt = int(request_delta.get("prompt_tokens") or 0)
    ct = int(request_delta.get("completion_tokens") or 0)
    if pt == 0 and ct == 0:
        return

    instant = parse_instant(now) if now is not None else utc_now()
    priced_delta = merge_usage_stats(None, request_delta, model_price_reference)
    event = {
        "id": uuid.uuid4().hex,
        "at": instant.isoformat().replace("+00:00", "Z"),
        "usage": priced_delta,
    }
    member = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    redis_client.zadd(_event_key(user_id), {member: instant.timestamp()})
    redis_client.zremrangebyscore(
        _event_key(user_id),
        "-inf",
        (instant - timedelta(days=USAGE_EVENT_RETENTION_DAYS)).timestamp(),
    )


def fetch_user_usage_summary(
    redis_client: "Optional[SyncRedisLike]", user_id: str, days: int, *, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """
    Return the latest ``days`` user-local calendar days and their month totals.
    """
    days = max(1, min(int(days), 366))
    if not redis_client or not user_id:
        return {
            "time_zone": "Asia/Shanghai",
            "timezone_note": "Dates use the user's IANA timezone.",
            "includes_legacy_utc_aggregates": False,
            "pricing_note": "estimated_cost_usd uses local MODEL_PRICE_REFERENCE; not actual billing.",
            "daily": [],
            "monthly_totals": [],
        }

    instant = parse_instant(now) if now is not None else utc_now()
    time_zone = get_user_time_zone(redis_client, user_id)
    zone = zone_for(time_zone)
    end = instant.astimezone(zone).date()
    daily: List[Dict[str, Any]] = []
    rows_by_date: Dict[str, Dict[str, Any]] = {}
    for i in range(days):
        d = end - timedelta(days=i)
        ds = d.isoformat()
        row: Dict[str, Any] = {
            "date": ds,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "by_model": {},
            "has_data": False,
        }
        rows_by_date[ds] = row
        daily.append(row)

    # Query slightly wider than the requested local-date range, then assign
    # each absolute event through the user's current IANA zone. This handles
    # non-hour offsets and 23/25-hour DST days without trusting process TZ.
    lower = (instant - timedelta(days=days + 2)).timestamp()
    upper = (instant + timedelta(days=2)).timestamp()
    raw_events: List[Any]
    try:
        raw_events = cast(List[Any], redis_client.zrangebyscore(_event_key(user_id), lower, upper))
    except Exception:
        raw_events = []
    for raw_event in raw_events:
        event = _decode_json(raw_event)
        if not event or not isinstance(event.get("usage"), dict):
            continue
        try:
            ds = parse_instant(event.get("at")).astimezone(zone).date().isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        event_row = rows_by_date.get(ds)
        if event_row is None:
            continue
        merged = _merge_stored_usage(
            event_row if event_row["has_data"] else None,
            cast(Dict[str, Any], event["usage"]),
        )
        event_row.update(merged)
        event_row["has_data"] = True

    # v1 had only UTC-day totals, so its precise local-day allocation is
    # irrecoverable. Preserve every total on its historic label and expose the
    # limitation instead of rewriting or guessing across adjacent days.
    includes_legacy = False
    for ds, row in rows_by_date.items():
        legacy = _decode_json(redis_client.get(_day_key(user_id, ds)))
        if legacy is None:
            continue
        includes_legacy = True
        merged = _merge_stored_usage(row if row["has_data"] else None, legacy)
        row.update(merged)
        row["has_data"] = True
    daily.reverse()

    monthly_map: Dict[str, Dict[str, Any]] = {}
    for row in daily:
        m = str(row["date"])[:7]
        if m not in monthly_map:
            monthly_map[m] = {
                "month": m,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
            }
        monthly_map[m]["prompt_tokens"] += int(row.get("prompt_tokens") or 0)
        monthly_map[m]["completion_tokens"] += int(row.get("completion_tokens") or 0)
        monthly_map[m]["total_tokens"] += int(row.get("total_tokens") or 0)
        monthly_map[m]["estimated_cost_usd"] += float(row.get("estimated_cost_usd") or 0)

    monthly_totals = sorted(monthly_map.values(), key=lambda x: x["month"])
    for row in monthly_totals:
        row["estimated_cost_usd"] = round(float(row.get("estimated_cost_usd") or 0), 8)

    return {
        "time_zone": time_zone,
        "timezone_note": (
            "Dates use the user's IANA timezone. Historic v1 totals retain their original UTC-day labels."
            if includes_legacy else "Dates use the user's IANA timezone."
        ),
        "includes_legacy_utc_aggregates": includes_legacy,
        "pricing_note": "estimated_cost_usd uses local MODEL_PRICE_REFERENCE; not actual billing.",
        "daily": daily,
        "monthly_totals": monthly_totals,
    }


__all__ = [
    "accumulate_user_usage_for_request",
    "fetch_user_usage_summary",
]
