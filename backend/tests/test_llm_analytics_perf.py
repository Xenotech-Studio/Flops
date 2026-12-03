"""Isolated synthetic-SQLite differential parity and edge-case tests for admin_system.llm_analytics."""
from __future__ import annotations

import json
import math
import random
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, DefaultDict, Dict, List, Mapping, Optional, Tuple, cast

from infra.time_policy import DEFAULT_USER_TIME_ZONE, normalize_time_zone, parse_instant, zone_for
from subsystems.admin_system import llm_analytics


def _layer_value(estimate: Dict[str, Any], group: str, name: str) -> float:
    source: Mapping[str, Any] = estimate if group == "root" else cast(
        Mapping[str, Any], estimate.get(group) if isinstance(estimate.get(group), dict) else {}
    )
    return llm_analytics._number(source.get(name)) or 0.0


def _legacy_number(value: Any) -> Optional[float]:
    try:
        answer = float(value)
    except (TypeError, ValueError):
        return None
    return answer if math.isfinite(answer) else None


def _legacy_percentile(values: List[float], fraction: float) -> Optional[float]:
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * fraction) - 1))]


def _legacy_message_timestamp(message: Dict[str, Any]) -> Optional[float]:
    for key in ("created_at", "timestamp", "updated_at"):
        value = message.get(key)
        numeric = _legacy_number(value)
        if numeric is not None and numeric > 1_000_000_000:
            try:
                return parse_instant(numeric).timestamp()
            except (ValueError, OSError, OverflowError):
                pass
        if isinstance(value, str):
            try:
                return parse_instant(value).timestamp()
            except (ValueError, OSError, OverflowError):
                pass
    return None


