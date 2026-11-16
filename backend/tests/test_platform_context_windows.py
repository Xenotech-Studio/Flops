"""Real admin routes/parser/store; root conftest isolates SQLite and Redis."""
import copy
import json
from types import SimpleNamespace

import httpx
import pytest
import redis
from fastapi.testclient import TestClient

from infra import redis_clients
from agent.conversation_system import compress
from agent.llm_system import context_window, model_config, model_runtime_params, siwc_tokens
from agent.llm_system import platform_context_windows as platform
from subsystems.admin_system import api as admin


@pytest.fixture
def page(monkeypatch):
    import server
    uid, other = 'test-platform-admin-a', 'test-platform-admin-b'
    r = redis.Redis(decode_responses=True)
    r.delete(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    for owner in (uid, other, 'test-platform-ordinary'):
        r.set(f'user:{owner}', json.dumps({'id': owner}))
        r.set(f'access_token:{owner}:fixture-{owner}', 'fixture-device')
        r.set(f'access_token_lookup:fixture-{owner}', owner)
    monkeypatch.setattr(server.app.state, 'redis_user', r, raising=False)
    monkeypatch.setattr(redis_clients, 'redis_client_user', r)
    monkeypatch.setattr(admin, 'redis_client_user', r)
    monkeypatch.setattr(admin, 'ADMIN_USER_IDS', (uid, other))
    monkeypatch.setattr(admin, '_vision_test_source_block', lambda _: {})
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    monkeypatch.setattr(model_config, '_resource_node_hub', None)
    records = {owner: {'refresh_token': f'fixture-secret-{owner}', 'models_at': 100,
                       'models': [{'slug': 'catalog-sample'}]} for owner in (uid, other)}
    monkeypatch.setattr(siwc_tokens, '_load_record', lambda owner: copy.deepcopy(records.get(owner, {})))
    monkeypatch.setattr(siwc_tokens, '_store_record', lambda owner, value: records.__setitem__(owner, copy.deepcopy(value)))
    owners, network, completions = [], [], []
    monkeypatch.setattr(siwc_tokens, 'get_valid_access_token', lambda owner: owners.append(owner) or f'fixture-oauth-{owner}')
    wire = {'status': 200, 'models': [
        {'slug': 'catalog-sample', 'visibility': 'list', 'context_window': 500000, 'max_context_window': 872000, 'max_input_tokens': 450000},
        {'slug': 'gpt-6.1-sol', 'visibility': 'list'},
        {'slug': 'no-window', 'visibility': 'list', 'max_context_window': 872000},
        {'slug': 'hidden', 'visibility': 'hide', 'context_window': 999999},
    ]}
    original_client = httpx.Client
    def transport(request):
        assert request.method == 'GET' and request.url.path.endswith('/models')
        assert request.headers['Authorization'] == 'Bearer fixture-oauth-' + owners[-1]
        network.append((request.method, request.url.path))
        body = {'models': wire['models']} if wire['status'] == 200 else {'error': {'code': 'fixture_failure', 'message': 'fixture-secret-must-not-leak'}}
        return httpx.Response(wire['status'], json=wire.get('body', body))
    def client(**kwargs):
        kwargs.pop('proxy', None)
        return original_client(**kwargs, transport=httpx.MockTransport(transport))
    monkeypatch.setattr(siwc_tokens.httpx, 'Client', client)
    async def forbidden_completion(self, **kwargs):
        completions.append(kwargs)
        raise AssertionError('Directory query must never call a completion')
    monkeypatch.setattr(type(server._llm_stream_client), 'acompletion', forbidden_completion)
    context_window.MODEL_CONTEXT_CACHE.clear()
    api = TestClient(server.app)
    def post(body=None, owner=uid):
        return api.post('/api/admin/vision-test/context-windows/refresh', json=body or {'provider': 'siwc'},
                        headers={'Authorization': f'Bearer fixture-{owner}', 'X-Flops-Device-Id': 'fixture-device'})
    yield SimpleNamespace(uid=uid, other=other, r=r, records=records, wire=wire, owners=owners,
                          network=network, completions=completions, api=api, post=post)
    assert not completions
    r.delete(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    context_window.MODEL_CONTEXT_CACHE.clear()


def test_user_and_platform_directory_parser_agree_without_completion(page):
    p = page
    response = p.post(); assert response.status_code == 200, response.text
    data = response.json()
    assert p.owners == [p.uid] and p.network == [('GET', '/v1/models')]
    assert data['updated_count'] == 1
    assert set(data['models']) == {'siwc/catalog-sample'}
    assert set(data['missing_window_models']) == {'siwc/gpt-6.1-sol', 'siwc/no-window'}
    record = data['models']['siwc/catalog-sample']
    own = context_window.model_context_window_info(p.uid + ':siwc/catalog-sample')
    assert own == {'tokens': 450000, 'source': 'provider', 'is_fallback': False, 'queried_at': p.records[p.uid]['models_at']}
    assert record['tokens'] == own['tokens'] and record['queried_at'] == own['queried_at']
    assert record['source'] == 'platform_query' and record['is_fallback'] is True
    stored = p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    assert list(stored) == ['siwc/catalog-sample']
    public = json.dumps([data, stored])
    assert all(s not in public for s in (p.uid, p.other, 'secret', 'oauth', 'Authorization', '872000'))
    assert not platform.get_platform_context_record('openrouter/catalog-sample')
    assert platform.get_platform_context_record(p.other + ':siwc/catalog-sample') == record
    assert not platform.get_platform_context_record('siwc/gpt-6.1-sol')


def test_priority_owner_isolation_new_query_and_budget_consistency(page, monkeypatch):
    p = page; mid = p.other + ':siwc/catalog-sample'
    assert context_window.model_context_window_info(mid)['tokens'] == 32768
    assert p.post().status_code == 200
    shared = context_window.model_context_window_info(mid)
    assert shared['source'] == 'platform_query' and shared['tokens'] == 450000 and shared['is_fallback']
    assert compress.model_max_input_tokens_for(mid) == shared['tokens']
    assert context_window.model_context_window_info('siwc/catalog-sample') == shared
    p.records[p.other]['models'] = [{'slug': 'catalog-sample', 'context_window': 200000}]
    p.records[p.other]['models_at'] = 12345
    assert context_window.model_context_window_info(mid) == {'tokens': 200000, 'source': 'provider', 'is_fallback': False, 'queried_at': 12345}
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: 100000)
    assert context_window.model_context_window_info(mid) == {'tokens': 100000, 'source': 'admin', 'is_fallback': False}
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    p.records[p.other]['models'] = [{'slug': 'catalog-sample'}]
    p.wire['models'][0]['context_window'] = 300000
    assert p.post().status_code == 200
    assert context_window.model_context_window_info(mid)['tokens'] == 300000
    assert compress.model_max_input_tokens_for(mid) == 300000


def test_shared_and_dynamic_checked_before_warm_static_cache(monkeypatch, page):
    mid = 'test-platform-owner:deepseek/deepseek-flash'
    assert context_window.model_context_window_info(mid)['source'] == 'manual'
    assert mid in context_window.MODEL_CONTEXT_CACHE
    shared = {'tokens': 234567, 'source': 'platform_query', 'is_fallback': True, 'queried_at': 123456}
    monkeypatch.setattr(platform, 'get_platform_context_window', lambda _: shared.copy())
    assert context_window.model_context_window_info(mid) == shared
    shared['tokens'] = 345678
    assert context_window.model_context_window_info(mid)['tokens'] == 345678
    monkeypatch.setattr(model_config, 'manual_context_window_info', lambda _: {'tokens': 400000, 'source': 'node', 'is_fallback': False})
    assert context_window.model_context_window_info(mid)['source'] == 'node'


@pytest.mark.parametrize('status', [401, 429, 500])
def test_failed_query_keeps_old_record_and_time_and_redacts_error(page, status):
    p = page; assert p.post().status_code == 200
    before = p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    p.wire['status'] = status
    result = p.post()
    assert result.status_code == (401 if status == 401 else 502)
    assert '旧平台记录已保留' in result.json()['detail']
    assert 'fixture-secret' not in result.text
    assert p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH) == before


