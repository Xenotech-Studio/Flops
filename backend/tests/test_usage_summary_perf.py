"""Regression and event-loop responsiveness tests for usage_system.

Covers:
- Functional parity of v2 events + legacy v1 UTC-day records + IANA timezone boundaries.
- Constant O(1) Redis round-trips via MGET for legacy v1 day keys (instead of D sequential GETs).
- Graceful fallback when a minimal Redis fake only implements ``get`` (without ``mget``).
- Isolated real Unix-socket Redis round-trip via root conftest database isolation.
- Non-blocking FastAPI event loop while ``GET /api/user/usage-summary`` waits on slow sync Redis.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
import redis
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

from agent.usage_system.aggregation import (
    _day_key,
    _event_key,
    _merge_stored_usage,
    accumulate_user_usage_for_request,
    fetch_user_usage_summary,
)
from infra import redis_clients


class _CountingFakeRedis:
    def __init__(self, *, rtt_s: float = 0.0) -> None:
        self.rtt_s = rtt_s
        self.kv: Dict[str, str] = {}
        self.zsets: Dict[str, List[tuple[float, str]]] = {}
        self.counts: Dict[str, int] = {"get": 0, "mget": 0, "zrangebyscore": 0}

    def _delay(self) -> None:
        if self.rtt_s > 0:
            time.sleep(self.rtt_s)

    def get(self, key: str) -> Optional[str]:
        self.counts["get"] += 1
        self._delay()
        return self.kv.get(key)

    def mget(self, keys: List[str]) -> List[Optional[str]]:
        self.counts["mget"] += 1
        self._delay()
        return [self.kv.get(k) for k in keys]

    def zrangebyscore(self, key: str, min_score: float, max_score: float) -> List[str]:
        self.counts["zrangebyscore"] += 1
        self._delay()
        return [m for s, m in self.zsets.get(key, []) if min_score <= s <= max_score]


class _GetOnlyFakeRedis:
    """Minimal Redis double without mget, ensuring graceful fallback."""

    def __init__(self) -> None:
        self.kv: Dict[str, str] = {}
        self.zsets: Dict[str, List[tuple[float, str]]] = {}
        self.get_calls = 0

    def get(self, key: str) -> Optional[str]:
        self.get_calls += 1
        return self.kv.get(key)

    def zrangebyscore(self, key: str, min_score: float, max_score: float) -> List[str]:
        return [m for s, m in self.zsets.get(key, []) if min_score <= s <= max_score]


def _make_event(at_iso: str, model: str, pt: int, ct: int, cost: float) -> str:
    return json.dumps(
        {
            "id": f"ev-{at_iso}-{model}",
            "at": at_iso,
            "usage": {
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": pt + ct,
                "estimated_cost_usd": cost,
                "by_model": {
                    model: {
                        "prompt_tokens": pt,
                        "completion_tokens": ct,
                        "estimated_cost_usd": cost,
                    }
                },
            },
        },
        separators=(",", ":"),
    )


def _load_usage_api_module(tmp_path: Path):
    """Import agent.usage_system.api even in clones without a local config.py."""
    if "config" not in sys.modules and importlib.util.find_spec("config") is None:
        pem_path = tmp_path / "ephemeral_transport.pem"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        cfg = types.ModuleType("config")
        cfg.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(pem_path)  # type: ignore[attr-defined]
        sys.modules["config"] = cfg
    from agent.usage_system import api as usage_api
    from subsystems.auth_system.current_user import get_current_user_id

    return usage_api, get_current_user_id


def test_fetch_usage_summary_uses_single_mget_and_preserves_aggregation():
    now = datetime(2026, 12, 2, 16, 30, 0, tzinfo=timezone.utc)
    uid = "test_usage_mget_user"
    fake = _CountingFakeRedis()
    fake.kv[f"user_timezone:{uid}"] = "Asia/Shanghai"  # UTC+8 -> local date 2026-12-03

    # 2026-12-02T16:10:00Z is 2026-12-03 00:10 in Asia/Shanghai;
    # 2026-12-02T15:50:00Z is 2026-12-02 23:50 in Asia/Shanghai.
    t_day1 = datetime(2026, 12, 2, 16, 10, 0, tzinfo=timezone.utc)
    t_day0 = datetime(2026, 12, 2, 15, 50, 0, tzinfo=timezone.utc)
    fake.zsets[_event_key(uid)] = [
        (t_day1.timestamp(), _make_event("2026-12-02T16:10:00Z", "m/a", 100, 40, 0.001234561)),
        (t_day1.timestamp(), _make_event("2026-12-02T16:15:00Z", "m/b", 200, 60, 0.002345672)),
        (t_day1.timestamp(), _make_event("2026-12-02T16:20:00Z", "m/a", 50, 10, 0.0005)),
        (t_day0.timestamp(), _make_event("2026-12-02T15:50:00Z", "m/a", 300, 100, 0.004)),
        (t_day0.timestamp(), "not-json"),
        (t_day0.timestamp(), json.dumps({"at": "bad-ts", "usage": {"prompt_tokens": 999}})),
    ]
    fake.kv[_day_key(uid, "2026-12-02")] = json.dumps(
        {
            "prompt_tokens": 70,
            "completion_tokens": 30,
            "total_tokens": 100,
            "estimated_cost_usd": 0.0015,
            "by_model": {
                "m/a": {"prompt_tokens": 70, "completion_tokens": 30, "estimated_cost_usd": 0.0015}
            },
        }
    )

    summary = fetch_user_usage_summary(fake, uid, 90, now=now)

    # Constant 3 Redis calls: 1 timezone GET + 1 ZRANGEBYSCORE + 1 batched MGET (not 90 GETs).
    assert fake.counts == {"get": 1, "mget": 1, "zrangebyscore": 1}
    assert summary["time_zone"] == "Asia/Shanghai"
    assert summary["includes_legacy_utc_aggregates"] is True
    assert len(summary["daily"]) == 90
    assert summary["daily"][-1]["date"] == "2026-12-03"
    assert summary["daily"][-2]["date"] == "2026-12-02"

    day_dec3 = summary["daily"][-1]
    assert day_dec3["has_data"] is True
    assert day_dec3["prompt_tokens"] == 350
    assert day_dec3["completion_tokens"] == 110
    assert day_dec3["total_tokens"] == 460
    expected_dec3_total = round(round(round(0.001234561, 8) + 0.002345672, 8) + 0.0005, 8)
    expected_dec3_ma = round(round(0.001234561, 8) + 0.0005, 8)
    expected_dec3_mb = round(0.002345672, 8)
    assert day_dec3["estimated_cost_usd"] == expected_dec3_total
    assert day_dec3["by_model"]["m/a"] == {
        "prompt_tokens": 150,
        "completion_tokens": 50,
        "estimated_cost_usd": expected_dec3_ma,
    }
    assert day_dec3["by_model"]["m/b"] == {
        "prompt_tokens": 200,
        "completion_tokens": 60,
        "estimated_cost_usd": expected_dec3_mb,
    }

    # Dec 2 combines v2 event (300/100/0.004) + v1 legacy (70/30/0.0015)
    day_dec2 = summary["daily"][-2]
    assert day_dec2["has_data"] is True
    assert day_dec2["prompt_tokens"] == 370
    assert day_dec2["completion_tokens"] == 130
    assert day_dec2["total_tokens"] == 500
    assert day_dec2["estimated_cost_usd"] == 0.0055

    dec_month = [m for m in summary["monthly_totals"] if m["month"] == "2026-12"][0]
    assert dec_month["total_tokens"] == 960
    assert dec_month["estimated_cost_usd"] == round(day_dec3["estimated_cost_usd"] + day_dec2["estimated_cost_usd"], 8)


def test_fetch_usage_summary_get_only_fake_fallback():
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    uid = "test_usage_get_only_user"
    fake = _GetOnlyFakeRedis()
    fake.kv[_day_key(uid, "2026-12-01")] = json.dumps(
        {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "estimated_cost_usd": 0.0001,
            "by_model": {},
        }
    )

    summary = fetch_user_usage_summary(fake, uid, 3, now=now)
    assert summary["includes_legacy_utc_aggregates"] is True
    assert fake.get_calls == 4  # 1 tz + 3 day fallback gets
    by_date = {r["date"]: r for r in summary["daily"]}
    assert by_date["2026-12-01"]["total_tokens"] == 15


def test_fetch_usage_summary_with_isolated_real_redis():
    client = redis.Redis(host="localhost", port=6379, db=7)
    uid = "test_usage_real_redis_user"
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    try:
        accumulate_user_usage_for_request(
            client,
            uid,
            {"m/test": {"input_per_1m_usd": 1.0, "output_per_1m_usd": 2.0}},
            {
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "total_tokens": 1500,
                "by_model": {"m/test": {"prompt_tokens": 1000, "completion_tokens": 500}},
            },
            now=now - timedelta(hours=1),
        )
        client.set(
            _day_key(uid, "2026-11-30"),
            json.dumps(
                {
                    "prompt_tokens": 200,
                    "completion_tokens": 100,
                    "total_tokens": 300,
                    "estimated_cost_usd": 0.0004,
                    "by_model": {},
                }
            ),
        )

        summary = fetch_user_usage_summary(client, uid, 7, now=now)
        assert summary["includes_legacy_utc_aggregates"] is True
        by_date = {r["date"]: r for r in summary["daily"]}
        assert by_date["2026-12-02"]["total_tokens"] == 1500
        assert by_date["2026-11-30"]["total_tokens"] == 300
    finally:
        client.delete(_event_key(uid), _day_key(uid, "2026-11-30"))
        client.close()


def test_usage_summary_endpoint_does_not_block_event_loop(tmp_path: Path):
    usage_api, get_current_user_id = _load_usage_api_module(tmp_path)
    uid = "test_usage_async_user"
    # Each Redis call sleeps 40 ms (3 calls => ~120 ms total in worker thread).
    # If the endpoint ran synchronously on the event loop, concurrent /_ping probes
    # would stall until the full 120 ms completed.
    fake = _CountingFakeRedis(rtt_s=0.04)

    app = FastAPI()
    app.include_router(usage_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: uid

    @app.get("/_test_ping")
    async def _test_ping() -> Dict[str, bool]:
        return {"ok": True}

    prev = redis_clients.redis_client_user
    redis_clients.redis_client_user = fake  # type: ignore[assignment]
    try:

        async def _run() -> tuple[int, int, float, int]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                usage_done = False
                pings_completed = 0
                max_ping_ms = 0.0

                async def _ping_loop() -> None:
                    nonlocal pings_completed, max_ping_ms
                    await asyncio.sleep(0.005)
                    while not usage_done:
                        t0 = time.perf_counter()
                        r = await client.get("/_test_ping")
                        assert r.status_code == 200
                        elapsed = (time.perf_counter() - t0) * 1000.0
                        max_ping_ms = max(max_ping_ms, elapsed)
                        pings_completed += 1
                        await asyncio.sleep(0.005)

                usage_task = asyncio.create_task(client.get("/api/user/usage-summary", params={"days": 90}))
                ping_task = asyncio.create_task(_ping_loop())
                resp = await usage_task
                usage_done = True
                await ping_task
                return resp.status_code, pings_completed, max_ping_ms, sum(fake.counts.values())

        status, pings_completed, max_ping_ms, total_redis_calls = asyncio.run(_run())
        assert status == 200
        assert total_redis_calls == 3
        assert pings_completed >= 3, f"event loop stalled; only {pings_completed} concurrent pings finished"
        assert max_ping_ms < 50.0, f"concurrent ping stalled for {max_ping_ms:.1f}ms"
    finally:
        redis_clients.redis_client_user = prev


def test_fetch_usage_summary_per_event_rounding_matches_original_merge():
    """Boundary-data regression: per-event rounding must match step-by-step _merge_stored_usage.

    Specifically covers sub-1e-8 micro-costs (3 * 4e-9 -> 0.0 vs end-of-day 1e-8;
    2 * 6e-9 -> 2e-8 vs end-of-day 1e-8), half-to-even ties, multi-model interleaving,
    and v2 + v1 legacy day merge.
    """
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
    uid = "test_usage_rounding_boundary"
    fake = _CountingFakeRedis()
    fake.kv[f"user_timezone:{uid}"] = "UTC"

    day_cases = {
        # 3 * 4e-9: per-event rounds to 0.0 each time, whereas end-of-day would round 1.2e-8 -> 1e-8
        "2026-12-02": [
            ("m/micro", 1, 1, 4e-9),
            ("m/micro", 1, 1, 4e-9),
            ("m/micro", 1, 1, 4e-9),
        ],
        # 2 * 6e-9: per-event rounds 6e-9 -> 1e-8 then 1.6e-8 -> 2e-8, whereas end-of-day gives 1e-8
        "2026-12-01": [
            ("m/up", 2, 1, 6e-9),
            ("m/other", 3, 2, 0.001234565),
            ("m/up", 2, 1, 6e-9),
            ("m/other", 1, 1, 0.000000004),
        ],
        # Mixed boundary values + negative delta + legacy merge on same day
        "2026-11-30": [
            ("m/a", 10, 5, 0.123456784),
            ("m/b", 10, 5, 0.123456786),
            ("m/a", 1, 0, -4e-9),
            ("m/a", 1, 0, 5e-9),
        ],
    }

    zset_entries: List[tuple[float, str]] = []
    expected_by_date: Dict[str, Dict[str, Any]] = {}
    for ds, items in day_cases.items():
        ref: Optional[Dict[str, Any]] = None
        base_dt = datetime.fromisoformat(f"{ds}T01:00:00+00:00")
        for idx, (model, pt, ct, cost) in enumerate(items):
            ev_dt = base_dt + timedelta(minutes=idx)
            raw_ev = _make_event(ev_dt.isoformat().replace("+00:00", "Z"), model, pt, ct, cost)
            zset_entries.append((ev_dt.timestamp(), raw_ev))
            ref = _merge_stored_usage(ref, json.loads(raw_ev)["usage"])
        assert ref is not None
        expected_by_date[ds] = ref

    legacy_payload = {
        "prompt_tokens": 5,
        "completion_tokens": 5,
        "total_tokens": 10,
        "estimated_cost_usd": 6e-9,
        "by_model": {"m/a": {"prompt_tokens": 5, "completion_tokens": 5, "estimated_cost_usd": 6e-9}},
    }
    fake.kv[_day_key(uid, "2026-11-30")] = json.dumps(legacy_payload)
    expected_by_date["2026-11-30"] = _merge_stored_usage(expected_by_date["2026-11-30"], legacy_payload)
    fake.zsets[_event_key(uid)] = zset_entries

    summary = fetch_user_usage_summary(fake, uid, 5, now=now)
    assert fake.counts == {"get": 1, "mget": 1, "zrangebyscore": 1}
    actual_by_date = {row["date"]: row for row in summary["daily"]}

    # Explicit sanity check on the exact diverging micro-cost cases
    assert actual_by_date["2026-12-02"]["estimated_cost_usd"] == 0.0
    assert actual_by_date["2026-12-02"]["by_model"]["m/micro"]["estimated_cost_usd"] == 0.0
    assert actual_by_date["2026-12-01"]["by_model"]["m/up"]["estimated_cost_usd"] == 2e-8

    for ds, exp in expected_by_date.items():
        act = actual_by_date[ds]
        assert act["prompt_tokens"] == exp["prompt_tokens"]
        assert act["completion_tokens"] == exp["completion_tokens"]
        assert act["total_tokens"] == exp["total_tokens"]
        assert act["estimated_cost_usd"] == exp["estimated_cost_usd"]
        assert act["by_model"] == exp["by_model"]


def test_usage_summary_fast_decode_dst_timezones_and_stdlib_fallback(monkeypatch):
    """Verify exact parity across DST/non-hour IANA zones, timestamp variants,
    bytes/invalid UTF-8/NaN JSON fallback, and stdlib-only mode (_fast_json_loads=None).
    """
    from agent.usage_system import aggregation as agg

    def _assert_repr_equal(a: Any, b: Any) -> None:
        assert type(a) is type(b)
        if isinstance(a, dict):
            assert set(a.keys()) == set(b.keys())
            for k in a:
                _assert_repr_equal(a[k], b[k])
        elif isinstance(a, list):
            assert len(a) == len(b)
            for x, y in zip(a, b):
                _assert_repr_equal(x, y)
        elif isinstance(a, float):
            assert repr(a) == repr(b)
        else:
            assert a == b

    # Spring-forward & fall-back DST boundaries + half-hour / 30-min DST zones
    now = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)
    uid = "test_usage_edge_parity"
    tz_cases = ["America/Los_Angeles", "Asia/Kolkata", "Australia/Lord_Howe", "Asia/Shanghai"]

    mixed_events: List[tuple[float, Any]] = [
        # Canonical UTC Z (fast path)
        (now.timestamp() - 3600, _make_event("2026-11-01T08:30:00Z", "m/a", 120, 40, 0.000123456)),
        # Fractional seconds UTC Z as bytes (fast orjson bytes path)
        (now.timestamp() - 3500, _make_event("2026-11-01T09:15:00.123456Z", "m/b", 80, 20, 0.000654321).encode("utf-8")),
        # Leading/trailing whitespace UTC Z (triggers fallback to parse_instant)
        (now.timestamp() - 3400, _make_event("  2026-11-01T10:00:00Z  ", "m/a", 50, 10, 0.000000006)),
        # Lowercase z (fallback to parse_instant)
        (now.timestamp() - 3300, _make_event("2026-11-01T11:00:00z", "m/a", 30, 10, 0.000000006)),
        # Explicit offset +05:30 (fallback to parse_instant)
        (now.timestamp() - 3200, _make_event("2026-11-01T23:45:00+05:30", "m/b", 40, 15, 0.001111115)),
        # Legacy naive Shanghai timestamp (fallback to parse_instant)
        (now.timestamp() - 3100, _make_event("2026-11-02T00:10:00", "m/c", 25, 5, 0.000222224)),
        # Numeric Unix epoch seconds & milliseconds (fallback to parse_instant)
        (now.timestamp() - 3000, json.dumps({"at": int(now.timestamp()) - 3000, "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "estimated_cost_usd": 0.0001, "by_model": {"m/e": {"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost_usd": 0.0001}}}})),
        (now.timestamp() - 2900, json.dumps({"at": (int(now.timestamp()) - 2900) * 1000, "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15, "estimated_cost_usd": 0.0002, "by_model": {"m/e": {"prompt_tokens": 12, "completion_tokens": 3, "estimated_cost_usd": 0.0002}}}})),
        # Invalid UTF-8 bytes in id (orjson rejects -> stdlib decode("utf-8", errors="replace") succeeds!)
        (now.timestamp() - 2800, b'{"id":"bad-\xff","at":"2026-11-01T12:00:00Z","usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10,"estimated_cost_usd":0.0003,"by_model":{"m/u":{"prompt_tokens":7,"completion_tokens":3,"estimated_cost_usd":0.0003}}}}'),
        # Non-dict JSON, corrupt JSON, invalid dates, bool timestamp -> all silently skipped
        (now.timestamp() - 2700, "[1, 2, 3]"),
        (now.timestamp() - 2600, "{corrupt"),
        (now.timestamp() - 2500, ""),
        (now.timestamp() - 2400, b""),
        (now.timestamp() - 2300, json.dumps({"at": "not-a-dateZ", "usage": {"prompt_tokens": 99}})),
        (now.timestamp() - 2200, json.dumps({"at": True, "usage": {"prompt_tokens": 99}})),
    ]

    for tz_name in tz_cases:
        fake = _CountingFakeRedis()
        fake.kv[f"user_timezone:{uid}"] = tz_name
        fake.zsets[_event_key(uid)] = list(mixed_events)

        out_fast = fetch_user_usage_summary(fake, uid, 5, now=now)
        # Force stdlib-only path (_fast_json_loads = None) and verify bit-for-bit repr parity
        with monkeypatch.context() as mp:
            mp.setattr(agg, "_fast_json_loads", None)
            out_stdlib = fetch_user_usage_summary(fake, uid, 5, now=now)
        _assert_repr_equal(out_fast, out_stdlib)
        # Confirm invalid UTF-8 bytes event was preserved on both paths
        models_seen = {m for row in out_fast["daily"] for m in row["by_model"]}
        assert {"m/a", "m/b", "m/c", "m/e", "m/u"}.issubset(models_seen)


def test_usage_summary_orjson_huge_integers_float_boundaries_and_extreme_dates(monkeypatch):
    """Guard against orjson silently promoting JSON integers outside [-2^63, 2^64-1]
    to float, and verify extreme dates (0001/9999) + subnormal/midpoint floats match stdlib.
    """
    from agent.usage_system import aggregation as agg

    now = datetime(2026, 12, 2, 16, 30, 0, tzinfo=timezone.utc)
    uid = "test_usage_huge_int_guard"
    huge_pos = (1 << 64) + 17       # > uint64 max
    huge_neg = -(1 << 63) - 9       # < int64 min
    huge_big = 10**25 + 123456789

    events: List[tuple[float, str]] = [
        # Single-model event with huge int in top-level AND by_model
        (now.timestamp() - 7200, json.dumps({
            "id": "h1", "at": "2026-12-02T10:00:00Z",
            "usage": {
                "prompt_tokens": huge_pos, "completion_tokens": 5, "total_tokens": huge_pos + 5,
                "estimated_cost_usd": 0.123456785,
                "by_model": {"m/huge1": {"prompt_tokens": huge_pos, "completion_tokens": 5, "estimated_cost_usd": 0.123456785}},
            },
        })),
        # Single-model event with normal top-level tokens, huge int ONLY in by_model
        (now.timestamp() - 7100, json.dumps({
            "id": "h1b", "at": "2026-12-02T10:05:00Z",
            "usage": {
                "prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5,
                "estimated_cost_usd": 5e-9,
                "by_model": {"m/huge1b": {"prompt_tokens": huge_pos, "completion_tokens": huge_neg, "estimated_cost_usd": 5e-9}},
            },
        })),
        # Multi-model event with huge int ONLY in second by_model entry
        (now.timestamp() - 7000, json.dumps({
            "id": "h2", "at": "2026-12-02T11:00:00Z",
            "usage": {
                "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12,
                "estimated_cost_usd": 6e-9,
                "by_model": {
                    "m/ok": {"prompt_tokens": 10, "completion_tokens": 2, "estimated_cost_usd": 6e-9},
                    "m/huge2": {"prompt_tokens": huge_big, "completion_tokens": huge_neg, "estimated_cost_usd": 5e-324},
                },
            },
        })),
        # Extreme boundary dates (0001-01-01 & 9999-12-31 OverflowError in non-UTC zones -> skipped identically)
        (now.timestamp() - 6900, json.dumps({"id": "e1", "at": "0001-01-01T00:00:00Z", "usage": {"prompt_tokens": 1, "estimated_cost_usd": 0.1}})),
        (now.timestamp() - 6800, json.dumps({"id": "e2", "at": "9999-12-31T23:59:59.999999Z", "usage": {"prompt_tokens": 1, "estimated_cost_usd": 0.1}})),
    ]

    for tz_name in ("Asia/Shanghai", "America/Los_Angeles", "Pacific/Chatham", "Etc/GMT+12"):
        fake = _CountingFakeRedis()
        fake.kv[f"user_timezone:{uid}"] = tz_name
        fake.kv[_day_key(uid, "2026-12-01")] = json.dumps({
            "prompt_tokens": huge_big, "completion_tokens": 1, "total_tokens": huge_big + 1,
            "estimated_cost_usd": 0.000000015,
            "by_model": {"m/leg": {"prompt_tokens": huge_big, "completion_tokens": 1, "estimated_cost_usd": 0.000000015}},
        })
        fake.zsets[_event_key(uid)] = list(events)

        out_fast = fetch_user_usage_summary(fake, uid, 5, now=now)
        with monkeypatch.context() as mp:
            mp.setattr(agg, "_fast_json_loads", None)
            out_stdlib = fetch_user_usage_summary(fake, uid, 5, now=now)

        assert out_fast == out_stdlib
        all_models = {m: v for row in out_fast["daily"] for m, v in row["by_model"].items()}
        assert all_models["m/leg"]["prompt_tokens"] == huge_big
        assert all_models["m/huge1"]["prompt_tokens"] == huge_pos
        assert all_models["m/huge1b"]["prompt_tokens"] == huge_pos
        assert all_models["m/huge1b"]["completion_tokens"] == huge_neg
        assert all_models["m/huge2"]["prompt_tokens"] == huge_big
        assert all_models["m/huge2"]["completion_tokens"] == huge_neg


def test_usage_summary_memoryview_neg_zero_deep_nesting_and_orjson_absent_import():
    """Verify exact stdlib parity for memoryview rejection, -0.0 sign bits, deep JSON
    nesting without RecursionError, and fresh module import when orjson is absent.
    """
    import math
    import subprocess
    from agent.usage_system import aggregation as agg

    # 1) memoryview must be rejected just like stdlib json.loads (never decoded via orjson)
    assert agg._decode_json(memoryview(b'{"a":1}')) is None
    now = datetime(2026, 12, 2, 16, 30, 0, tzinfo=timezone.utc)
    fake = _CountingFakeRedis()
    fake.kv["user_timezone:u_mv"] = "UTC"
    fake.kv[_day_key("u_mv", "2026-12-01")] = memoryview(b'{"prompt_tokens":77,"estimated_cost_usd":0.7}')  # type: ignore[assignment]
    fake.zsets[_event_key("u_mv")] = [
        (now.timestamp() - 60, memoryview(b'{"at":"2026-12-02T10:00:00Z","usage":{"prompt_tokens":99,"estimated_cost_usd":0.1}}')),  # type: ignore[list-item]
    ]
    summary_mv = fetch_user_usage_summary(fake, "u_mv", 3, now=now)
    assert all(not row["has_data"] for row in summary_mv["daily"])
    assert summary_mv["includes_legacy_utc_aggregates"] is False

    # 2) -0.0 sign-bit parity when target starts with -0.0 and delta has -0.0
    row = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "estimated_cost_usd": -0.0, "by_model": {}}
    agg._accumulate_stored_usage_in_place(row, {"estimated_cost_usd": -0.0}, round_step=False)
    assert math.copysign(1.0, row["estimated_cost_usd"]) == 1.0

    # 3) Deeply nested JSON in legacy record does not hit RecursionError in iterative guard
    deep_raw = '{"extra":' + "[" * 950 + "1" + "]" * 950 + ',"prompt_tokens":4,"estimated_cost_usd":0.01}'
    decoded_deep = agg._decode_json(deep_raw)
    assert decoded_deep is not None and decoded_deep["prompt_tokens"] == 4

    # 4) Fresh-import subprocess with orjson absent (ImportError branch) matches orjson-enabled output
    probe_code = """
