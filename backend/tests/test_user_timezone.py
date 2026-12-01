"""Identity-scoped timezone policy: API, legacy parsing, and daily boundaries."""
from __future__ import annotations

import os
import asyncio
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from infra import redis_clients
from infra.time_policy import (
    DEFAULT_USER_TIME_ZONE,
    get_user_time_zone,
    normalize_instant,
    parse_instant,
    set_user_time_zone,
    user_local_date,
)
from agent.tools.flowtask.tools import _compact_datetime_display, filter_tasks_by_date
from agent.tools.flowtask.layout_model import timestamp as layout_timestamp
from agent import tools as tool_package
from agent.tools.general import tools as general_tools
from agent.tools.flowdoc.tools import _compact_updated_at_ms
from agent.tools.registry import ToolContext
from agent.identity_system.storage import apply_conversation_impression_segment
from subsystems.user_prefs_system import api as prefs_api


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str, **_kwargs: object) -> bool:
        self.values[key] = value
        return True


def _client(monkeypatch, user_id: str = "alice") -> tuple[TestClient, MemoryRedis]:
    database = MemoryRedis()
    monkeypatch.setattr(redis_clients, "redis_client_user", database)
    app = FastAPI()
    app.include_router(prefs_api.router)
    app.dependency_overrides[prefs_api.get_current_user_id] = lambda: user_id
    return TestClient(app), database


def test_timezone_api_persists_only_the_authenticated_identity(monkeypatch) -> None:
    client, database = _client(monkeypatch)
    assert client.get("/api/user/timezone").json() == {
        "time_zone": DEFAULT_USER_TIME_ZONE,
        "timeZone": DEFAULT_USER_TIME_ZONE,
    }
    saved = client.put("/api/user/timezone", json={"time_zone": "America/Los_Angeles"})
    assert saved.status_code == 200
    assert saved.json()["time_zone"] == "America/Los_Angeles"
    assert get_user_time_zone(database, "alice") == "America/Los_Angeles"
    assert get_user_time_zone(database, "other-user") == DEFAULT_USER_TIME_ZONE
    assert client.put("/api/user/timezone", json={"time_zone": "not/a-zone"}).status_code == 422
    assert get_user_time_zone(database, "alice") == "America/Los_Angeles"


def test_legacy_naive_parse_and_epoch_do_not_depend_on_server_tz() -> None:
    backend = str(Path(__file__).resolve().parents[1])
    source = (
        "from infra.time_policy import parse_instant; "
        "print(parse_instant('2026-01-01T00:30:00').isoformat())"
    )
    outputs = []
    for tz in ("Asia/Shanghai", "America/Los_Angeles"):
        env = {**os.environ, "PYTHONPATH": backend, "TZ": tz}
        outputs.append(subprocess.check_output([sys.executable, "-c", source], env=env, text=True).strip())
    assert outputs == ["2025-12-31T16:30:00+00:00"] * 2
    assert parse_instant(1767227400000).timestamp() == 1767227400
    assert normalize_instant(1767227400000) == 1767227400000


def test_daily_memory_boundary_uses_the_users_iana_setting_not_host_timezone() -> None:
    database = MemoryRedis()
    set_user_time_zone(database, "shanghai", "Asia/Shanghai")
    set_user_time_zone(database, "los-angeles", "America/Los_Angeles")
    moment = datetime(2026, 1, 1, 7, 30, tzinfo=timezone.utc)
    assert user_local_date(database, "shanghai", moment).isoformat() == "2026-01-01"
    assert user_local_date(database, "los-angeles", moment).isoformat() == "2025-12-31"
    # Optional clocks supplied without an offset follow the same legacy
    # Shanghai contract as persisted historic values.
    assert user_local_date(database, "los-angeles", datetime(2026, 1, 1, 0, 30)).isoformat() == "2025-12-31"


def test_agent_flowtask_date_filter_uses_the_requested_users_calendar_day() -> None:
    tasks = [{"id": "cross-day", "enddatetime": "2026-01-01T07:30:00Z"}]
    assert filter_tasks_by_date(
        tasks, 2025, 12, 31, "enddatetime", time_zone="America/Los_Angeles",
    ) == tasks
    assert filter_tasks_by_date(
        tasks, 2026, 1, 1, "enddatetime", time_zone="Asia/Shanghai",
    ) == tasks


def test_layout_preserves_a_viewers_explicit_offset_but_legacy_values_use_shanghai() -> None:
    los_angeles_midnight = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() + 8 * 3600
    assert layout_timestamp("2026-01-01T00:00:00-08:00", day=True) == los_angeles_midnight
    assert layout_timestamp("2026-01-01T00:00:00", day=True) == datetime(
        2026, 1, 1, tzinfo=timezone.utc,
    ).timestamp() - 8 * 3600
    assert _compact_datetime_display("2026-01-01T00:30:00") == "2026-01-01 00:30:00+08:00"