def _legacy_aggregate(
    conn: sqlite3.Connection,
    days: int,
    model_filter: str,
    progress_callback: Optional[Callable[[int, Optional[int], int, int, bool], None]] = None,
    *,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Exact pre-optimization reference implementation of llm_analytics._aggregate."""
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
    layer_totals: DefaultDict[str, float] = defaultdict(float)
    daily: DefaultDict[str, DefaultDict[str, float]] = defaultdict(lambda: defaultdict(float))
    model_rows: DefaultDict[str, Dict[str, Any]] = defaultdict(llm_analytics._new_model_row)
    available_models: set[str] = set()

    try:
        scan_total_estimate = int(
            conn.execute(
                "SELECT COUNT(*) FROM messages WHERE is_canonical = 1 AND metadata_json LIKE '%\"llm\"%'"
            ).fetchone()[0]
        )
    except Exception:
        scan_total_estimate = None
    scanned_keys = 0
    if progress_callback:
        progress_callback(scanned_keys, scan_total_estimate, all_llm, in_range_llm, False)

    cur = conn.execute(
        "SELECT metadata_json, created_at FROM messages "
        "WHERE is_canonical = 1 AND metadata_json LIKE '%\"llm\"%'"
    )
    while True:
        rows = cur.fetchmany(llm_analytics._SCAN_COUNT)
        if not rows:
            break
        for offset in range(0, len(rows), llm_analytics._MGET_BATCH):
            batch = rows[offset : offset + llm_analytics._MGET_BATCH]
            for raw in (
                '{"metadata":' + (mj or "null") + ',"created_at":' + json.dumps(ca) + "}"
                for (mj, ca) in batch
            ):
                if not raw:
                    continue
                try:
                    decoded = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(decoded, dict):
                    continue
                metadata_raw = decoded.get("metadata")
                if not isinstance(metadata_raw, dict):
                    continue
                llm_raw = metadata_raw.get("llm")
                if not isinstance(llm_raw, dict):
                    continue
                all_llm += 1
                timestamp = _legacy_message_timestamp(decoded)
                if timestamp is None or timestamp < start_ts:
                    continue
                model = llm_analytics._market_model(llm_raw.get("model"))
                available_models.add(model)
                if model_filter and model != model_filter:
                    continue
                in_range_llm += 1
                day = datetime.fromtimestamp(timestamp, local_zone).strftime("%Y-%m-%d")
                row = model_rows[model]
                row["requests"] += 1
                daily[day]["requests"] += 1
                prompt = _legacy_number(llm_raw.get("prompt_tokens")) or 0.0
                cached = _legacy_number(llm_raw.get("cached_tokens")) or 0.0
                prompt_total += prompt
                cached_total += cached
                row["prompt"] += prompt
                row["cached"] += cached
                daily[day]["prompt_tokens"] += prompt
                daily[day]["cached_tokens"] += cached
                ttft = _legacy_number(llm_raw.get("time_to_first_token_ms"))
                if ttft is not None:
                    ttft_values.append(ttft)
                    row["ttft"].append(ttft)
                    daily[day]["ttft_sum"] += ttft
                    daily[day]["ttft_count"] += 1

                estimate_raw = llm_raw.get("context_token_estimate_v1")
                if not isinstance(estimate_raw, dict):
                    continue
                telemetry_count += 1
                row["telemetry_requests"] += 1
                daily[day]["telemetry_requests"] += 1
                for group, name in llm_analytics._LAYER_PATHS:
                    layer_totals[f"{group}.{name}"] += _layer_value(estimate_raw, group, name)
                total = _legacy_number(estimate_raw.get("estimate_total"))
                if prompt > 0 and total is not None:
                    residual = prompt - total
                    relative = (total - prompt) / prompt
                    residuals.append(residual)
                    relative_errors.append(relative)
                    row["residuals"].append(residual)
                    row["relative_errors"].append(relative)
                    daily[day]["residual_sum"] += residual
                    daily[day]["residual_count"] += 1
            scanned_keys += len(batch)
            if progress_callback:
                progress_callback(scanned_keys, scan_total_estimate, all_llm, in_range_llm, False)

    if progress_callback:
        progress_callback(scanned_keys, scan_total_estimate, all_llm, in_range_llm, True)

    budget_total = sum(layer_totals.values())
    budget = []
    for group, name in llm_analytics._LAYER_PATHS:
        key = f"{group}.{name}"
        value = layer_totals[key]
        budget.append(
            {
                "key": key,
                "group": "wire_overhead" if group == "root" and name == "wire_overhead_estimate" else group,
                "name": name,
                "tokens": round(value),
                "share": llm_analytics._round(value / budget_total if budget_total else 0.0, 5),
            }
        )

    dates = [(start + timedelta(days=index)).strftime("%Y-%m-%d") for index in range(days + 1)]
    trends = []
    for day in dates:
        item = daily[day]
        trends.append(
            {
                "date": day,
                "requests": int(item["requests"]),
                "prompt_tokens": round(item["prompt_tokens"]),
                "cache_hit_rate": llm_analytics._round(
                    item["cached_tokens"] / item["prompt_tokens"] if item["prompt_tokens"] else 0.0, 5
                ),
                "avg_ttft_ms": llm_analytics._round(item["ttft_sum"] / item["ttft_count"] if item["ttft_count"] else None),
                "avg_provider_minus_estimate": llm_analytics._round(
                    item["residual_sum"] / item["residual_count"] if item["residual_count"] else None
                ),
            }
        )
    models = []
    for model, row in model_rows.items():
        requests = row["requests"]
        models.append(
            {
                "model": model,
                "family": llm_analytics._family(model),
                "requests": requests,
                "telemetry_requests": row["telemetry_requests"],
                "avg_prompt_tokens": llm_analytics._round(row["prompt"] / requests if requests else 0),
                "cache_hit_rate": llm_analytics._round(row["cached"] / row["prompt"] if row["prompt"] else 0),
                "ttft_p50_ms": llm_analytics._round(_legacy_percentile(row["ttft"], 0.5)),
                "ttft_p90_ms": llm_analytics._round(_legacy_percentile(row["ttft"], 0.9)),
                "relative_error_p50": llm_analytics._round(_legacy_percentile(row["relative_errors"], 0.5), 5),
                "relative_error_p90": llm_analytics._round(_legacy_percentile(row["relative_errors"], 0.9), 5),
                "provider_minus_estimate_p50": llm_analytics._round(_legacy_percentile(row["residuals"], 0.5)),
            }
        )
    models.sort(key=lambda item: (-item["avg_prompt_tokens"] * item["requests"], item["model"]))
    return {
        "range": {
            "days": days,
            "start": start.isoformat(),
            "end": current.isoformat(),
            "model": model_filter or None,
            "time_zone": time_zone,
        },
        "overview": {
            "requests": in_range_llm,
            "telemetry_requests": telemetry_count,
            "telemetry_coverage": llm_analytics._round(telemetry_count / in_range_llm if in_range_llm else 0.0, 5),
            "prompt_tokens": round(prompt_total),
            "cached_tokens": round(cached_total),
            "cache_hit_rate": llm_analytics._round(cached_total / prompt_total if prompt_total else 0.0, 5),
            "ttft_avg_ms": llm_analytics._round(sum(ttft_values) / len(ttft_values) if ttft_values else None),
            "ttft_p50_ms": llm_analytics._round(_legacy_percentile(ttft_values, 0.5)),
            "ttft_p90_ms": llm_analytics._round(_legacy_percentile(ttft_values, 0.9)),
        },
        "accuracy": {
            "samples": len(relative_errors),
            "provider_minus_estimate_mean": llm_analytics._round(sum(residuals) / len(residuals) if residuals else None),
            "provider_minus_estimate_p50": llm_analytics._round(_legacy_percentile(residuals, 0.5)),
            "provider_minus_estimate_p90": llm_analytics._round(_legacy_percentile(residuals, 0.9)),
            "relative_error_mean": llm_analytics._round(
                sum(relative_errors) / len(relative_errors) if relative_errors else None, 5
            ),
            "relative_error_p50": llm_analytics._round(_legacy_percentile(relative_errors, 0.5), 5),
            "relative_error_p90": llm_analytics._round(_legacy_percentile(relative_errors, 0.9), 5),
        },
        "budget": budget,
        "trends": trends,
        "models": models,
        "available_models": sorted(available_models),
        "scan": {"all_llm_records_seen": all_llm, "cache_ttl_seconds": llm_analytics._CACHE_TTL_SECONDS},
    }


def _make_memory_db(rows: List[Tuple[int, Any, Any]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, is_canonical INTEGER, metadata_json TEXT, created_at)")
    conn.executemany("INSERT INTO messages (is_canonical, metadata_json, created_at) VALUES (?, ?, ?)", rows)
    conn.commit()
    return conn


def test_llm_analytics_edge_cases_timezones_and_progress(monkeypatch):
    now = datetime(2026, 11, 2, 12, 0, 0, tzinfo=timezone.utc)  # spans US DST fall-back (2026-11-01)
    start_exact = (now - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    just_before = (now - timedelta(days=7, seconds=1)).isoformat().replace("+00:00", "Z")

    rows: List[Tuple[int, Any, Any]] = [
        # Exact window start boundary (included)
        (1, json.dumps({"llm": {"model": "steven:deepseek/deepseek-v3", "prompt_tokens": 1000, "cached_tokens": 250, "time_to_first_token_ms": 123.456}}), start_exact),
        # 1 second before start (counted in all_llm, excluded from in_range)
        (1, json.dumps({"llm": {"model": "steven:deepseek/deepseek-v3", "prompt_tokens": 9999}}), just_before),
        # Non-canonical orphan (ignored completely)
        (0, json.dumps({"llm": {"model": "orphan/model", "prompt_tokens": 8888}}), now.isoformat()),
        # Legacy naive Shanghai ISO & lowercase z & explicit offset
        (1, json.dumps({"llm": {"model": "zhipu/glm-4.5", "prompt_tokens": "2000", "cached_tokens": "500", "time_to_first_token_ms": "300.5", "context_token_estimate_v1": {"estimate_total": 1950, "system": {"soul": 300, "memory": "bad"}, "history": {"user": 400}, "tools_schema": 100, "wire_overhead_estimate": 50}}}), "2026-11-01 09:15:00"),
        (1, json.dumps({"llm": {"model": "openai/gpt-5-mini", "prompt_tokens": 0, "cached_tokens": 0, "context_token_estimate_v1": {"estimate_total": 100, "system": "not-dict", "history": None}}}), "2026-11-01T08:30:00z"),
        (1, json.dumps({"llm": {"model": "openai/gpt-5-mini", "prompt_tokens": 500, "cached_tokens": 100, "time_to_first_token_ms": 200, "context_token_estimate_v1": {"estimate_total": 520, "system": {"skills": 80}, "history": {"images": 120}}}}), "2026-11-01T01:30:00-07:00"),
        # Numeric epoch seconds, ms, and string epoch
        (1, json.dumps({"llm": {"model": "anthropic/claude", "prompt_tokens": 1500, "cached_tokens": 750, "time_to_first_token_ms": 400}}), int((now - timedelta(days=2)).timestamp())),
        (1, json.dumps({"llm": {"model": "anthropic/claude", "prompt_tokens": 1600, "cached_tokens": 800, "time_to_first_token_ms": 450}}), int((now - timedelta(days=1)).timestamp() * 1000)),
        (1, json.dumps({"llm": {"model": "anthropic/claude", "prompt_tokens": 1700, "cached_tokens": 850}}), str(int((now - timedelta(days=3)).timestamp()))),
        # Invalid/corrupt timestamps & metadata
        (1, json.dumps({"llm": {"model": "bad/ts1", "prompt_tokens": 100}}), None),
        (1, json.dumps({"llm": {"model": "bad/ts2", "prompt_tokens": 100}}), ""),
        (1, json.dumps({"llm": {"model": "bad/ts3", "prompt_tokens": 100}}), "2026-02-30T00:00:00Z"),
        (1, json.dumps({"llm": {"model": "bad/ts4", "prompt_tokens": 100}}), 1e30),
        (1, json.dumps({"llm": {"model": "bad/ts5", "prompt_tokens": 100}}), 12345),  # <= 1e9 numeric
        (1, '{"llm": invalid', now.isoformat()),
        (1, '["llm"]', now.isoformat()),
        (1, '{"llm": null}', now.isoformat()),
        (1, '{"llm": "string"}', now.isoformat()),
        (1, None, now.isoformat()),
        (1, "", now.isoformat()),
    ]
    conn = _make_memory_db(rows)
    monkeypatch.setattr(llm_analytics, "get_conn", lambda: conn)

    for tz in ("Asia/Shanghai", "America/Los_Angeles", "Asia/Kolkata", "Asia/Kathmandu", "UTC", "Invalid/Zone"):
        for model_filter in ("", "deepseek/deepseek-v3", "openai/gpt-5-mini", "nonexistent"):
            leg_events: List[Tuple[Any, ...]] = []
            new_events: List[Tuple[Any, ...]] = []
            expected = _legacy_aggregate(
                conn, 7, model_filter, progress_callback=lambda *a: leg_events.append(a), time_zone=tz, now=now
            )
            actual = llm_analytics._aggregate(
                None, 7, model_filter, progress_callback=lambda *a: new_events.append(a), time_zone=tz, now=now
            )
            assert actual == expected, f"parity mismatch tz={tz} filter={model_filter}"
            assert new_events == leg_events, f"progress mismatch tz={tz} filter={model_filter}"

    # Verify unused SELECT COUNT(*) is skipped when progress_callback is None
    queries: List[str] = []

    class _RecordingConn:
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            queries.append(sql)
            return conn.execute(sql, *args, **kwargs)

    monkeypatch.setattr(llm_analytics, "get_conn", lambda: _RecordingConn())
    out_no_cb = llm_analytics._aggregate(None, 7, "", progress_callback=None, time_zone="UTC", now=now)
    assert out_no_cb == _legacy_aggregate(conn, 7, "", progress_callback=None, time_zone="UTC", now=now)
    assert len(queries) == 1 and "COUNT(*)" not in queries[0]


def test_llm_analytics_seeded_fuzz_parity(monkeypatch):
    rng = random.Random(20261202)
    now = datetime(2026, 12, 2, 18, 0, 0, tzinfo=timezone.utc)
    models = ["owner:deepseek/v3", "zhipu/glm-4.5", "openai/gpt-5-mini", "claude-sonnet", None]
    tzs = ["Asia/Shanghai", "America/Los_Angeles", "Europe/London", "Asia/Kolkata", "UTC"]

    for trial in range(25):
        n_rows = rng.randint(0, 120)
        rows: List[Tuple[int, Any, Any]] = []
        for _ in range(n_rows):
            canonical = 1 if rng.random() > 0.1 else 0
            kind = rng.random()
            if kind < 0.08:
                mj: Any = '{"llm": broken'
            elif kind < 0.14:
                mj = json.dumps({"llm": None})
            else:
                llm: Dict[str, Any] = {
                    "model": rng.choice(models),
                    "prompt_tokens": rng.choice([0, rng.randint(50, 5000), str(rng.randint(50, 2000)), None]),
                    "cached_tokens": rng.choice([0, rng.randint(0, 1000), None]),
                    "time_to_first_token_ms": rng.choice([round(rng.uniform(50, 1500), 2), None, "bad"]),
                }
                if rng.random() < 0.7:
                    llm["context_token_estimate_v1"] = {
                        "estimate_total": rng.choice([rng.randint(50, 5000), None]),
                        "system": {"soul": rng.randint(0, 300), "skills": rng.randint(0, 200)},
                        "history": {"user": rng.randint(0, 500), "tool_results": rng.randint(0, 400)},
                        "tools_schema": rng.randint(0, 300),
                        "wire_overhead_estimate": rng.randint(0, 50),
                    }
                mj = json.dumps({"llm": llm})

            age_min = rng.randint(0, 20 * 24 * 60)
            dt = now - timedelta(minutes=age_min)
            ts_kind = rng.randint(0, 5)
            if ts_kind == 0:
                ca: Any = dt.isoformat().replace("+00:00", "Z")
            elif ts_kind == 1:
                ca = dt.strftime("%Y-%m-%d %H:%M:%S")
            elif ts_kind == 2:
                ca = int(dt.timestamp())
            elif ts_kind == 3:
                ca = int(dt.timestamp() * 1000)
            elif ts_kind == 4:
                ca = str(int(dt.timestamp()))
            else:
                ca = rng.choice([None, "", "garbage"])
            rows.append((canonical, mj, ca))

        conn = _make_memory_db(rows)
        monkeypatch.setattr(llm_analytics, "get_conn", lambda c=conn: c)
        days = rng.choice([1, 7, 14, 31])
        tz = rng.choice(tzs)
        filt = rng.choice(["", "deepseek/v3", "glm-4.5"])
        assert llm_analytics._aggregate(None, days, filt, time_zone=tz, now=now) == _legacy_aggregate(
            conn, days, filt, time_zone=tz, now=now
        ), f"fuzz trial {trial} failed"


def test_llm_analytics_submicrosecond_boundary_and_corrupt_json_robustness(monkeypatch):
    # Counterexample that broke 15-minute floor bucketing:
    # 1700006399.9999998 rounds UP to 2023-11-15T00:00:00Z in datetime.fromtimestamp,
    # whereas 1700006000.0 is 2023-11-14T23:53:20Z (both had int(ts // 900) == 1888895).
    now = datetime(2023, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
    meta_a = json.dumps({"llm": {"model": "openai/gpt-5", "prompt_tokens": 100}})
    meta_b = json.dumps({"llm": {"model": "openai/gpt-5", "prompt_tokens": 200}})
    for pair in (
        [(1, meta_a, 1700006399.9999998), (1, meta_b, 1700006000.0)],
        [(1, meta_b, 1700006000.0), (1, meta_a, 1700006399.9999998)],
    ):
        conn = _make_memory_db(pair)
        monkeypatch.setattr(llm_analytics, "get_conn", lambda c=conn: c)
        actual = llm_analytics._aggregate(None, 2, "", time_zone="UTC", now=now)
        expected = _legacy_aggregate(conn, 2, "", time_zone="UTC", now=now)
        assert actual == expected
        by_date = {t["date"]: t["prompt_tokens"] for t in actual["trends"]}
        assert by_date["2023-11-14"] == 200
        assert by_date["2023-11-15"] == 100

    # Historical Shanghai DST gap/fold (1986) & comprehensive _created_at_timestamp parity
    ts_cases = [
        True, False, 0, -1, 1e9, 1e9 + 1, 1_700_000_000, 1_700_000_000.5, 1_700_000_000_123,
        100_000_000_000 - 1, 100_000_000_000, 1e20, 1e30, float("nan"), float("inf"), float("-inf"),
        "nan", "inf", "-inf", "1e10", "1.7e+9", "1.70e+0009", "1.5e-10000", "1700000000",
        "+1700000000", " 1700000000 ", "1700000000.9999998", "1700000000000", "-1700000000",
        "2026-12-02", "2026-12-02 10:00:00", "2026-12-02T10:00:00Z", "2026-12-02T10:00:00z",
        "2026-12-02T10:00:00+00:00", "2026-12-02T10:00:00+08:00", "2026-12-02T10:00:00-05:30",
        "2026-12-02T10:00:00+00:00Z", "1986-05-04T02:30:00", "1986-09-14T01:30:00",
        "0001-01-01T00:00:00Z", "9999-12-31T23:59:59Z", "2026-02-30T00:00:00Z",
        "1234-567890", "", "   ", None, [], {},
    ]
    for val in ts_cases:
        assert llm_analytics._created_at_timestamp(val) == _legacy_message_timestamp({"created_at": val})

    # Malformed trailing-fragment metadata_json is strictly rejected by direct json.loads
    bad_conn = _make_memory_db([(1, '{"llm":{"model":"m1"}}, "injected": 1', now.isoformat())])
    monkeypatch.setattr(llm_analytics, "get_conn", lambda: bad_conn)
    bad_res = llm_analytics._aggregate(None, 2, "", time_zone="UTC", now=now)
    assert bad_res["scan"]["all_llm_records_seen"] == 0
    assert bad_res["overview"]["requests"] == 0