import json, sys
sys.modules["orjson"] = None
from datetime import datetime, timezone
from agent.usage_system import aggregation as agg
assert agg._fast_json_loads is None
now = datetime(2026, 12, 2, 16, 30, 0, tzinfo=timezone.utc)
huge = (1 << 64) + 17
class _R:
    def get(self, k): return "America/Los_Angeles" if "timezone" in k else None
    def mget(self, ks): return [json.dumps({"prompt_tokens": huge, "estimated_cost_usd": 0.000000015}) if k.endswith("2026-12-01") else None for k in ks]
    def zrangebyscore(self, k, lo, hi):
        return [
            json.dumps({"at": "2026-12-02T10:00:00Z", "usage": {"prompt_tokens": huge, "completion_tokens": 3, "total_tokens": huge + 3, "estimated_cost_usd": 0.123456785, "by_model": {"m/a": {"prompt_tokens": huge, "completion_tokens": 3, "estimated_cost_usd": 0.123456785}}}}),
            memoryview(b'{"at":"2026-12-02T10:00:00Z","usage":{"prompt_tokens":5}}'),
        ]
out = agg.fetch_user_usage_summary(_R(), "u_sub", 3, now=now)
print(json.dumps(out, sort_keys=True))
"""
    backend_dir = str(Path(__file__).resolve().parents[1])
    fw_src = str(Path(__file__).resolve().parents[1] / "flops_agent" / "src")
    env_py = {"PYTHONPATH": f"{backend_dir}:{fw_src}"}
    res_no_orjson = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True, text=True, check=True, env=env_py,
    )
    res_with_orjson = subprocess.run(
        [sys.executable, "-c", probe_code.replace('sys.modules["orjson"] = None\n', "").replace("assert agg._fast_json_loads is None", "assert agg._fast_json_loads is not None")],
        capture_output=True, text=True, check=True, env=env_py,
    )
    assert res_no_orjson.stdout == res_with_orjson.stdout