def test_conversation_impressions_write_utc_and_read_legacy_naive_as_shanghai() -> None:
    database = MemoryRedis()
    database.set("conversation:alice:conversation", '{"memory_impressions": [{"started_at": "2026-01-01T00:00:00"}]}')
    assert apply_conversation_impression_segment(
        database,
        "alice",
        "conversation",
        "updated",
        calendar_day="2025-12-31",
        now=datetime(2025, 12, 31, 16, 30, tzinfo=timezone.utc),
    )
    stored = database.values["conversation:alice:conversation"]
    assert '"ended_at": "2025-12-31T16:30:00.000000Z"' in stored


def test_encrypted_agent_impression_requires_key_even_in_plain_conversation() -> None:
    from agent.crypto_system.crypto_context import clear_active_kagent, set_active_kagent
    from agent.identity_system.storage import _agent_record_key

    database = MemoryRedis()
    key = "conversation:synthetic-owner:conversation"
    original = '{"encrypted": false, "bound_agent_id": "synthetic-agent"}'
    database.set(key, original)
    database.set(_agent_record_key("synthetic-owner", "synthetic-agent"), '{"encrypted": true}')
    marker = "synthetic private impression"
    args = (database, "synthetic-owner", "conversation", marker)
    assert not apply_conversation_impression_segment(*args, calendar_day="2025-12-31")
    assert database.values[key] == original

    token = set_active_kagent(bytes(range(32)))
    try:
        assert apply_conversation_impression_segment(*args, calendar_day="2025-12-31")
    finally:
        clear_active_kagent(token)
    assert marker not in database.values[key]
    assert "summary_ciphertext" in database.values[key]


def _tool_context(user_id: str, function_name: str, domain: str) -> ToolContext:
    return ToolContext(
        user_id=user_id,
        conversation_id="timezone-test",
        function_name=function_name,
        tool_domains=[domain],
    )


def test_current_time_tool_uses_the_authenticated_users_zone(monkeypatch) -> None:
    database = MemoryRedis()
    set_user_time_zone(database, "shanghai", "Asia/Shanghai")
    set_user_time_zone(database, "los-angeles", "America/Los_Angeles")
    monkeypatch.setattr(tool_package, "redis_client_user", database)
    moment = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(general_tools, "utc_now", lambda: moment)

    shanghai = asyncio.run(tool_package._u_get_current_time(
        {}, _tool_context("shanghai", "get_current_time", "/tools/general")
    ))
    los_angeles = asyncio.run(tool_package._u_get_current_time(
        {}, _tool_context("los-angeles", "get_current_time", "/tools/general")
    ))
    assert shanghai["result"] == "2026-07-01T20:00:00+08:00"
    assert los_angeles["result"] == "2026-07-01T05:00:00-07:00"


def test_weather_day_boundary_uses_the_authenticated_users_zone(monkeypatch) -> None:
    database = MemoryRedis()
    set_user_time_zone(database, "shanghai", "Asia/Shanghai")
    set_user_time_zone(database, "los-angeles", "America/Los_Angeles")
    monkeypatch.setattr(tool_package, "redis_client_user", database)
    monkeypatch.setattr(
        general_tools,
        "utc_now",
        lambda: datetime(2026, 1, 1, 7, 30, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(general_tools, "_resolve_location", lambda **_kwargs: (1.0, 2.0, "test"))
    calls: list[str] = []

    def archive(*_args, **_kwargs):
        calls.append("archive")
        return {"daily": {"time": []}}

    def forecast(*_args, **_kwargs):
        calls.append("forecast")
        return {"daily": {"time": []}}

    monkeypatch.setattr(general_tools, "_fetch_archive", archive)
    monkeypatch.setattr(general_tools, "_fetch_forecast_range", forecast)
    arguments = {
        "latitude": 1.0,
        "longitude": 2.0,
        "start_date": "2025-12-31",
        "end_date": "2025-12-31",
    }
    asyncio.run(tool_package._u_get_weather(
        arguments, _tool_context("los-angeles", "get_weather", "/tools/general")
    ))
    asyncio.run(tool_package._u_get_weather(
        arguments, _tool_context("shanghai", "get_weather", "/tools/general")
    ))
    assert calls == ["forecast", "archive"]


def test_flowdoc_tree_timestamp_is_rendered_in_the_viewers_zone() -> None:
    epoch_ms = int(datetime(2026, 1, 1, 7, 30, tzinfo=timezone.utc).timestamp() * 1000)
    assert _compact_updated_at_ms(epoch_ms, "Asia/Shanghai") == "2026-01-01T15:30+08:00"
    assert _compact_updated_at_ms(epoch_ms, "America/Los_Angeles") == "2025-12-31T23:30-08:00"
