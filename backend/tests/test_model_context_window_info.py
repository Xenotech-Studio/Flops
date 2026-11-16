"""Settings and budgeting share numbers/provenance; refresh respects owner and saved choices."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
import redis

from infra import redis_clients
from agent.conversation_system import compress
from agent.llm_system import auxiliary_model, context_window, model_config, model_runtime_params, siwc_tokens
from agent.llm_system import api, siwc_api
from subsystems.auth_system.current_user import get_current_user_id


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


def test_siwc_owner_isolation_refresh_and_input_limit(monkeypatch):
    models = {
        'test-window-a': [{'slug': 'gpt-6.1-sol', 'context_window': 500_000, 'max_context_window': 872_000}],
        'test-window-b': [{'slug': 'gpt-6.1-sol', 'context_window': 272_000}],
    }
    owners = []
    def catalog(owner):
        owners.append(owner)
        return models.get(owner, [])
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', catalog)
    a, b = 'test-window-a:siwc/gpt-6.1-sol', 'test-window-b:siwc/gpt-6.1-sol'
    expect(a, 500_000, 'provider'); expect(b, 272_000, 'provider')
    owners.clear()
    expect('siwc/gpt-6.1-sol', 500_000, 'manual')
    assert owners == []  # Bare ids cannot consult any account.
    models['test-window-a'][0].update(context_window=300_000, max_output_tokens=10_000)
    expect(a, 300_000, 'provider'); expect(b, 272_000, 'provider')
    assert model_config.manual_context_window(a) == siwc_tokens.model_input_window(a) == 300_000
    models['test-window-a'][0]['max_input_tokens'] = 250_000
    expect(a, 250_000, 'provider')
    assert a not in context_window.MODEL_CONTEXT_CACHE
    assert b not in context_window.MODEL_CONTEXT_CACHE


@pytest.mark.parametrize('value', [None, 0, -1, True, '500000', float('inf')])
def test_siwc_missing_or_invalid_metadata_never_claims_provider(monkeypatch, value):
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', lambda _: [
        {'slug': 'gpt-6.1-sol', 'context_window': value, 'max_context_window': 872_000},
        {'slug': 'new-model', 'context_window': value, 'max_output_tokens': 12_000},
    ])
    expect('test-window-a:siwc/gpt-6.1-sol', 500_000, 'manual')
    expect('test-window-a:siwc/new-model', 32_768, 'default')


def test_siwc_reported_input_cap_below_fallback(monkeypatch):
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', lambda _: [
        {'slug': 'new-model', 'max_input_tokens': 16_000},
        {'slug': 'larger-input', 'max_input_tokens': 100_000},
    ])
    expect('test-window-a:siwc/new-model', 16_000, 'provider')
    expect('test-window-a:siwc/larger-input', 32_768, 'default')


def test_actual_config_and_refresh_routes_owner_scoped_preserve_choices(isolated, monkeypatch):
    user = ['test-window-route-a']
    rows = {
        'test-window-route-a': [{'slug': 'gpt-6.1-sol', 'context_window': 500_000}],
        'test-window-route-b': [{'slug': 'gpt-6-astra', 'context_window': 272_000}],
    }
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', lambda owner: rows.get(owner, []))
    monkeypatch.setattr(siwc_tokens, 'get_public_status', lambda owner: {'connected': bool(rows.get(owner))})
    before = {'user_model_allowlist:test-window-route-a': json.dumps(['test-window-route-a:deepseek/deepseek-flash']),
              'user_provider_allowlist:test-window-route-a': json.dumps(['deepseek'])}
    # Use the product's actual preference key, not an assumed key format.
    before[model_config._get_user_allowlist_key(user[0])] = before.pop('user_model_allowlist:test-window-route-a')
    isolated.mset(before)
    app = FastAPI(); app.include_router(api.router); app.include_router(siwc_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: user[0]
    client = TestClient(app)
    payload = client.get('/api/models/config').json()
    ids = set(payload['all_models'].values())
    assert set(payload['model_context_window_info']) == ids
    assert all(i['tokens'] > 0 and type(i['tokens']) is int for i in payload['model_context_window_info'].values())
    assert payload['model_context_window_default_info'] == context_window.default_context_window_info()
    assert 'test-window-route-a:siwc/gpt-6.1-sol' in ids
    assert not any(mid.startswith('test-window-route-b:') for mid in ids)
    assert payload['model_context_windows'] == {'siwc/gpt-6.1-sol': 500_000}
    assert all(info['tokens'] == compress.model_max_input_tokens_for(mid) for mid, info in payload['model_context_window_info'].items())
    calls = []
    # Exercise the real refresh/token-manager/store orchestration, substituting only transport and storage fixtures.
    monkeypatch.setattr(siwc_tokens, 'get_valid_access_token', lambda owner: calls.append(('token-manager', owner)) or 'fixture-credential')
    monkeypatch.setattr(siwc_tokens, 'fetch_models', lambda _: calls.append(('provider-fetch', user[0])) or [{'slug': 'gpt-6.1-sol', 'context_window': 400_000}])
    monkeypatch.setattr(siwc_tokens, 'store_user_siwc_models', lambda owner, models: rows.__setitem__(owner, models))
    assert client.post('/api/user/siwc/refresh-models').status_code == 200
    assert calls == [('token-manager', user[0]), ('provider-fetch', user[0])]
    refreshed = client.get('/api/models/config').json()
    info = refreshed['model_context_window_info']['test-window-route-a:siwc/gpt-6.1-sol']
    assert info == expect('test-window-route-a:siwc/gpt-6.1-sol', 400_000, 'provider')
    assert refreshed['allowlist_ids'] == payload['allowlist_ids']
    assert refreshed['allowlist_provider_keys'] == payload['allowlist_provider_keys']
    assert {key: isolated.get(key).decode() for key in before} == before
    assert 'fixture-credential' not in json.dumps(refreshed)
    user[0] = 'test-window-route-b'
    other = client.get('/api/models/config').json()
    assert not any(mid.startswith('test-window-route-a:') for mid in other['all_models'].values())
    assert other['model_context_windows'] == {'siwc/gpt-6-astra': 272_000}
    def fail(_):
        raise siwc_tokens.SiwcError('provider unavailable')
    monkeypatch.setattr(siwc_tokens, 'fetch_models', fail)
    assert client.post('/api/user/siwc/refresh-models').status_code == 502
    assert client.get('/api/models/config').json()['model_context_window_info'] == other['model_context_window_info']


@pytest.mark.parametrize('value', [None, 0, -1, 0.5, float('inf'), '200000'])
def test_invalid_litellm_limit_uses_positive_fallback(monkeypatch, value):
    monkeypatch.setattr(context_window.litellm, 'get_model_info', lambda _: {'max_input_tokens': value})
    expect('test-window-owner:unknown/invalid', 200_000, 'default')


def test_query_time_matches_owner_and_same_catalog_snapshot(monkeypatch):
    records = {
        'test-query-a': {'models': [{'slug': 'gpt-6.1-sol', 'context_window': 500_000}], 'models_at': 1_794_470_000},
        'test-query-b': {'models': [{'slug': 'gpt-6.1-sol', 'context_window': 272_000}], 'models_at': 1_794_460_000},
    }
    reads = []
    def record(owner):
        reads.append(owner)
        return records.get(owner)
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc', record)
    for owner, tokens in [('test-query-a', 500_000), ('test-query-b', 272_000)]:
        reads.clear()
        info = context_window.model_context_window_info(f'{owner}:siwc/gpt-6.1-sol')
        assert info == {'tokens': tokens, 'source': 'provider', 'is_fallback': False,
                        'queried_at': records[owner]['models_at']}
        assert reads == [owner]  # No second read that could pick a newer generation's timestamp.
        assert '_catalog_queried_at' not in records[owner]['models'][0]
    reads.clear()
    assert 'queried_at' not in context_window.model_context_window_info('siwc/gpt-6.1-sol')
    assert reads == []
    assert 'queried_at' not in context_window.model_context_window_info('test-query-a:siwc/absent')


@pytest.mark.parametrize('timestamp', [None, 0, -1, True, '1794470000', float('inf')])
def test_old_or_invalid_query_time_is_omitted(monkeypatch, timestamp):
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc', lambda _: {
        'models': [{'slug': 'gpt-6-astra', 'context_window': 272_000, '_catalog_queried_at': 999}],
        'models_at': timestamp,
    })
    info = context_window.model_context_window_info('test-query-legacy:siwc/gpt-6-astra')
    assert info == {'tokens': 272_000, 'source': 'provider', 'is_fallback': False}


def test_query_time_only_accompanies_the_provider_value(monkeypatch):
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc', lambda _: {
        'models': [{'slug': 'gpt-6.1-sol'}, {'slug': 'input-only', 'max_input_tokens': 16_000}],
        'models_at': 1_794_470_000,
    })
    mid = 'test-query-source:siwc/gpt-6.1-sol'
    assert context_window.model_context_window_info(mid) == {'tokens': 500_000, 'source': 'manual', 'is_fallback': True}
    assert context_window.model_context_window_info('test-query-source:siwc/input-only')['queried_at'] == 1_794_470_000
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: 99_000)
    assert context_window.model_context_window_info(mid) == {'tokens': 99_000, 'source': 'admin', 'is_fallback': False}
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    monkeypatch.setattr(model_config, '_resource_node_hub', SimpleNamespace(get_flops_model_context_length=lambda _: 40_000))
    assert context_window.model_context_window_info('flops_official:flops/test') == {'tokens': 40_000, 'source': 'node', 'is_fallback': False}


def test_real_refresh_store_updates_time_only_on_success(isolated, monkeypatch):
    owner = 'test-query-refresh'
    other = 'test-query-unchanged'
    mid = owner + ':siwc/gpt-6.1-sol'
    old_time, new_time = 1_794_460_000, 1_794_470_000
    for uid in (owner, other):
        siwc_tokens.set_user_siwc(uid, {'refresh_token': 'fixture-only-refresh', 'access_token': 'fixture-only-access',
            'models': [{'slug': 'gpt-6.1-sol', 'context_window': 500_000}], 'models_at': old_time})
    app = FastAPI(); app.include_router(api.router); app.include_router(siwc_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: owner
    client = TestClient(app)
    before = client.get('/api/models/config').json()
    assert before['model_context_window_info'][mid]['queried_at'] == old_time
    # Real serialized store, with only transport/token lookup replaced; root conftest isolates Redis.
    monkeypatch.setattr(siwc_tokens, 'get_valid_access_token', lambda uid: 'fixture-only-access' if uid == owner else pytest.fail('wrong owner'))
    monkeypatch.setattr(siwc_tokens, 'fetch_models', lambda _: [{'slug': 'gpt-6.1-sol', 'context_window': 272_000}])
    monkeypatch.setattr(siwc_tokens.time, 'time', lambda: new_time)
    assert client.post('/api/user/siwc/refresh-models').status_code == 200
    after = client.get('/api/models/config').json()
    assert after['model_context_window_info'][mid] == {
        'tokens': 272_000, 'source': 'provider', 'is_fallback': False, 'queried_at': new_time}
    assert after['model_context_windows']['siwc/gpt-6.1-sol'] == compress.model_max_input_tokens_for(mid) == 272_000
    assert context_window.model_context_window_info(other + ':siwc/gpt-6.1-sol')['queried_at'] == old_time
    assert all('queried_at' not in info for info in after['model_context_window_info'].values() if info['source'] != 'provider')
    def fail(_):
        raise siwc_tokens.SiwcError('fixture unavailable')
    monkeypatch.setattr(siwc_tokens, 'fetch_models', fail)
    monkeypatch.setattr(siwc_tokens.time, 'time', lambda: new_time + 100)
    assert client.post('/api/user/siwc/refresh-models').status_code == 502
    failed = client.get('/api/models/config').json()
    assert failed['model_context_window_info'][mid] == after['model_context_window_info'][mid]
    assert failed['siwc']['models_at'] == new_time
    assert 'fixture-only-' not in json.dumps(failed['model_context_window_info'])
    assert 'queried_at' not in failed['model_context_window_default_info']
    siwc_tokens.set_user_siwc(owner, {'refresh_token': 'fixture-only-refresh', 'needs_reauth': True,
        'models': [{'slug': 'gpt-6.1-sol', 'context_window': 272_000}], 'models_at': new_time})
    assert mid not in client.get('/api/models/config').json()['model_context_window_info']
    assert 'queried_at' not in context_window.model_context_window_info(mid)