def test_no_window_does_not_overwrite_success_or_promote_static(page):
    p = page; assert p.post().status_code == 200
    before = p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    p.wire['models'] = [{'slug': 'catalog-sample', 'visibility': 'list', 'max_context_window': 900000},
                        {'slug': 'gpt-6.1-sol', 'visibility': 'list'}]
    result = p.post().json()
    assert result['status'] == 'no_window' and result['updated_count'] == 0
    assert p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH) == before
    assert context_window.model_context_window_info(p.uid + ':siwc/catalog-sample')['source'] == 'platform_query'


def test_only_admin_self_account_can_query_and_shared_record_grants_no_oauth(page):
    p = page
    assert p.post(owner='test-platform-ordinary').status_code == 403
    assert p.post({'provider': 'openrouter'}).status_code == 400
    assert p.post({'provider': 'siwc', 'owner': p.other}).status_code == 400
    assert p.post({'provider': 'siwc', 'model_id': p.other + ':siwc/catalog-sample'}).status_code == 400
    assert not p.owners and not p.network
    assert p.post().status_code == 200
    denied = p.api.post('/api/admin/vision-test/run', headers={'Authorization': f'Bearer fixture-{p.other}'},
                        json={'model_id': p.uid + ':siwc/catalog-sample', 'test_kind': 'basic_text'})
    assert denied.status_code == 403
    catalog = p.api.get('/api/admin/vision-test/catalog', headers={'Authorization': f'Bearer fixture-{p.other}'}).json()
    row = next(row for row in catalog['models'] if row['model_id'] == p.other + ':siwc/catalog-sample')
    assert row['platform_context_window']['tokens'] == 450000
    assert row['context_window_info'] == context_window.model_context_window_info(row['model_id'])
    assert row['context_window_info']['source'] == 'platform_query'
    assert all(not row['model_id'].startswith(p.uid + ':') for row in catalog['models'])
    assert catalog['context_window_query_channels'] == [{'provider': 'siwc', 'label': 'ChatGPT OAuth', 'connected': True}]
    assert p.owners == [p.uid]


