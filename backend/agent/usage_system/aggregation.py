"""User token usage grouped by the viewer's persisted IANA timezone.

New writes are timestamped numeric events, so changing a preference can
repartition them without retiming the underlying instant and DST-length days
remain correct.  Historic v1 UTC-day aggregates are read and clearly marked;
their lost per-request timestamps cannot be reconstructed safely.
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, cast

from agent.usage_system.metering import merge_usage_stats
from infra.time_policy import get_user_time_zone, parse_instant, utc_now, zone_for

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# Optional fast JSON decoder (matches agent.conversation_system.data.conversation):
# falls back to stdlib json.loads on ImportError, strict-JSON errors (NaN, invalid UTF-8 bytes),
# or values with |float| >= 2^63 where orjson silently promotes huge JSON integers outside
# [-2^63, 2^64-1] to IEEE-754 float instead of Python's arbitrary-precision int.
try:  # pragma: no cover - depends on deployment optional orjson
    import orjson as _orjson

    _fast_json_loads: Optional[Callable[[Any], Any]] = _orjson.loads
except ImportError:  # pragma: no cover
    _fast_json_loads = None

_ORJSON_HUGE_FLOAT_BOUND = float(1 << 63)  # 9223372036854775808.0
_fromisoformat = datetime.fromisoformat
_JsonDict = Dict[str, Any]
_ModelMap = Dict[str, Dict[str, Any]]

USAGE_KEY_PREFIX = "flops_usage_v1"
USAGE_EVENT_KEY_PREFIX = "flops_usage_v2:events"
USAGE_EVENT_RETENTION_DAYS = 400


def _day_key(user_id: str, date_str: str) -> str:
    return f"{USAGE_KEY_PREFIX}:day:{user_id}:{date_str}"


def _event_key(user_id: str) -> str:
    return f"{USAGE_EVENT_KEY_PREFIX}:{user_id}"


def _decode_json_stdlib(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _has_orjson_huge_float(obj: Any) -> bool:
    bound = _ORJSON_HUGE_FLOAT_BOUND
    stack: List[Any] = [obj]
    while stack:
        cur = stack.pop()
        t = type(cur)
        if t is float:
            if cur >= bound or cur <= -bound:
                return True
        elif t is dict:
            stack.extend(cur.values())
        elif t is list:
            stack.extend(cur)
    return False


def _decode_json(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    fast_loads = _fast_json_loads
    if fast_loads is not None and (type(raw) is str or type(raw) is bytes):
        try:
            value = fast_loads(raw)
        except (TypeError, ValueError):
            return _decode_json_stdlib(raw)
        if not isinstance(value, dict):
            return None
        if _has_orjson_huge_float(value):
            return _decode_json_stdlib(raw)
        return value
    return _decode_json_stdlib(raw)


def _accumulate_stored_usage_in_place(
    target: Dict[str, Any],
    delta: Optional[Dict[str, Any]],
    *,
    round_step: bool = False,
) -> None:
    """Accumulate one already-priced record into ``target`` without copying ``by_model``.

    When ``round_step=True``, rounds only the touched cost fields to 8 decimals
    so per-event rounding matches ``_merge_stored_usage`` bit-for-bit in O(m_e).
    """
    if not isinstance(delta, dict):
        return
    dget = delta.get
    pt = dget("prompt_tokens")
    if pt:
        target["prompt_tokens"] += pt if type(pt) is int else int(pt)
    ct = dget("completion_tokens")
    if ct:
        target["completion_tokens"] += ct if type(ct) is int else int(ct)
    tt = dget("total_tokens")
    if tt:
        target["total_tokens"] += tt if type(tt) is int else int(tt)
    ec = dget("estimated_cost_usd")
    base_cost = target["estimated_cost_usd"]
    total_cost = (base_cost if type(base_cost) is float else float(base_cost)) + (
        ec if (ec and type(ec) is float) else float(ec or 0)
    )
    target["estimated_cost_usd"] = round(total_cost, 8) if round_step else total_cost
    by_model = dget("by_model")
    if not isinstance(by_model, dict):
        return
    target_by_model: _ModelMap = target["by_model"]
    tbm_get = target_by_model.get
    for model_id, model_usage in by_model.items():
        if not isinstance(model_usage, dict):
            continue
        key = model_id if type(model_id) is str else str(model_id)
        model = tbm_get(key)
        if model is None:
            model = {"prompt_tokens": 0, "completion_tokens": 0, "estimated_cost_usd": 0.0}
            target_by_model[key] = model
        mget = model_usage.get
        mpt = mget("prompt_tokens")
        if mpt:
            model["prompt_tokens"] += mpt if type(mpt) is int else int(mpt)
        mct = mget("completion_tokens")
        if mct:
            model["completion_tokens"] += mct if type(mct) is int else int(mct)
        mec = mget("estimated_cost_usd")
        m_base = model["estimated_cost_usd"]
        model_cost = (m_base if type(m_base) is float else float(m_base)) + (
            mec if (mec and type(mec) is float) else float(mec or 0)
        )
        model["estimated_cost_usd"] = round(model_cost, 8) if round_step else model_cost


def _round_usage_row_in_place(row: Dict[str, Any]) -> None:
    row["estimated_cost_usd"] = round(float(row.get("estimated_cost_usd") or 0), 8)
    by_model = row.get("by_model")
    if isinstance(by_model, dict):
        for model in cast(_ModelMap, by_model).values():
            model["estimated_cost_usd"] = round(float(model.get("estimated_cost_usd") or 0), 8)


def _merge_stored_usage(existing: Optional[Dict[str, Any]], delta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge already-priced records without requiring today's mutable price table."""
    out: Dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "by_model": {},
    }
    _accumulate_stored_usage_in_place(out, existing)
    _accumulate_stored_usage_in_place(out, delta)
    _round_usage_row_in_place(out)
    return out


