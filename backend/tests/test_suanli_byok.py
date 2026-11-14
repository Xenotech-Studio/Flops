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

# default 精选可用 ID、人民币价格及明确窗口。
# None 表示待确认。
MODELS = [
    ("z-ai/glm-5.2", (8, 28.0), 1000000, "unverified_no_knob"),
    ("z-ai/glm-5.3", (8, 28.0), None, "unverified_no_knob"),
    ("z-ai/glm-5.3-flash", (0.8, 2.8), None, "unverified_no_knob"),
    ("deepseek/deepseek-v4-flash", (2, 8), 1000000, "unverified_no_knob"),
    ("deepseek/deepseek-v4.1-flash-1017", (2, 8), None, "unverified_no_knob"),
    ("moonshotai/kimi-k3", (20, 100), 1000000, "unverified_no_knob"),
    ("qwen/qwen3.7-max", (12, 36), None, "unverified_no_knob"),
]


@pytest.fixture(autouse=True)
def isolated_user_redis(monkeypatch, pytestconfig):
    client = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=7)
    monkeypatch.setattr(user_provider_keys.redis_clients, "redis_client_user", client)
    yield
    client.close()


@pytest.mark.parametrize("upstream,price,window,thinking", MODELS)
def test_suanli_catalog_and_owned_routing(upstream, price, window, thinking):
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
        expected_price = 0 if price is None else {"input": round(price[0] / 7.2, 4), "output": round(price[1] / 7.2, 4)}
        assert catalog.MODEL_PRICE_REFERENCE[market] == expected_price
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
    assert aux._PROVIDER_TEST_MODEL["suanli"] == "suanli/z-ai/glm-5.3-flash"
    payload = asyncio.run(api.set_provider_key({"provider": "suanli", "api_key": "test-key-1234"}, uid))
    assert payload["provider_key_status"]["suanli"]["configured"] is True
    assert "test-key-1234" not in str(payload)
    import litellm
    calls = []
    monkeypatch.setattr(litellm, "completion", lambda **kw: calls.append(kw))
    monkeypatch.setattr(aux, "_SUANLI_API_KEY", "test-server-key-not-user-key")
    result = asyncio.run(api.test_provider_key({"provider": "suanli"}, uid))
    assert result == {"ok": True, "message": "连接成功"}
    assert calls[-1]["api_key"] == "test-key-1234"
    result = asyncio.run(api.test_provider_key({"provider": "suanli", "api_key": "test-unsaved-key"}, uid))
    assert result["ok"] is True
    assert calls[-1]["api_key"] == "test-unsaved-key"
    assert calls[-1]["model"] == "openai/z-ai/glm-5.3-flash"
    assert calls[-1]["api_base"] == "https://api.suanli.cn/v1"
    assert user_provider_keys.get_user_provider_key(uid, "suanli") == "test-key-1234"
    asyncio.run(api.set_provider_key({"provider": "suanli", "api_key": "test-key-5678"}, uid))
    assert user_provider_keys.get_user_provider_key(uid, "suanli") == "test-key-5678"
    asyncio.run(api.set_provider_key({"provider": "suanli", "api_key": ""}, uid))
    assert user_provider_keys.get_user_provider_key(uid, "suanli") is None


def test_suanli_server_key_and_owner_isolation(monkeypatch):
    monkeypatch.setattr(aux, "_SUANLI_API_KEY", "test-server-key")
    market = "suanli/z-ai/glm-5.3-flash"
    assert aux.get_litellm_model_and_kwargs(market)[1]["api_key"] == "test-server-key"
    assert aux.get_litellm_model_and_kwargs("test-suanli-no-key:" + market)[1]["api_key"] == ""
    assert aux.temperature_kwargs("openai/moonshotai/kimi-k3", 0) == {}
    assert aux.temperature_kwargs("suanli/kimi/kimi-k3", 0) == {}
    assert aux.temperature_kwargs("openai/z-ai/glm-5.3-flash", 0) == {"temperature": 0.01}
    assert aux.get_auxiliary_model_id(market, "web_read") == market
    for purpose in ("title", "recall", "sensitive"):
        assert not aux.get_auxiliary_model_id(market, purpose).startswith("suanli/")


def test_admin_suanli_bare_id_byok_fallback(monkeypatch):
    uid = "test-suanli-admin"
    market = "suanli/z-ai/glm-5.3-flash"
    user_provider_keys.set_user_provider_key(uid, "suanli", "test-admin-byok")
    try:
        monkeypatch.setattr(aux, "_SUANLI_API_KEY", "")
        assert aux.get_litellm_model_and_kwargs(market, byok_fallback_user_id=uid)[1]["api_key"] == "test-admin-byok"
        assert aux.get_litellm_model_and_kwargs("flops_official:" + market, byok_fallback_user_id=uid)[1]["api_key"] == ""
        monkeypatch.setattr(aux, "_SUANLI_API_KEY", "test-backend-key")
        assert aux.get_litellm_model_and_kwargs(market, byok_fallback_user_id=uid)[1]["api_key"] == "test-backend-key"
    finally:
        user_provider_keys.delete_user_provider_key(uid, "suanli")


