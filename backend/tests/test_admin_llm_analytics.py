import json
import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from subsystems.admin_system import llm_analytics
from subsystems.admin_system.llm_analytics import _aggregate


@pytest.fixture
def analytics_db(monkeypatch):
    # 每个用例显式持有全新的内存库；不依赖环境变量或其他测试的导入顺序。
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE messages (
            created_at REAL NOT NULL,
            metadata_json TEXT,
            is_canonical INTEGER NOT NULL,
            content TEXT
        )
    """)
    monkeypatch.setattr(llm_analytics, "get_conn", lambda: conn)
    try:
        yield conn
    finally:
        conn.close()


def _seed(conn, records):
    """只向调用方提供的内存库添加统计样本，不清空任何表。"""
    assert conn.execute("PRAGMA database_list").fetchall() == [(0, "main", "")]
    conn.executemany(
        "INSERT INTO messages (created_at, metadata_json, is_canonical, content) "
        "VALUES (?, ?, ?, ?)",
        [(rec["created_at"], json.dumps(rec["metadata"]),
          rec.get("is_canonical", 1), rec.get("content")) for rec in records],
    )


class _FakeRedis:
    def __init__(self, values):
        self._values = values

    def scan(self, cursor=0, match=None, count=None):
        return 0, list(self._values)

    def mget(self, keys):
        return [self._values[k] for k in keys]


class _CachingFakeRedis(_FakeRedis):
    def __init__(self, values):
        super().__init__(values)
        self.cache = {}

    def get(self, key):
        return self.cache.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.cache:
            return False
        self.cache[key] = value
        return True

    def delete(self, key):
        self.cache.pop(key, None)


def test_aggregate_llm_analytics_only_returns_numeric_rollups(analytics_db):
    now = datetime.now(timezone(timedelta(hours=8))).timestamp()
    record = {
        "created_at": now,
        "content": "this must never be returned",
        "metadata": {"llm": {
            "model": "owner:deepseek/example",
            "prompt_tokens": 1000,
            "cached_tokens": 100,
            "time_to_first_token_ms": 250,
            "context_token_estimate_v1": {
                "estimate_total": 900,
                "system": {"soul": 10, "memory": 20, "platform": 30, "runtime": 40, "skills": 50},
                "tools_schema": 60,
                "history": {"user": 70, "assistant_text": 80, "assistant_reasoning": 90, "tool_calls": 100, "tool_results": 110, "summary": 120, "images": 130},
                "wire_overhead_estimate": 140,
            },
        }},
    }
    _seed(analytics_db, [{"created_at": record["created_at"], "metadata": record["metadata"],
            "content": record["content"]}])
    result = _aggregate(None, 1, "")

    assert result["overview"]["requests"] == 1
    assert result["overview"]["telemetry_coverage"] == 1.0
    assert result["accuracy"]["provider_minus_estimate_p50"] == 100
    assert result["models"][0]["model"] == "deepseek/example"
    assert result["available_models"] == ["deepseek/example"]
    assert sum(row["tokens"] for row in result["budget"]) == 1050
    assert "this must never be returned" not in json.dumps(result)


def test_available_models_is_not_narrowed_by_the_active_model_filter(analytics_db):
    now = datetime.now(timezone(timedelta(hours=8))).timestamp()
    def record(model):
        return {"created_at": now, "metadata": {"llm": {"model": model, "prompt_tokens": 10}}}

    _seed(analytics_db, [record("owner:deepseek/example"), record("owner:zhipu/example")])
    result = _aggregate(None, 1, "deepseek/example")

    assert [row["model"] for row in result["models"]] == ["deepseek/example"]
    assert result["available_models"] == ["deepseek/example", "zhipu/example"]


def test_aggregate_reports_real_processed_key_progress(analytics_db):
    now = datetime.now(timezone(timedelta(hours=8))).timestamp()
    progress = []
    _seed(analytics_db, [
        {"created_at": now, "metadata": {"llm": {"model": "m"}}},
        {"created_at": now, "metadata": {"llm": {"model": "m"}}},
    ])
    _aggregate(None, 1, "", progress_callback=lambda *event: progress.append(event))

    assert progress[0][0] == 0
    assert progress[-1][0] == 2
    assert progress[-1][-1] is True


def test_aggregate_excludes_orphan_rows(analytics_db):
    """is_canonical=0 的 orphan 旧轮不计入用量（避免 regenerate 重复计 token）。"""
    now = datetime.now(timezone(timedelta(hours=8))).timestamp()
    _seed(analytics_db, [
        {"created_at": now, "metadata": {"llm": {"model": "m", "prompt_tokens": 10}}, "is_canonical": 1},
        {"created_at": now, "metadata": {"llm": {"model": "m", "prompt_tokens": 999}}, "is_canonical": 0},
    ])
    result = _aggregate(None, 1, "")
    assert result["overview"]["requests"] == 1  # 只数 canonical 那条
    assert sum(row["tokens"] for row in result["budget"]) == 0  # 无 telemetry 明细但不含 orphan 的 999


def test_aggregate_day_labels_follow_the_viewers_iana_timezone(analytics_db):
    instant = datetime(2026, 1, 1, 7, 30, tzinfo=timezone.utc)
    _seed(analytics_db, [{
        "created_at": instant.timestamp(),
        "metadata": {"llm": {"model": "m", "prompt_tokens": 10}},
    }])

    shanghai = _aggregate(
        None, 1, "", time_zone="Asia/Shanghai",
        now=datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc),
    )
    los_angeles = _aggregate(
        None, 1, "", time_zone="America/Los_Angeles",
        now=datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc),
    )

    assert shanghai["range"]["time_zone"] == "Asia/Shanghai"
    assert next(row for row in shanghai["trends"] if row["requests"])["date"] == "2026-01-01"
    assert los_angeles["range"]["time_zone"] == "America/Los_Angeles"
    assert next(row for row in los_angeles["trends"] if row["requests"])["date"] == "2025-12-31"


def test_aggregate_handles_spring_forward_instants_without_process_timezone(analytics_db):
    _seed(analytics_db, [
        {
            "created_at": datetime(2026, 3, 8, hour, 30, tzinfo=timezone.utc).timestamp(),
            "metadata": {"llm": {"model": "m", "prompt_tokens": 10}},
        }
        for hour in (9, 10)
    ])
    result = _aggregate(
        None, 1, "", time_zone="America/Los_Angeles",
        now=datetime(2026, 3, 8, 12, 0, tzinfo=timezone.utc),
    )
    march_eighth = next(row for row in result["trends"] if row["date"] == "2026-03-08")
    assert march_eighth["requests"] == 2


def test_analytics_cache_keys_are_isolated_by_viewer_timezone():
    shanghai = llm_analytics._persistent_cache_key(7, "model/a", "Asia/Shanghai")
    los_angeles = llm_analytics._persistent_cache_key(7, "model/a", "America/Los_Angeles")
    assert shanghai != los_angeles


def test_admin_api_passes_the_authenticated_users_timezone(monkeypatch):
    # Importing the full admin router pulls in optional production integrations
    # (LLM, COS, image processing, ...). Keep that dependency local to this API
    # wiring test so analytics storage/isolation tests can run in the minimal
    # database-safety environment.
    from subsystems.admin_system import api as admin_api

    redis = _CachingFakeRedis({})
    redis.set("user_timezone:alice", "America/Los_Angeles")
    calls = []

    def fake_analytics(database, days, model, refresh, time_zone):
        calls.append((database, days, model, refresh, time_zone))
        return {"range": {"time_zone": time_zone}}

    monkeypatch.setattr(admin_api, "ADMIN_USER_IDS", ("alice",), raising=False)
    monkeypatch.setattr(admin_api, "redis_client_user", redis)
    monkeypatch.setattr(admin_api, "get_llm_analytics", fake_analytics)
    result = asyncio.run(admin_api.admin_llm_analytics(
        days=7, model="", refresh=False, user_id="alice"
    ))
    assert result["range"]["time_zone"] == "America/Los_Angeles"
    assert calls == [(redis, 7, "", False, "America/Los_Angeles")]


def test_shared_redis_snapshot_survives_a_process_local_cache_reset(monkeypatch):
    redis = _CachingFakeRedis({})
    calls = []

    def fake_aggregate(_redis, days, model, progress_callback=None, *, time_zone="Asia/Shanghai"):
        calls.append((days, model, time_zone))
        return {"overview": {"requests": 1}, "scan": {"all_llm_records_seen": 1}}

    monkeypatch.setattr(llm_analytics, "_aggregate", fake_aggregate)
    llm_analytics._cache.clear()
    first = llm_analytics.get_llm_analytics(redis, days=7)
    assert first["cache"]["tier"] == "cold"
    assert calls == [(7, "", "Asia/Shanghai")]

    # Models a uvicorn --reload worker replacement: its Python dict is empty,
    # but Redis still owns the numeric snapshot.
    llm_analytics._cache.clear()
    second = llm_analytics.get_llm_analytics(redis, days=7)
    assert second["cache"]["tier"] == "redis"
    assert second["cache"]["hit"] is True
    assert calls == [(7, "", "Asia/Shanghai")]


def test_stale_shared_snapshot_returns_immediately_and_starts_one_refresh(monkeypatch):
    redis = _CachingFakeRedis({})
    llm_analytics._cache.clear()
    persistent_key = llm_analytics._persistent_cache_key(7, "")
    redis.set(persistent_key, json.dumps({
        "generated_at": time.time() - llm_analytics._CACHE_TTL_SECONDS - 1,
        "payload": {"overview": {"requests": 1}, "scan": {"all_llm_records_seen": 1}},
    }))
    started = []
    monkeypatch.setattr(llm_analytics, "_start_background_refresh", lambda *args: started.append(args))

    result = llm_analytics.get_llm_analytics(redis, days=7)

    assert result["overview"]["requests"] == 1
    assert result["cache"]["stale"] is True
    assert result["cache"]["refreshing"] is True
    assert len(started) == 1


def test_progress_endpoint_reads_only_its_matching_short_lived_record():
    redis = _CachingFakeRedis({})
    key = llm_analytics._progress_key(llm_analytics._persistent_cache_key(7, "model/a"))
    redis.set(key, json.dumps({"active": True, "percent": 42, "scanned_keys": 200}))

    assert llm_analytics.get_llm_analytics_progress(redis, 7, "model/a") == {
        "active": True, "percent": 42, "scanned_keys": 200,
    }
    assert llm_analytics.get_llm_analytics_progress(redis, 7, "model/b") == {"active": False}
