"""Existing shared context-budget tests, selected without SIWC catalog changes."""
from types import SimpleNamespace
import pytest
import redis
from infra import redis_clients
from agent.conversation_system import compress
from agent.llm_system import auxiliary_model, context_window, model_config, model_runtime_params


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    client = redis.Redis()
    monkeypatch.setattr(redis_clients, 'redis_client_user', client)
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    monkeypatch.setattr(context_window, '_flops_config', None)
    monkeypatch.setattr(model_config, '_resource_node_hub', None)
    monkeypatch.setattr(auxiliary_model, 'get_litellm_model_and_kwargs', lambda mid: (mid, {}))
    monkeypatch.setattr(context_window.litellm, 'get_model_info', lambda _: {})
    context_window.MODEL_CONTEXT_CACHE.clear()
    yield client
    context_window.MODEL_CONTEXT_CACHE.clear()


def expect(mid, tokens, source):
    info = context_window.model_context_window_info(mid)
    assert info == {'tokens': tokens, 'source': source, 'is_fallback': source in ('manual', 'litellm', 'default')}
    assert compress.model_max_input_tokens_for(mid) == tokens
    return info


def test_precedence_and_admin_override_is_live(monkeypatch):
    mid = 'test-window-owner:flops/qwen3.5:27b'
    expect(mid, 20_480, 'manual')
    node = SimpleNamespace(get_flops_model_context_length=lambda _: 40_000)
    monkeypatch.setattr(model_config, '_resource_node_hub', node)
    expect(mid, 40_000, 'node')
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: 30_000)
    expect(mid, 30_000, 'admin')
    node.get_flops_model_context_length = lambda _: 60_000
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    expect(mid, 60_000, 'node')
    assert mid not in context_window.MODEL_CONTEXT_CACHE


def test_manual_exact_prefix_then_litellm_and_default(monkeypatch):
    expect('test-window-owner:deepseek/deepseek-flash', 1_000_000, 'manual')
    expect('test-window-owner:deepseek/deepseek-v4-future', 1_000_000, 'manual')
    # Unverified suanli date variants must not inherit a base model's manual window.
    expect('test-window-owner:suanli/z-ai/glm-5.3-unverified', 200_000, 'default')
    monkeypatch.setattr(auxiliary_model, 'get_litellm_model_and_kwargs', lambda _: ('openai/fixture', {}))
    seen = []
    def model_info(mid):
        seen.append(mid)
        return {'max_input_tokens': 123_456, 'max_tokens': 999_999} if mid == 'openai/fixture' else {}
    monkeypatch.setattr(context_window.litellm, 'get_model_info', model_info)
    mid = 'test-window-owner:unknown/catalog-id'
    expect(mid, 123_456, 'litellm')
    assert seen == [mid, 'openai/fixture']
    monkeypatch.setattr(context_window.litellm, 'get_model_info', lambda _: {'max_tokens': 42_000})
    expect('test-window-owner:unknown/max-tokens', 42_000, 'litellm')


def test_cache_keeps_provenance_and_admin_bypasses_it(monkeypatch):
    mid = 'test-window-owner:unknown/static'
    cached = expect(mid, 200_000, 'default')
    cached.update(tokens=1, source='provider', is_fallback=False)
    monkeypatch.setattr(context_window.litellm, 'get_model_info', lambda _: {'max_input_tokens': 400_000})
    expect(mid, 200_000, 'default')
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: 99_000)
    expect(mid, 99_000, 'admin')
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    expect(mid, 200_000, 'default')
    context_window.MODEL_CONTEXT_CACHE.clear()
    expect(mid, 400_000, 'litellm')


@pytest.mark.parametrize('configured, expected', [(None, 200_000), ('123456', 123_456), (0, 1), ('invalid', 200_000)])
def test_default_contract_and_budget(monkeypatch, configured, expected):
    monkeypatch.setattr(context_window, '_flops_config', SimpleNamespace(FLOPS_RING_MODEL_MAX_INPUT_TOKENS_DEFAULT=configured))
    expect(None, expected, 'default')
    expect('  ', expected, 'default')
    expect('test-window-owner:unknown/never-seen', expected, 'default')
    assert context_window.default_context_window_info()['tokens'] == compress.ring_model_max_input_tokens_default() == expected


@pytest.mark.parametrize('value', [None, 0, -1, 0.5, float('inf'), '200000'])
def test_invalid_litellm_limit_uses_positive_fallback(monkeypatch, value):
    monkeypatch.setattr(context_window.litellm, 'get_model_info', lambda _: {'max_input_tokens': value})
    expect('test-window-owner:unknown/invalid', 200_000, 'default')