def test_suanli_probe_surfaces_upstream_failure(monkeypatch):
    import litellm

    def unavailable(**kwargs):
        raise RuntimeError("No available channel for model under group guochan")

    monkeypatch.setattr(litellm, "completion", unavailable)
    ok, message = aux.test_provider_api_key("suanli", "test-user-key")
    assert not ok
    assert "No available channel" in message
    assert aux.test_provider_api_key("suanli", "")[0] is False


def test_suanli_catalog_contains_only_selected_ids():
    assert len(MODELS) == 7
    expected = {"suanli/" + row[0] for row in MODELS}
    actual = {mid for mid in catalog.AVAILABLE_LITELLM_MODEL_MAP.values() if mid.startswith("suanli/")}
    assert actual == expected
    # 下架模型仅保留历史账单价格，不得重新出现在可选目录。
    retired_prices = {
        "suanli/deepseek/deepseek-v4-pro": {"input": 1.25, "output": 3.75},
        "suanli/tencent/hy3-preview": {"input": 0.1667, "output": 0.5556},
    }
    assert actual.isdisjoint(retired_prices)
    assert {mid for mid in catalog.MODEL_PRICE_REFERENCE if mid.startswith("suanli/")} == expected | retired_prices.keys()
    for mid, price in retired_prices.items():
        assert catalog.MODEL_PRICE_REFERENCE[mid] == price
    assert {mid: value for mid, value in catalog.MODEL_CONTEXT_WINDOW.items() if mid.startswith("suanli/")} == {"suanli/" + row[0]: row[2] for row in MODELS if row[2] is not None}


GUOCHAN_MODELS = [
    'deepseek/deepseek-v4-flash-0731-free', 'qwen/qwen3.8-27b',
    'mineru/mineru2.5-pro-2604-1.2b', 'minimax/minimax-m2.5-awq',
]


@pytest.mark.parametrize('upstream', GUOCHAN_MODELS)
def test_guochan_catalog_and_isolated_keys(monkeypatch, upstream):
    monkeypatch.setattr(aux, '_SUANLI_API_KEY', 'default-server')
    monkeypatch.setattr(aux, '_SUANLI_GUOCHAN_API_KEY', 'guochan-server')
    market = 'suanli-guochan/' + upstream
    owned = 'test-guochan:' + market
    assert market_id_of(owned) == market
    assert aux._route_segment(market) == 'suanli-guochan'
    assert aux.get_provider_from_model(owned) == 'suanli-guochan'
    assert catalog._get_allowlist_provider_key(owned) == 'suanli-guochan'
    assert not llm_model_needs_proxy(owned)
    assert catalog.MODEL_PRICE_REFERENCE[market] == 0
    assert catalog.manual_context_window(owned) is None
    assert market not in catalog.DEFAULT_MODEL_ALLOWLIST_IDS
    assert _detect_thinking_profile(owned) == 'unverified_no_knob'
    assert market not in official_subscription.FOUNDER_PACKAGE_MARKET_IDS
    assert not wire_prep._model_requires_base64_image(market)
    assert aux.get_litellm_model_and_kwargs(market) == (
        'openai/' + upstream,
        {'api_key': 'guochan-server', 'api_base': aux.SUANLI_GUOCHAN_API_BASE},
    )
    assert aux.get_litellm_model_and_kwargs('suanli/z-ai/glm-5.3-flash')[1]['api_key'] == 'default-server'
    user_provider_keys.set_user_provider_key('test-guochan', 'suanli', 'default-user')
    # 无国区 BYOK 时不得借用 default BYOK 或后台 key。
    assert aux.get_litellm_model_and_kwargs(owned)[1]['api_key'] == ''
    user_provider_keys.set_user_provider_key('test-guochan', 'suanli-guochan', 'guochan-user')
    assert aux.get_litellm_model_and_kwargs(owned)[1]['api_key'] == 'guochan-user'
    assert aux.get_litellm_model_and_kwargs('test-guochan:suanli/z-ai/glm-5.3-flash')[1]['api_key'] == 'default-user'
    user_provider_keys.delete_user_provider_key('test-guochan', 'suanli-guochan')
    assert user_provider_keys.get_user_provider_key('test-guochan', 'suanli') == 'default-user'
    user_provider_keys.delete_user_provider_key('test-guochan', 'suanli')


def test_guochan_catalog_and_probe(monkeypatch):
    assert len(GUOCHAN_MODELS) == 4
    expected = {'suanli-guochan/' + mid for mid in GUOCHAN_MODELS}
    assert {mid for mid in catalog.MODEL_PRICE_REFERENCE if mid.startswith('suanli-guochan/')} == expected
    assert {mid for mid in catalog.AVAILABLE_LITELLM_MODEL_MAP.values() if mid.startswith('suanli-guochan/')} == expected
    assert 'suanli-guochan' in api._BYOK_PROVIDERS
    import litellm
    calls = []
    monkeypatch.setattr(litellm, 'completion', lambda **kw: calls.append(kw))
    assert aux.test_provider_api_key('suanli-guochan', 'unsaved-guochan')[0]
    assert calls[0]['api_key'] == 'unsaved-guochan'
    assert calls[0]['model'] == 'openai/deepseek/deepseek-v4-flash-0731-free'
    assert calls[0]['api_base'] == 'https://api.suanli.cn/v1'