def _mget_legacy_days(redis_client: "SyncRedisLike", keys: List[str]) -> List[Any]:
    """Fetch all v1 legacy daily keys in one Redis MGET round-trip."""
    if not keys:
        return []
    if hasattr(redis_client, "mget"):
        raw = redis_client.mget(keys)
        return list(cast(List[Any], raw)) if raw is not None else []
    return [redis_client.get(key) for key in keys]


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
    rows_by_day: Dict[date, Dict[str, Any]] = {}
    legacy_keys: List[str] = []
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
        rows_by_day[d] = row
        daily.append(row)
        legacy_keys.append(_day_key(user_id, ds))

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

    rows_get = rows_by_day.get
    fast_loads = _fast_json_loads
    fromiso = _fromisoformat
    round_fn = round
    huge_bound = _ORJSON_HUGE_FLOAT_BOUND
    for raw_event in raw_events:
        if not raw_event:
            continue
        used_orjson = False
        if fast_loads is not None and (type(raw_event) is str or type(raw_event) is bytes):
            try:
                event = fast_loads(raw_event)
                used_orjson = True
            except (TypeError, ValueError):
                event = _decode_json_stdlib(raw_event)
        else:
            event = _decode_json_stdlib(raw_event)
        if not isinstance(event, dict):
            continue
        usage = event.get("usage")
        if not isinstance(usage, dict):
            continue
        at = event.get("at")
        try:
            # Canonical UTC ISO-8601 written by accumulate_user_usage_for_request:
            # convert directly into viewer zone in one astimezone() call, falling back
            # to parse_instant for whitespace, lowercase z, offsets, naive strings, or epochs.
            if type(at) is str and len(at) >= 19 and at[-1] == "Z":
                try:
                    event_day = fromiso(at[:-1] + "+00:00").astimezone(zone).date()
                except ValueError:
                    event_day = parse_instant(at).astimezone(zone).date()
            else:
                event_day = parse_instant(at).astimezone(zone).date()
        except (TypeError, ValueError, OSError, OverflowError):
            continue
        event_row = rows_get(event_day)
        if event_row is None:
            continue
        uget = usage.get
        pt = uget("prompt_tokens")
        ct = uget("completion_tokens")
        tt = uget("total_tokens")
        by_model = uget("by_model")
        # Guard orjson's silent int->float promotion for integers outside [-2^63, 2^64-1]
        # before mutating event_row; single-model events check inline in one pass.
        if used_orjson:
            needs_stdlib = (
                (type(pt) is float and (pt >= huge_bound or pt <= -huge_bound))
                or (type(ct) is float and (ct >= huge_bound or ct <= -huge_bound))
                or (type(tt) is float and (tt >= huge_bound or tt <= -huge_bound))
            )
            if not needs_stdlib and isinstance(by_model, dict) and len(by_model) > 1:
                for rm in by_model.values():
                    if isinstance(rm, dict):
                        rm_pt = rm.get("prompt_tokens")
                        rm_ct = rm.get("completion_tokens")
                        if (type(rm_pt) is float and (rm_pt >= huge_bound or rm_pt <= -huge_bound)) or (
                            type(rm_ct) is float and (rm_ct >= huge_bound or rm_ct <= -huge_bound)
                        ):
                            needs_stdlib = True
                            break
            if needs_stdlib:
                stdlib_event = _decode_json_stdlib(raw_event)
                if not isinstance(stdlib_event, dict) or not isinstance(stdlib_event.get("usage"), dict):
                    continue
                _accumulate_stored_usage_in_place(event_row, stdlib_event["usage"], round_step=True)
                event_row["has_data"] = True
                continue
        if isinstance(by_model, dict) and len(by_model) == 1:
            ((model_id, model_usage),) = by_model.items()
            if isinstance(model_usage, dict):
                mget = model_usage.get
                mpt = mget("prompt_tokens")
                mct = mget("completion_tokens")
                if used_orjson and (
                    (type(mpt) is float and (mpt >= huge_bound or mpt <= -huge_bound))
                    or (type(mct) is float and (mct >= huge_bound or mct <= -huge_bound))
                ):
                    stdlib_event = _decode_json_stdlib(raw_event)
                    if not isinstance(stdlib_event, dict) or not isinstance(stdlib_event.get("usage"), dict):
                        continue
                    _accumulate_stored_usage_in_place(event_row, stdlib_event["usage"], round_step=True)
                    event_row["has_data"] = True
                    continue
                if pt:
                    event_row["prompt_tokens"] += pt if type(pt) is int else int(pt)
                if ct:
                    event_row["completion_tokens"] += ct if type(ct) is int else int(ct)
                if tt:
                    event_row["total_tokens"] += tt if type(tt) is int else int(tt)
                ec = uget("estimated_cost_usd")
                event_row["estimated_cost_usd"] = round_fn(
                    event_row["estimated_cost_usd"] + (ec if (ec and type(ec) is float) else float(ec or 0)), 8
                )
                target_by_model: _ModelMap = event_row["by_model"]
                key = model_id if type(model_id) is str else str(model_id)
                model = target_by_model.get(key)
                if model is None:
                    model = {"prompt_tokens": 0, "completion_tokens": 0, "estimated_cost_usd": 0.0}
                    target_by_model[key] = model
                if mpt:
                    model["prompt_tokens"] += mpt if type(mpt) is int else int(mpt)
                if mct:
                    model["completion_tokens"] += mct if type(mct) is int else int(mct)
                mec = mget("estimated_cost_usd")
                model["estimated_cost_usd"] = round_fn(
                    model["estimated_cost_usd"] + (mec if (mec and type(mec) is float) else float(mec or 0)), 8
                )
                event_row["has_data"] = True
                continue
        if pt:
            event_row["prompt_tokens"] += pt if type(pt) is int else int(pt)
        if ct:
            event_row["completion_tokens"] += ct if type(ct) is int else int(ct)
        if tt:
            event_row["total_tokens"] += tt if type(tt) is int else int(tt)
        ec = uget("estimated_cost_usd")
        event_row["estimated_cost_usd"] = round_fn(
            event_row["estimated_cost_usd"] + (ec if (ec and type(ec) is float) else float(ec or 0)), 8
        )
        if isinstance(by_model, dict):
            target_by_model = event_row["by_model"]
            tbm_get = target_by_model.get
            for model_id, model_usage in by_model.items():
                if not isinstance(model_usage, dict):
                    continue
                key = model_id if type(model_id) is str else str(model_id)
                model = tbm_get(key)
                if model is None:
                    model = {"prompt_tokens": 0, "completion_tokens": 0, "estimated_cost_usd": 0.0}
                    target_by_model[key] = model
                mget = model_usage.get
                mpt = mget("prompt_tokens")
                if mpt:
                    model["prompt_tokens"] += mpt if type(mpt) is int else int(mpt)
                mct = mget("completion_tokens")
                if mct:
                    model["completion_tokens"] += mct if type(mct) is int else int(mct)
                mec = mget("estimated_cost_usd")
                model["estimated_cost_usd"] = round_fn(
                    model["estimated_cost_usd"] + (mec if (mec and type(mec) is float) else float(mec or 0)), 8
                )
        event_row["has_data"] = True

    # v1 had only UTC-day totals, so its precise local-day allocation is
    # irrecoverable. Preserve every total on its historic label and expose the
    # limitation instead of rewriting or guessing across adjacent days.
    includes_legacy = False
    for row, raw_legacy in zip(daily, _mget_legacy_days(redis_client, legacy_keys)):
        legacy = _decode_json(raw_legacy)
        if legacy is None:
            continue
        includes_legacy = True
        _accumulate_stored_usage_in_place(row, legacy, round_step=True)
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
