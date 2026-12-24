"""Tests for cross-device slash_menu_recent_usage persistence in /api/user/layout-preferences."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from subsystems.user_prefs_system import api as prefs_api  # noqa: E402


class _FakePipe:
    def __init__(self, store: Dict[str, str]):
        self._store = store
        self._ops: list[tuple[str, str]] = []

    def __enter__(self) -> "_FakePipe":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def watch(self, key: str) -> None:
        return None

    def get(self, key: str) -> Optional[str]:
        return self._store.get(key)

    def multi(self) -> None:
        self._ops = []

    def set(self, key: str, value: str) -> None:
        self._ops.append((key, value))

    def execute(self) -> list[bool]:
        for k, v in self._ops:
            self._store[k] = v
        return [True for _ in self._ops]


class _FakeRedis:
    def __init__(self) -> None:
        self.store: Dict[str, str] = {}

    def get(self, key: str) -> Optional[str]:
        return self.store.get(key)

    def pipeline(self) -> _FakePipe:
        return _FakePipe(self.store)


@pytest.mark.asyncio
async def test_slash_recent_usage_monotonic_merge_pruning_and_validation(monkeypatch: Any) -> None:
    fake_redis = _FakeRedis()
    monkeypatch.setattr(prefs_api.redis_clients, "redis_client_user", fake_redis)

    # Seed an unrelated preference first to ensure non-destructive merge
    await prefs_api.save_layout_preferences({"show_token_usage_in_chat": True}, user_id="u_test")

    # Device A records local skill on dev_mac + native skill
    res1 = await prefs_api.save_layout_preferences(
        {
            "slash_menu_recent_usage": {
                "skill:local:dev_mac:mineru": 1700000001000,
                "skill:native:paper-digest": 1700000002000,
            }
        },
        user_id="u_test",
    )
    assert res1["preferences"]["show_token_usage_in_chat"] is True
    assert res1["preferences"]["slash_menu_recent_usage"] == {
        "skill:local:dev_mac:mineru": 1700000001000,
        "skill:native:paper-digest": 1700000002000,
    }

    # Device B sends an older timestamp for dev_mac:mineru and a newer entry for dev_win:mineru
    res2 = await prefs_api.save_layout_preferences(
        {
            "slash_menu_recent_usage": {
                "skill:local:dev_mac:mineru": 1700000000500,  # older -> must NOT regress
                "skill:local:dev_win:mineru": 1700000005000,  # distinct device -> kept separately
                "direct:/codex": 1700000006000,
            }
        },
        user_id="u_test",
    )
    usage = res2["preferences"]["slash_menu_recent_usage"]
    assert usage["skill:local:dev_mac:mineru"] == 1700000001000
    assert usage["skill:local:dev_win:mineru"] == 1700000005000
    assert usage["skill:native:paper-digest"] == 1700000002000
    assert usage["direct:/codex"] == 1700000006000

    # Reading back via GET returns the exact merged cross-device map
    loaded = await prefs_api.get_layout_preferences(user_id="u_test")
    assert loaded["slash_menu_recent_usage"] == usage

    # Cap at 120 most recent entries
    bulk = {f"skill:global:s{i}": 1700000100000 + i for i in range(150)}
    res3 = await prefs_api.save_layout_preferences({"slash_menu_recent_usage": bulk}, user_id="u_test")
    pruned = res3["preferences"]["slash_menu_recent_usage"]
    assert len(pruned) == 120
    assert "skill:global:s149" in pruned
    assert "skill:global:s0" not in pruned

    # Invalid type is rejected with HTTP 422
    with pytest.raises(HTTPException) as exc_info:
        await prefs_api.save_layout_preferences({"slash_menu_recent_usage": ["bad"]}, user_id="u_test")
    assert exc_info.value.status_code == 422
    # Existing stored JSON stays intact after 422
    assert json.loads(fake_redis.store["user_layout_preferences:u_test"])["show_token_usage_in_chat"] is True
