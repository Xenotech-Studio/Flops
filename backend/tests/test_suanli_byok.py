"""共绩 BYOK 本地端到端自检；网络连通性与上游 ID 仍待用户 key 实测。"""
from __future__ import annotations

import asyncio

import pytest
import redis

from agent.llm_system import api, auxiliary_model as aux, model_config as catalog
from agent.llm_system import official_subscription, user_provider_keys, wire_prep
from agent.llm_system.proxy_config import llm_model_needs_proxy
from agent.llm_system.model_identity import market_id_of
from agent.llm_system.thinking_config import (
    _detect_thinking_profile, _thinking_kwargs, supported_strengths_for_model,
    thinking_kwargs_smart,
)

# 输入/输出为人民币元/M，窗口 None 表示不臆填。
MODELS = [
    ("deepseek/deepseek-v4-flash", 1, 2, None, "unverified_no_knob"),
    ("moonshotai/kimi-k3", 20, 100, None, "unverified_no_knob"),
    ("deepseek/deepseek-v4-pro", 3, 6, None, "unverified_no_knob"),
    ("zhipu/glm-5.2", 8, 28, None, "unverified_no_knob"),
    ("moonshotai/kimi-k2.6", 6.5, 27, None, "unverified_no_knob"),
    ("qwen/qwen3.7-max", 12, 36, None, "unverified_no_knob"),
    ("Tencent/hy3-preview", 1.2, 4, None, "unverified_no_knob"),
]


@pytest.fixture(autouse=True)
def isolated_user_redis(monkeypatch, pytestconfig):
    client = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=7)
    monkeypatch.setattr(user_provider_keys.redis_clients, "redis_client_user", client)
    yield
    client.close()


@pytest.mark.parametrize("upstream,price_in,price_out,window,thinking", MODELS)
def test_suanli_catalog_and_owned_routing(upstream, price_in, price_out, window, thinking):
    uid = "test-suanli-routing"
    market = f"suanli/{upstream}"
    owned = f"{uid}:{market}"
    user_provider_keys.set_user_provider_key(uid, "suanli", "test-key-only")
    try:
        assert market_id_of(owned) == market
        assert aux._route_segment(market) == "suanli"
        assert supported_strengths_for_model(owned) == []
        for intent in ("adaptive", "effort:high", "off"):
            assert _thinking_kwargs(owned, intent) == {}
        assert thinking_kwargs_smart(owned, user_strength="high") == {}
        assert market in catalog.AVAILABLE_LITELLM_MODEL_MAP.values()
        model, kwargs = aux.get_litellm_model_and_kwargs(owned)
        assert model == f"openai/{upstream}"
        assert kwargs == {"api_key": "test-key-only", "api_base": "https://api.suanli.cn/v1"}
        assert aux.get_provider_from_model(owned) == "suanli"
        assert catalog._get_allowlist_provider_key(owned) == "suanli"
        assert not llm_model_needs_proxy(owned)
        assert catalog.MODEL_PRICE_REFERENCE[market] == {
            "input": round(price_in / 7.2, 4), "output": round(price_out / 7.2, 4),
        }
        assert catalog.manual_context_window(owned) == window
        assert _detect_thinking_profile(owned) == thinking
        assert market not in catalog.DEFAULT_MODEL_ALLOWLIST_IDS
        assert market not in official_subscription.FOUNDER_PACKAGE_MARKET_IDS
        assert not wire_prep._model_requires_base64_image(market)
    finally:
        user_provider_keys.delete_user_provider_key(uid, "suanli")


def test_suanli_byok_api_save_test_replace_delete(monkeypatch):
    uid = "test-suanli-api"
    # 不加载无关用户配置；key 读写仍走 root conftest 的隔离 Redis。
    monkeypatch.setattr(api, "get_model_config_payload", lambda user_id: {
        "provider_key_status": user_provider_keys.get_provider_key_status(user_id),
    })
    assert "suanli" in api._BYOK_PROVIDERS
    assert "suanli" not in aux._PROVIDER_TEST_MODEL
    payload = asyncio.run(api.set_provider_key({"provider": "suanli", "api_key": "test-key-1234"}, uid))
    assert payload["provider_key_status"]["suanli"]["configured"] is True
    assert "test-key-1234" not in str(payload)
    result = asyncio.run(api.test_provider_key({"provider": "suanli"}, uid))
    assert result["ok"] is False
    assert "暂未启用" in result["message"]
    asyncio.run(api.set_provider_key({"provider": "suanli", "api_key": "test-key-5678"}, uid))
    assert user_provider_keys.get_user_provider_key(uid, "suanli") == "test-key-5678"
    asyncio.run(api.set_provider_key({"provider": "suanli", "api_key": ""}, uid))
    assert user_provider_keys.get_user_provider_key(uid, "suanli") is None


def test_suanli_server_key_and_owner_isolation(monkeypatch):
    monkeypatch.setattr(aux, "_SUANLI_API_KEY", "test-server-key")
    market = "suanli/deepseek/deepseek-v4-flash"
    assert aux.get_litellm_model_and_kwargs(market)[1]["api_key"] == "test-server-key"
    assert aux.get_litellm_model_and_kwargs("test-suanli-no-key:" + market)[1]["api_key"] == ""
    assert aux.temperature_kwargs("openai/moonshotai/kimi-k3", 0) == {}
    assert aux.temperature_kwargs("suanli/kimi/kimi-k3", 0) == {}
    assert aux.temperature_kwargs("openai/deepseek/deepseek-v4-flash", 0) == {"temperature": 0}
    for purpose in ("title", "web_read", "recall", "sensitive"):
        assert not aux.get_auxiliary_model_id(market, purpose).startswith("suanli/")
