"""
用户级 token 用量按日/按月聚合（Redis），供「每日用量、按月预估费用」统计。
与单次对话 run 无关：每次聊天请求结束时把 **本次请求** 的 usage 快照累加到 UTC 日历日/月。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

from agent.usage_system.metering import merge_usage_stats

if TYPE_CHECKING:
    from common.redis_types import SyncRedisLike

USAGE_KEY_PREFIX = "flops_usage_v1"


def _day_key(user_id: str, date_str: str) -> str:
    return f"{USAGE_KEY_PREFIX}:day:{user_id}:{date_str}"


def _month_key(user_id: str, month_str: str) -> str:
    return f"{USAGE_KEY_PREFIX}:month:{user_id}:{month_str}"


def accumulate_user_usage_for_request(
    redis_client: "Optional[SyncRedisLike]",
    user_id: str,
    model_price_reference: Dict[str, Any],
    request_delta: Optional[Dict[str, Any]],
) -> None:
    """
    将单次 HTTP 聊天请求产生的用量（与 usage_runs[].usage 一致）累加到用户按日、按月键。
    使用 UTC 日期边界。
    """
    if not redis_client or not user_id or not request_delta:
        return
    pt = int(request_delta.get("prompt_tokens") or 0)
    ct = int(request_delta.get("completion_tokens") or 0)
    if pt == 0 and ct == 0:
        return

    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    month_str = date_str[:7]

    for key_suffix, existing_raw in (
        (_day_key(user_id, date_str), redis_client.get(_day_key(user_id, date_str))),
        (_month_key(user_id, month_str), redis_client.get(_month_key(user_id, month_str))),
    ):
        existing = None
        if existing_raw:
            try:
                if isinstance(existing_raw, bytes):
                    existing_raw = existing_raw.decode("utf-8", errors="replace")
                existing = json.loads(existing_raw)
            except Exception:
                existing = None
        merged = merge_usage_stats(existing, request_delta, model_price_reference)
        redis_client.set(key_suffix, json.dumps(merged))


def fetch_user_usage_summary(
    redis_client: "Optional[SyncRedisLike]", user_id: str, days: int
) -> Dict[str, Any]:
    """
    返回最近 days 个 UTC 日历日（含今天）的每日用量；并按月汇总（仅该时间窗内）。
    """
    days = max(1, min(int(days), 366))
    if not redis_client or not user_id:
        return {
            "timezone_note": "Dates use UTC calendar boundaries.",
            "pricing_note": "estimated_cost_usd uses local MODEL_PRICE_REFERENCE; not actual billing.",
            "daily": [],
            "monthly_totals": [],
        }

    end = datetime.now(timezone.utc).date()
    daily: List[Dict[str, Any]] = []
    for i in range(days):
        d = end - timedelta(days=i)
        ds = d.isoformat()
        k = _day_key(user_id, ds)
        row: Dict[str, Any] = {
            "date": ds,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "by_model": {},
            "has_data": False,
        }
        if redis_client.exists(k):
            try:
                raw = redis_client.get(k)
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                data = json.loads(raw)
                if isinstance(data, dict):
                    data = cast(Dict[str, Any], data)
                    row["prompt_tokens"] = int(data.get("prompt_tokens") or 0)
                    row["completion_tokens"] = int(data.get("completion_tokens") or 0)
                    row["total_tokens"] = int(data.get("total_tokens") or 0)
                    row["estimated_cost_usd"] = round(float(data.get("estimated_cost_usd") or 0), 8)
                    row["by_model"] = data.get("by_model") if isinstance(data.get("by_model"), dict) else {}
                    row["has_data"] = True
            except Exception:
                pass
        daily.append(row)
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
        "timezone_note": "Dates use UTC calendar boundaries.",
        "pricing_note": "estimated_cost_usd uses local MODEL_PRICE_REFERENCE; not actual billing.",
        "daily": daily,
        "monthly_totals": monthly_totals,
    }


__all__ = [
    "accumulate_user_usage_for_request",
    "fetch_user_usage_summary",
]