def test_user_refresh_does_not_publish_platform_records(page):
    p = page
    response = p.api.post('/api/user/siwc/refresh-models', headers={'Authorization': f'Bearer fixture-{p.uid}'})
    assert response.status_code == 200
    assert not p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    assert context_window.model_context_window_info(p.uid + ':siwc/catalog-sample')['tokens'] == 450000


@pytest.mark.parametrize('value', [None, 0, -1, True, '500000'])
def test_missing_invalid_provider_window_not_published(page, value):
    p = page; p.wire['models'] = [{'slug': 'catalog-sample', 'visibility': 'list', 'context_window': value}]
    assert p.post().json()['updated_count'] == 0
    assert not p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH)


def test_reader_allowlists_fields_and_rejects_corruption(page):
    p = page; assert p.post().status_code == 200
    key = platform.PLATFORM_CONTEXT_WINDOWS_HASH; mid = 'siwc/catalog-sample'
    record = json.loads(p.r.hget(key, mid))
    p.r.hset(key, mid, json.dumps({**record, 'owner': p.uid, 'secret': 'fixture-secret'}))
    assert platform.get_platform_context_record(mid) == record
    p.r.hset(key, mid, '{broken')
    assert platform.get_platform_context_record(mid) is None


def test_malformed_directory_is_an_error_and_preserves_both_caches(page):
    p = page; assert p.post().status_code == 200
    before = p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH)
    account = copy.deepcopy(p.records[p.uid])
    p.wire['body'] = {'unexpected': []}
    response = p.post()
    assert response.status_code == 502
    assert p.records[p.uid] == account
    assert p.r.hgetall(platform.PLATFORM_CONTEXT_WINDOWS_HASH) == before


def test_catalog_window_info_matches_shared_budget_for_every_row_without_query(page, monkeypatch):
    p = page
    monkeypatch.setattr(admin, 'build_all_models_catalog_map', lambda: {
        'Manual': 'deepseek/deepseek-flash', 'Unknown': 'test-no-provider/test-unknown-model',
    })
    result = p.api.get('/api/admin/vision-test/catalog', headers={'Authorization': f'Bearer fixture-{p.uid}'})
    assert result.status_code == 200
    catalog = result.json()
    assert catalog['context_window_default_info'] == context_window.default_context_window_info()
    rows = {row['model_id']: row for row in catalog['models']}
    assert rows['deepseek/deepseek-flash']['context_window_info']['source'] == 'manual'
    assert rows['test-no-provider/test-unknown-model']['context_window_info'] == catalog['context_window_default_info']
    assert rows[p.uid + ':siwc/catalog-sample']['context_window_info'] == {
        'tokens': 32768, 'source': 'default', 'is_fallback': True}
    for row in rows.values():
        info = row['context_window_info']
        assert info == context_window.model_context_window_info(row['model_id'])
        assert info['tokens'] == compress.model_max_input_tokens_for(row['model_id']) > 0
        assert row['platform_context_window'] is None
    assert not p.owners and not p.network and not p.completions


def test_catalog_keeps_own_provider_and_admin_priority_over_platform(page, monkeypatch):
    p = page
    assert p.post().status_code == 200
    mid = p.other + ':siwc/catalog-sample'
    p.records[p.other]['models'] = [{'slug':'catalog-sample','context_window':200000}]
    p.records[p.other]['models_at'] = 12345
    def row():
        response = p.api.get('/api/admin/vision-test/catalog', headers={'Authorization': f'Bearer fixture-{p.other}'})
        assert response.status_code == 200
        return next(r for r in response.json()['models'] if r['model_id'] == mid)
    assert row()['platform_context_window']['tokens'] == 450000
    assert row()['context_window_info'] == {'tokens':200000,'source':'provider','is_fallback':False,'queried_at':12345}
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda model: 100000 if model == mid else None)
    assert row()['context_window_info'] == {'tokens':100000,'source':'admin','is_fallback':False}
    assert p.owners == [p.uid] and len(p.network) == 1
