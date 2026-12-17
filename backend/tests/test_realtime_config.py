"""Isolated tests for account-scoped realtime voice call pre-configuration.

Uses the temporary SQLite/Redis environment installed by root ``conftest.py``;
never touches real databases, real credentials, or live paid model APIs.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent.llm_system import realtime_config, user_provider_keys


def _register_test_user(backing_redis, user_id: str) -> str:
    token = f"test-rt-cfg-tok-{uuid4().hex}"
    backing_redis.setex(f"access_token_lookup:{token}", 300, user_id)
    backing_redis.setex(f"access_token:{user_id}:{token}", 300, "synthetic")
    return token


@pytest.fixture()
def rt_config_client():
    import server
    from infra import redis_clients

    with TestClient(server.app) as client:
        backing = redis_clients.redis_client_user
        assert backing is not None
        yield client, backing


def test_realtime_config_defaults_unconfigured_and_isolated_per_user(rt_config_client) -> None:
    client, backing = rt_config_client
    uid_a = f"rt-cfg-a-{uuid4().hex[:8]}"
    uid_b = f"rt-cfg-b-{uuid4().hex[:8]}"
    tok_a = _register_test_user(backing, uid_a)
    tok_b = _register_test_user(backing, uid_b)

    res = client.get("/api/models/realtime_config", headers={"Authorization": f"Bearer {tok_a}"})
    assert res.status_code == 200
    body = res.json()
    assert body["preference_saved"] is False
    assert body["provider"] is None
    assert body["ready"] is False
    assert body["missing_reason"] == "config_required"

    # Also embedded inside /api/models/config
    cfg_res = client.get("/api/models/config", headers={"Authorization": f"Bearer {tok_a}"})
    assert cfg_res.status_code == 200
    assert cfg_res.json()["realtime_config"]["missing_reason"] == "config_required"

    # User A saves preference (without BYOK key yet -> missing_reason=byok_key_required)
    save_res = client.post(
        "/api/models/realtime_config",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={"provider": "openai", "model": "gpt-realtime-mini", "voice": "coral"},
    )
    assert save_res.status_code == 200
    saved = save_res.json()["realtime_config"]
    assert saved["preference_saved"] is True
    assert saved["provider"] == "openai"
    assert saved["model"] == "gpt-realtime-mini"
    assert saved["voice"] == "coral"
    assert saved["ready"] is False
    assert saved["missing_reason"] == "byok_key_required"

    # User B remains completely isolated
    res_b = client.get("/api/models/realtime_config", headers={"Authorization": f"Bearer {tok_b}"})
    assert res_b.status_code == 200
    assert res_b.json()["preference_saved"] is False
    assert res_b.json()["missing_reason"] == "config_required"


def test_realtime_config_rejects_secret_fields_and_invalid_models(rt_config_client) -> None:
    client, backing = rt_config_client
    uid = f"rt-cfg-sec-{uuid4().hex[:8]}"
    tok = _register_test_user(backing, uid)
    headers = {"Authorization": f"Bearer {tok}"}

    # Must NEVER accept api_key / secret fields on preference endpoint
    for bad_key in ("api_key", "key", "secret", "token"):
        r = client.post(
            "/api/models/realtime_config",
            headers=headers,
            json={"provider": "openai", bad_key: "sk-synthetic-forbidden"},
        )
        assert r.status_code == 400

    # Invalid provider / model / voice rejected
    assert client.post("/api/models/realtime_config", headers=headers, json={"provider": "anthropic"}).status_code == 400
    assert client.post(
        "/api/models/realtime_config",
        headers=headers,
        json={"provider": "openai", "model": "qwen3-omni-flash-realtime"},
    ).status_code == 400
    assert client.post(
        "/api/models/realtime_config",
        headers=headers,
        json={"provider": "qwen_omni", "voice": "alloy"},
    ).status_code == 400


def test_realtime_config_ready_with_existing_byok_and_never_leaks_key(rt_config_client) -> None:
    client, backing = rt_config_client
    uid = f"rt-cfg-byok-{uuid4().hex[:8]}"
    tok = _register_test_user(backing, uid)
    headers = {"Authorization": f"Bearer {tok}"}
    synthetic_key = f"sk-synthetic-rt-test-{uuid4().hex}"

    # Configure BYOK key via existing encrypted slot (never via realtime_config)
    user_provider_keys.set_user_provider_key(uid, "dashscope", synthetic_key)

    r = client.post(
        "/api/models/realtime_config",
        headers=headers,
        json={"provider": "qwen_omni", "model": "qwen3-omni-flash-realtime", "voice": "Serena"},
    )
    assert r.status_code == 200
    raw_text = r.text
    assert synthetic_key not in raw_text, "Raw BYOK key must NEVER appear in realtime_config response!"

    rt = r.json()["realtime_config"]
    assert rt["preference_saved"] is True
    assert rt["ready"] is True
    assert rt["missing_reason"] is None
    assert rt["providers"]["qwen_omni"]["configured"] is True
    assert rt["providers"]["qwen_omni"]["hint"].endswith(synthetic_key[-4:])

    # Clearing preference resets preference_saved without touching the user's BYOK key
    clear_res = client.post("/api/models/realtime_config", headers=headers, json={"provider": ""})
    assert clear_res.status_code == 200
    cleared = clear_res.json()["realtime_config"]
    assert cleared["preference_saved"] is False
    assert cleared["missing_reason"] == "config_required"
    assert user_provider_keys.has_user_provider_key(uid, "dashscope") is True

    # Direct helper check matches API
    direct = realtime_config.get_realtime_config(uid)
    assert direct["preference_saved"] is False
    assert direct["providers"]["qwen_omni"]["configured"] is True
