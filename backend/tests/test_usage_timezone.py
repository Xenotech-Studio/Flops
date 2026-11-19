"""Usage calendar grouping follows each identity's IANA timezone."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from agent.usage_system.aggregation import (
    _day_key,
    accumulate_user_usage_for_request,
    fetch_user_usage_summary,
)
from infra.time_policy import set_user_time_zone


class UsageRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.sorted_values: dict[str, dict[str, float]] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str, **_kwargs: Any) -> bool:
        self.values[key] = value
        return True

    def zadd(self, key: str, mapping: dict[str, float], **_kwargs: Any) -> int:
        bucket = self.sorted_values.setdefault(key, {})
        before = len(bucket)
        bucket.update(mapping)
        return len(bucket) - before

    def zremrangebyscore(self, key: str, minimum: Any, maximum: Any) -> int:
        low = float("-inf") if minimum == "-inf" else float(minimum)
        high = float("inf") if maximum == "+inf" else float(maximum)
        bucket = self.sorted_values.setdefault(key, {})
        doomed = [member for member, score in bucket.items() if low <= score <= high]
        for member in doomed:
            del bucket[member]
        return len(doomed)

    def zrangebyscore(self, key: str, minimum: Any, maximum: Any, **_kwargs: Any) -> list[str]:
        low = float("-inf") if minimum == "-inf" else float(minimum)
        high = float("inf") if maximum == "+inf" else float(maximum)
        return [
            member
            for member, score in sorted(
                self.sorted_values.get(key, {}).items(), key=lambda item: (item[1], item[0])
            )
            if low <= score <= high
        ]


PRICE = {"model": {"input": 1.0, "output": 2.0}}
DELTA = {
    "prompt_tokens": 100,
    "completion_tokens": 50,
    "total_tokens": 150,
    "by_model": {"model": {"prompt_tokens": 100, "completion_tokens": 50}},
}


def _row(summary: dict[str, Any], day: str) -> dict[str, Any]:
    return next(item for item in summary["daily"] if item["date"] == day)


def test_same_instant_uses_each_identitys_local_calendar_day() -> None:
    redis = UsageRedis()
    moment = datetime(2026, 1, 1, 7, 30, tzinfo=timezone.utc)
    for user, zone in (("shanghai", "Asia/Shanghai"), ("los-angeles", "America/Los_Angeles")):
        set_user_time_zone(redis, user, zone)
        accumulate_user_usage_for_request(redis, user, PRICE, DELTA, now=moment)

    shanghai = fetch_user_usage_summary(redis, "shanghai", 2, now=moment)
    los_angeles = fetch_user_usage_summary(redis, "los-angeles", 2, now=moment)
    assert shanghai["time_zone"] == "Asia/Shanghai"
    assert _row(shanghai, "2026-01-01")["total_tokens"] == 150
    assert los_angeles["time_zone"] == "America/Los_Angeles"
    assert _row(los_angeles, "2025-12-31")["total_tokens"] == 150


def test_timezone_preference_change_repartitions_events_without_retiming() -> None:
    redis = UsageRedis()
    moment = datetime(2026, 1, 1, 7, 30, tzinfo=timezone.utc)
    set_user_time_zone(redis, "alice", "America/Los_Angeles")
    accumulate_user_usage_for_request(redis, "alice", PRICE, DELTA, now=moment)
    before = fetch_user_usage_summary(redis, "alice", 2, now=moment)
    assert _row(before, "2025-12-31")["total_tokens"] == 150

    set_user_time_zone(redis, "alice", "Asia/Shanghai")
    after = fetch_user_usage_summary(redis, "alice", 2, now=moment)
    assert _row(after, "2026-01-01")["total_tokens"] == 150
    assert sum(item["total_tokens"] for item in after["daily"]) == 150


def test_dst_transition_events_stay_on_the_los_angeles_calendar_day() -> None:
    redis = UsageRedis()
    set_user_time_zone(redis, "alice", "America/Los_Angeles")
    # 01:30 PST and 03:30 PDT on the spring-forward day are two real instants.
    first = datetime(2026, 3, 8, 9, 30, tzinfo=timezone.utc)
    second = datetime(2026, 3, 8, 10, 30, tzinfo=timezone.utc)
    accumulate_user_usage_for_request(redis, "alice", PRICE, DELTA, now=first)
    accumulate_user_usage_for_request(redis, "alice", PRICE, DELTA, now=second)

    summary = fetch_user_usage_summary(redis, "alice", 2, now=second)
    assert _row(summary, "2026-03-08")["total_tokens"] == 300


def test_legacy_utc_day_totals_are_preserved_and_disclosed() -> None:
    redis = UsageRedis()
    set_user_time_zone(redis, "alice", "America/Los_Angeles")
    redis.set(_day_key("alice", "2026-01-01"), json.dumps({
        "prompt_tokens": 7,
        "completion_tokens": 3,
        "total_tokens": 10,
        "estimated_cost_usd": 0.25,
        "by_model": {},
    }))

    summary = fetch_user_usage_summary(
        redis, "alice", 2, now=datetime(2026, 1, 2, 7, 30, tzinfo=timezone.utc)
    )
    assert _row(summary, "2026-01-01")["total_tokens"] == 10
    assert summary["includes_legacy_utc_aggregates"] is True
    assert "original UTC-day labels" in summary["timezone_note"]


def test_naive_test_clock_uses_the_legacy_shanghai_contract() -> None:
    redis = UsageRedis()
    set_user_time_zone(redis, "alice", "Asia/Shanghai")
    accumulate_user_usage_for_request(redis, "alice", PRICE, DELTA, now=datetime(2026, 1, 1, 0, 30))
    summary = fetch_user_usage_summary(redis, "alice", 1, now=datetime(2026, 1, 1, 0, 30))
    assert _row(summary, "2026-01-01")["total_tokens"] == 150
