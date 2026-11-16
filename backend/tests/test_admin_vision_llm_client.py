"""Actual admin routes -> shared client -> real provider converters, with isolated stores."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
import redis

from agent.llm_system import auxiliary_model, model_config, responses_backend, siwc_tokens
from subsystems.admin_system import api as admin
from subsystems.admin_system.llm_probe import safe_error, safe_parameters


@pytest.fixture
def page(monkeypatch):
    import server

    uid = 'test-vision-admin-a'
    other = 'test-vision-admin-b'
    r = redis.Redis(decode_responses=True)
    for owner in (uid, other, 'test-vision-nonadmin'):
        r.set(f'user:{owner}', json.dumps({'id': owner}))
        r.set(f'access_token:{owner}:fixture-{owner}', 'fixture-device')
        r.set(f'access_token_lookup:fixture-{owner}', owner)
    monkeypatch.setattr(server.app.state, 'redis_user', r, raising=False)
    monkeypatch.setattr(admin, 'redis_client_user', r)
    monkeypatch.setattr(admin, 'ADMIN_USER_IDS', (uid, other))
    monkeypatch.setattr(model_config, 'get_flops_online_model_ids', lambda: ['flops/test-online'])
    monkeypatch.setattr(model_config.official_subscription, 'get_user_package_market_ids', lambda _: [])
    models = {uid: [{'slug': 'gpt-6.1-sol', 'display_name': 'fixture SIWC',
                     'supported_reasoning_levels': [{'effort': e} for e in ('low', 'medium', 'high', 'xhigh', 'max')],
                     'default_reasoning_level': 'low', 'supports_reasoning_summaries': True}],
              other: [{'slug': 'gpt-5.6-luna', 'display_name': 'other account'}]}
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', lambda user: models.get(user, []))
    resolved = []
    def key(model_id, **_):
        resolved.append(model_id)
        return 'fixture-secret-key'
    monkeypatch.setattr(auxiliary_model, 'get_litellm_api_key', key)
    monkeypatch.delenv('FLOPS_DEEPSEEK_RESPONSES', raising=False)
    monkeypatch.delenv('FLOPS_ZHIPU_RESPONSES', raising=False)
    logs = []
    monkeypatch.setattr(admin, '_write_llm_request_log', lambda **kw: logs.append(kw['payload']))
    monkeypatch.setattr(admin, '_vision_test_source_block', lambda _: {})
    capabilities = []
    monkeypatch.setattr(admin, '_persist_vision_capability', lambda *a, **kw: capabilities.append((a, kw)) or {})
    monkeypatch.setattr(admin, '_get_model_vision_capabilities', lambda _: {k: {} for k in ('image_understanding', 'text_reading', 'thinking', 'thinking_adaptive', 'thinking_disabled', 'basic_text')})
    states = {}
    monkeypatch.setattr(admin, '_persist_admin_vision_row_state_branch', lambda mid, kind, out: states.setdefault(mid, {}).update({kind: out}))
    monkeypatch.setattr(admin, '_load_all_admin_vision_row_states', lambda: states)
    # Image transport is irrelevant to these protocol fixtures; actual images are probed separately.
    monkeypatch.setattr(admin, 'materialize_image_urls_as_base64_for_model', lambda msgs, _: msgs)
    calls, wire = [], []
    behavior = {'terminal': 'completed', 'tools': False, 'reply': 'fixture answer', 'summary': 'visible summary', 'judge_failure': False}
    singleton = server._llm_stream_client
    assert admin._llm_stream_client is singleton
    original = type(singleton).acompletion
    async def observe(self, **kwargs):
        assert self is singleton
        calls.append({k: v for k, v in kwargs.items() if k not in ('api_key', 'messages')})
        return await original(self, **kwargs)
    monkeypatch.setattr(type(singleton), 'acompletion', observe)

    async def events(payload, token, config):
        assert token == 'fixture-secret-key'
        wire.append((config.name, payload))
        text = behavior['summary']
        if config.emit_reasoning_summary:
            yield {'type': 'response.reasoning_summary_text.delta', 'item_id': 'rs', 'summary_index': 0, 'delta': text}
            yield {'type': 'response.reasoning_summary_text.done', 'item_id': 'rs', 'summary_index': 0, 'text': text}
        else:
            yield {'type': 'response.reasoning_text.delta', 'delta': text}
        yield {'type': 'response.output_text.delta', 'delta': '{"pass":true,"reason":"fixture verdict"}' if '只输出一行 JSON' in str(payload) else behavior['reply']}
        if behavior['tools']:
            yield {'type': 'response.output_item.added', 'output_index': 0, 'item': {'id': 'item1', 'type': 'function_call', 'call_id': 'call1', 'name': 'never_execute'}}
            for delta in ('{"x":', '1}'):
                yield {'type': 'response.function_call_arguments.delta', 'item_id': 'item1', 'delta': delta}
        if behavior['terminal'] == 'disconnect':
            return
        if config.emit_reasoning_summary:
            item = {'type': 'reasoning', 'id': 'rs', 'summary': [],
                    'encrypted_content': behavior.get('encrypted', '')}
            event_type = 'response.output_item.added' if behavior.get('incomplete_item') else 'response.output_item.done'
            yield {'type': event_type, 'output_index': 0, 'item': item}
        response = {'usage': {'input_tokens': 20, 'output_tokens': 5, 'total_tokens': 25,
                              'input_tokens_details': {'cached_tokens': 3}, 'output_tokens_details': {'reasoning_tokens': 2}}}
        if config.emit_reasoning_summary and not behavior.get('incomplete_item'):
            response['output'] = [item]  # completed snapshot must not double-count item.done
        if behavior['terminal'] == 'incomplete':
            response['incomplete_details'] = {'reason': 'max_output_tokens'}
        elif behavior['terminal'] == 'failed':
            response['error'] = {'message': 'fixture failure'}
        yield {'type': 'response.' + behavior['terminal'], 'response': response}
    monkeypatch.setattr(responses_backend, 'iter_responses_events', events)

    async def legacy(**kwargs):
        wire.append(('litellm', {'model': kwargs['model'], 'stream': kwargs['stream']}))
        judge = '只输出一行 JSON' in str(kwargs.get('messages'))
        async def stream():
            reply = '{"pass":true,"reason":"fixture verdict"}' if judge else behavior['reply']
            yield {'choices': [{'delta': {'content': reply, 'reasoning_content': behavior['summary']}}]}
            if behavior['tools']:
                for fragment in ({'id': 'call1', 'function': {'name': 'never_execute', 'arguments': '{"x":'}}, {'function': {'arguments': '1}'}}):
                    yield {'choices': [{'delta': {'tool_calls': [{'index': 0, **fragment}]}}]}
            if behavior['terminal'] == 'disconnect':
                return
            if behavior['terminal'] == 'failed' or (judge and behavior['judge_failure']):
                raise RuntimeError('wire failure fixture-secret-key Authorization: Bearer fixture-header-token')
            yield {'choices': [{'delta': {}, 'finish_reason': 'length' if behavior['terminal'] == 'incomplete' else ('tool_calls' if behavior['tools'] else 'stop')}]}
            # Repeated complete usage snapshots must not be summed; unrecognized data must not leak.
            usage = {'prompt_tokens': 20, 'completion_tokens': 5, 'total_tokens': 25,
                     'prompt_tokens_details': {'cached_tokens': 3}, 'oauth': 'fixture-secret-key'}
            for _ in range(2):
                yield {'choices': [], 'usage': usage}
        return stream()
    monkeypatch.setattr(type(singleton), '_litellm_stream', staticmethod(legacy))

    async def request(method, path, body=None, owner=uid):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as c:
            return await c.request(method, path, json=body, headers={'Authorization': f'Bearer fixture-{owner}'})
    return type('Page', (), dict(uid=uid, other=other, models=models, calls=calls, wire=wire, logs=logs,
                                states=states, capabilities=capabilities, behavior=behavior, resolved=resolved,
                                request=staticmethod(request)))


def run(page, kind='basic_text', model=None, **extra):
    return asyncio.run(page.request('POST', '/api/admin/vision-test/run',
        {'model_id': model or f'{page.uid}:siwc/gpt-6.1-sol', 'test_kind': kind, 'save_llm_logs': True, **extra}))


def test_catalog_preserves_static_online_and_only_requesting_siwc(page):
    for owner, slug in ((page.uid, 'gpt-6.1-sol'), (page.other, 'gpt-5.6-luna')):
        resp = asyncio.run(page.request('GET', '/api/admin/vision-test/catalog', owner=owner))
        assert resp.status_code == 200
        rows = resp.json()['models']
        mids = [r['model_id'] for r in rows]
        assert 'flops/test-online' in mids
        assert 'deepseek/deepseek-flash' in mids
        own = [r for r in rows if ':siwc/' in r['model_id']]
        assert len(own) == 1 and own[0]['model_id'] == f'{owner}:siwc/{slug}'
        assert own[0]['label'].startswith('ChatGPT · ')
    page.models[page.uid] = []
    assert not any(':siwc/' in r['model_id'] for r in asyncio.run(page.request('GET', '/api/admin/vision-test/catalog')).json()['models'])
    # Window fallback resolution may inspect static LiteLLM model aliases, but
    # listing must never resolve an OAuth request or call the completion client.
    assert all(':siwc/' not in mid and not mid.startswith('siwc/') for mid in page.resolved)
    assert not page.calls and not page.wire
    assert all(row['context_window_info']['tokens'] > 0 for row in rows)


@pytest.mark.parametrize('model,backend', [('siwc/gpt-6.1-sol', 'siwc'), ('deepseek/deepseek-flash', 'deepseek'),
                                          ('zhipu-coding/glm-5.3', 'zhipu-coding'), ('dashscope/qwen-plus', 'litellm')])
def test_actual_route_uses_same_client_and_real_converters(page, model, backend):
    logical = f'{page.uid}:{model}' if backend == 'siwc' else model
    resp = run(page, model=logical)
    assert resp.status_code == 200
    out = resp.json()
    assert out['ok'] and out['pass'] and out['subject_reply'] == 'fixture answer'
    assert out['thinking'] == 'visible summary'
    assert 'LLMStreamClient' in out['via']
    assert page.wire[0][0] == backend
    assert len(page.calls) == 1
    assert page.calls[0].get('flops_backend', 'litellm') == backend
    if backend == 'siwc':
        assert page.wire[0][1]['reasoning'] == {'effort': 'low', 'summary': 'auto'}
        assert out['reasoning_kind'] == 'summary'
    usage_log = page.logs[-1]
    assert usage_log['usage_tokens'] == {'prompt_tokens': 20, 'completion_tokens': 5, 'total_tokens': 25}
    assert usage_log['response']['finish_reason'] == 'stop'
    assert usage_log['context_cache']['cached_tokens'] == 3
    assert 'fixture-secret-key' not in json.dumps([out, page.logs, page.states])
    assert page.capabilities and logical in page.states


@pytest.mark.parametrize('terminal', ['incomplete', 'failed', 'disconnect'])
@pytest.mark.parametrize('model', ['siwc/gpt-6.1-sol', 'dashscope/qwen-plus', 'deepseek/deepseek-flash', 'zhipu-coding/glm-5.3'])
def test_partial_output_never_passes_or_updates_capability(page, terminal, model):
    page.behavior['terminal'] = terminal
    logical = f'{page.uid}:{model}' if model.startswith('siwc/') else model
    out = run(page, model=logical).json()
    assert out['ok'] is False and out.get('pass') is not True
    assert not page.capabilities
    assert page.logs[-1]['response']['subject_reply'] == 'fixture answer'
    assert page.logs[-1]['response']['stream_error']
    if terminal == 'incomplete':
        assert page.logs[-1]['response']['finish_reason'] == 'length'
    assert 'fixture-secret-key' not in json.dumps([out, page.logs, page.states])
    assert 'fixture-header-token' not in json.dumps([out, page.logs, page.states])


@pytest.mark.parametrize('model', ['siwc/gpt-6.1-sol', 'dashscope/qwen-plus', 'deepseek/deepseek-flash', 'zhipu-coding/glm-5.3'])
def test_tool_chunks_assembled_retained_and_never_executed(page, model):
    page.behavior['tools'] = True
    logical = f'{page.uid}:{model}' if model.startswith('siwc/') else model
    out = run(page, model=logical).json()
    assert not out['ok'] and not page.capabilities
    response = page.logs[-1]['response']
    assert response['finish_reason'] == 'tool_calls'
    assert response['tool_calls'] == [{'id': 'call1', 'type': 'function', 'function': {'name': 'never_execute', 'arguments': '{"x":1}'}}]


@pytest.mark.parametrize('kind', ['thinking_disabled', 'thinking_adaptive'])
def test_undeclared_siwc_mode_skips_without_fallback_or_capability_write(page, kind):
    out = run(page, kind=kind).json()
    assert out['unsupported'] and out['pass'] is None
    assert any(isinstance(v, dict) and 'unsupported_thinking_mode' in v.get('skip_reason', '') for v in out.values())
    assert not page.calls and not page.resolved and not page.capabilities


@pytest.mark.parametrize('logical', ['test-vision-admin-b:siwc/gpt-5.6-luna', 'test-vision-admin-b:deepseek/deepseek-flash',
                                      'siwc/gpt-6.1-sol', 'flops_official:siwc/gpt-6.1-sol', 'test-vision-admin-a:siwc/unknown'])
def test_model_owner_rejected_before_any_credentials_are_read(page, logical):
    assert run(page, model=logical).status_code == 403
    r = asyncio.run(page.request('POST', '/api/admin/llm-gateway/test-litellm', {'model_id': logical}))
    assert r.status_code == 403
    assert not page.resolved and not page.calls


def test_row_state_isolation_and_nonadmin(page):
    page.states.update({f'{page.uid}:siwc/gpt-6.1-sol': {}, f'{page.other}:siwc/gpt-5.6-luna': {}, 'deepseek/deepseek-flash': {}})
    out = asyncio.run(page.request('GET', '/api/admin/vision-test/row-state')).json()['models']
    assert set(out) == {f'{page.uid}:siwc/gpt-6.1-sol', 'deepseek/deepseek-flash'}
    assert asyncio.run(page.request('GET', '/api/admin/vision-test/catalog', owner='test-vision-nonadmin')).status_code == 403


def test_judge_and_subject_share_singleton_and_judge_is_streamed(page):
    out = run(page, kind='image_understanding').json()
    assert out['ok'] and out['pass'] and out['judge']['reason'] == 'fixture verdict'
    assert len(page.calls) == 2
    assert [w[0] for w in page.wire] == ['siwc', 'litellm']
    assert all(c['stream'] is True for c in page.calls)
    assert page.logs[-1]['finish_reason'] == 'stop'
    assert page.logs[-1]['usage_tokens']['total_tokens'] == 25
    assert 'fixture-secret-key' not in json.dumps(page.logs)


def test_failed_judge_does_not_turn_into_a_capability_verdict(page):
    page.behavior['judge_failure'] = True
    out = run(page, kind='image_understanding').json()
    assert not out['ok'] and out['pass'] is None and out['judge_error']
    assert not page.capabilities
    assert 'fixture-secret-key' not in json.dumps([out, page.logs])


def test_legacy_helper_endpoint_keeps_backend_and_summary(page):
    out = asyncio.run(page.request('POST', '/api/admin/llm-gateway/test-litellm', {'model_id': f'{page.uid}:siwc/gpt-6.1-sol'})).json()
    assert out['ok'] and out['reply'] == 'fixture answer' and out['thinking'] == 'visible summary'
    assert page.calls[0]['flops_backend'] == 'siwc'


def test_missing_summary_does_not_claim_no_hidden_thinking(page):
    page.behavior['summary'] = ''
    out = run(page).json()
    assert out['pass'] and out['thinking'] is None and out['reasoning_kind'] == 'summary'
    assert [a[0][1] for a in page.capabilities] == ['basic_text']


def test_parameter_preview_and_sdk_error_never_leak_nested_credentials():
    params = {'api_key': 'fixture-key', 'extra_headers': {'Authorization': 'Bearer fixture-auth'},
              'access_token': 'fixture-access', 'api_base': 'https://fixture:user@example.test/?key=fixture-key',
              'flops_backend': 'siwc', 'reasoning_effort': 'xhigh', 'reasoning_summary': 'auto',
              'extra_body': {'access_token': 'fixture-nested', 'thinking': {'type': 'enabled'}}, 'max_tokens': 120}
    safe = safe_parameters(params)
    assert safe == {'flops_backend': 'siwc', 'reasoning_effort': 'xhigh', 'reasoning_summary': 'auto',
                    'extra_body': {'thinking': {'type': 'enabled'}}, 'max_tokens': 120}
    err = safe_error(RuntimeError('fixture-key fixture-access fixture-nested Bearer fixture-auth'), params)
    assert 'fixture-' not in err


def test_frontend_displays_market_id_but_keeps_owner_for_execution():
    import server
    source = (Path(server.__file__).resolve().parent / 'FlopsWeb/src/pages/Admin.jsx').read_text()
    assert 'const mid = row.model_id;' in source
    assert 'const marketId = marketIdOf(mid);' in source
    assert '{marketId}' in source
    assert 'runVisionTestsParallelForModel(mid)' in source


def test_siwc_judge_preserves_backend_marker_and_summary(page, monkeypatch):
    monkeypatch.setattr(admin, 'FLOPS_VISION_TEST_JUDGE_MODEL', f'{page.uid}:siwc/gpt-6.1-sol')
    out = run(page, kind='image_understanding').json()
    assert out['ok'] and out['pass']
    assert [w[0] for w in page.wire] == ['siwc', 'siwc']
    assert all(c['flops_backend'] == 'siwc' for c in page.calls)
    assert page.logs[-1]['reasoning_kind'] == 'summary'
    assert page.logs[-1]['thinking'] == 'visible summary'


def test_catalog_label_collision_does_not_drop_legacy_model(page, monkeypatch):
    monkeypatch.setattr(admin, 'build_all_models_catalog_map', lambda: {'ChatGPT · fixture SIWC': 'flops/test-online'})
    rows = asyncio.run(page.request('GET', '/api/admin/vision-test/catalog')).json()['models']
    assert {(x['label'], x['model_id']) for x in rows} == {
        ('ChatGPT · fixture SIWC', 'flops/test-online'),
        ('ChatGPT · fixture SIWC (2)', f'{page.uid}:siwc/gpt-6.1-sol')}


def test_same_market_shares_capabilities_without_sharing_oauth_or_result_details(page, monkeypatch):
    """Actual routes and Redis persistence: shared capability, owner-bound calls/details."""
    import server
    from agent.llm_system import vision_caps

    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(server, 'redis_client_user', r)
    monkeypatch.setattr(vision_caps.redis_clients, 'redis_client_user', r)
    monkeypatch.setattr(admin, '_get_model_vision_capabilities', vision_caps.get_model_vision_capabilities)
    monkeypatch.setattr(admin, '_persist_vision_capability', vision_caps.persist_vision_capability)
    monkeypatch.setattr(admin, '_persist_admin_vision_row_state_branch', server._persist_admin_vision_row_state_branch)
    monkeypatch.setattr(admin, '_load_all_admin_vision_row_states', server._load_all_admin_vision_row_states)
    page.models[page.other] = [dict(page.models[page.uid][0])]
    market = 'siwc/gpt-6.1-sol'
    ids = [f'{owner}:{market}' for owner in (page.uid, page.other)]

    assert run(page, model=ids[0]).json()['pass'] is True
    assert r.hexists(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, market)
    assert all(not r.hexists(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, mid) for mid in ids)
    assert vision_caps.get_model_vision_capabilities(ids[0]) == vision_caps.get_model_vision_capabilities(ids[1])
    assert not vision_caps.get_model_vision_capabilities('openai/gpt-6.1-sol')['basic_text']['supports']
    for owner, mid in zip((page.uid, page.other), ids):
        catalog = asyncio.run(page.request('GET', '/api/admin/vision-test/catalog', owner=owner)).json()['models']
        rows = [row for row in catalog if ':siwc/' in row['model_id']]
        assert len(rows) == 1 and rows[0]['model_id'] == mid and rows[0]['supports_basic_text']

    page.behavior['reply'] = 'second owner response'
    out = asyncio.run(page.request('POST', '/api/admin/vision-test/run',
        {'model_id': ids[1], 'test_kind': 'basic_text', 'save_llm_logs': False}, owner=page.other)).json()
    assert out['pass'] is True and out['model_id'] == ids[1]
    for owner, mid, reply in zip((page.uid, page.other), ids, ('fixture answer', 'second owner response')):
        states = asyncio.run(page.request('GET', '/api/admin/vision-test/row-state', owner=owner)).json()['models']
        assert mid in states and states[mid]['basic']['data']['subject_reply'] == reply
        assert all(other_mid not in states for other_mid in ids if other_mid != mid)
    assert all(r.hexists(server.FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH, mid) for mid in ids)
    assert not r.hexists(server.FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH, market)

    before = (len(page.resolved), len(page.calls))
    assert run(page, model=ids[1]).status_code == 403
    assert asyncio.run(page.request('POST', '/api/admin/vision-test/run',
        {'model_id': ids[0], 'test_kind': 'basic_text'}, owner=page.other)).status_code == 403
    assert (len(page.resolved), len(page.calls)) == before


@pytest.mark.parametrize('summary,encrypted,passed,sources', [
    ('想', '', True, ['reasoning_summary']),
    ('', 'fixture-upstream-encrypted', True, ['encrypted_content']),
    ('短摘要', 'fixture-upstream-encrypted', True, ['reasoning_summary', 'encrypted_content']),
    ('', '', False, []),
    ('   ', '   ', False, []),
])
def test_siwc_thinking_uses_actual_nonempty_evidence_not_accepted_effort_or_usage(page, summary, encrypted, passed, sources):
    page.behavior.update(summary=summary, encrypted=encrypted)
    out = run(page, kind='thinking').json()
    assert out['ok'] and out['pass'] is passed and out['finish_reason'] == 'stop'
    assert out['reasoning_evidence'] == {
        'sources': sources, 'reasoning_summary_chars': len(summary.strip()),
        'encrypted_content_chars': len(encrypted.strip()),
    }
    assert out['thinking_kwargs'] == {'reasoning_effort': 'high', 'reasoning_summary': 'auto'}
    assert len(page.calls) == 1 and page.calls[0]['flops_backend'] == 'siwc'
    assert page.wire[0][1]['reasoning'] == {'effort': 'high', 'summary': 'auto'}
    assert 'reasoning.encrypted_content' in page.wire[0][1]['include']
    assert page.capabilities[0][0][1:] == ('thinking', passed)
    assert page.capabilities[0][1]['evidence'] == out['reasoning_evidence']
    assert 'fixture-upstream-encrypted' not in json.dumps([out, page.logs, page.states, page.capabilities])
    if not passed:
        assert '证据不足' in out['judge']['reason'] and '不代表模型没有思考' in out['judge']['reason']
        assert page.logs[-1]['usage_tokens']['total_tokens'] == 25


def test_siwc_plain_inline_thinking_and_incomplete_encrypted_item_are_not_evidence(page):
    page.behavior.update(summary='', reply='<thinking>not a summary event</thinking>answer',
                         encrypted='fixture-incomplete-encrypted', incomplete_item=True)
    out = run(page, kind='thinking').json()
    assert out['ok'] and out['pass'] is False and out['thinking'] is None
    assert out['reasoning_evidence']['sources'] == []
    assert 'fixture-incomplete-encrypted' not in json.dumps([out, page.logs])


@pytest.mark.parametrize('levels,effort', [(['none','xhigh'], 'xhigh'), (['minimal'], 'minimal'),
                                          (['low','high','max'], 'high')])
def test_siwc_thinking_selects_declared_positive_effort_without_changing_default(page, levels, effort):
    model = page.models[page.uid][0]
    model['supported_reasoning_levels'] = [{'effort': x} for x in levels]
    model['default_reasoning_level'] = levels[0]
    out = run(page, kind='thinking').json()
    assert out['pass'] and out['thinking_kwargs']['reasoning_effort'] == effort
    assert page.wire[0][1]['reasoning']['effort'] == effort
    assert model['default_reasoning_level'] == levels[0]


@pytest.mark.parametrize('levels', [[], ['none']])
def test_siwc_thinking_without_positive_effort_skips_without_credentials(page, levels):
    page.models[page.uid][0]['supported_reasoning_levels'] = [{'effort': e} for e in levels]
    out = run(page, kind='thinking').json()
    assert out['unsupported'] and out['pass'] is None
    assert not page.calls and not page.resolved and not page.capabilities


def test_siwc_adaptive_and_disabled_skips_do_not_prevent_ordinary_thinking(page):
    for kind in ('thinking_adaptive', 'thinking_disabled'):
        assert run(page, kind=kind).json()['unsupported']
    assert run(page, kind='thinking').json()['pass'] is True
    assert len(page.calls) == 1


@pytest.mark.parametrize('encrypted,passed', [('', True), ('fixture-encrypted', False)])
def test_siwc_declared_none_observes_encrypted_evidence(page, encrypted, passed):
    page.models[page.uid][0]['supported_reasoning_levels'].append({'effort': 'none'})
    page.behavior.update(summary='', encrypted=encrypted)
    out = run(page, kind='thinking_disabled').json()
    assert out['ok'] and out['pass'] is passed
    assert page.wire[0][1]['reasoning']['effort'] == 'none'
    assert len(page.calls) == 1


@pytest.mark.parametrize('terminal,tools', [('incomplete',False), ('failed',False), ('disconnect',False), ('completed',True)])
def test_siwc_thinking_evidence_cannot_pass_error_truncation_or_unexecuted_tools(page, terminal, tools):
    page.behavior.update(terminal=terminal, tools=tools, summary='想', encrypted='fixture-encrypted')
    out = run(page, kind='thinking').json()
    assert out['ok'] is False and out.get('pass') is not True
    assert not page.capabilities
    assert 'fixture-encrypted' not in json.dumps([out, page.logs, page.states])


@pytest.mark.parametrize('model', ['deepseek/deepseek-flash','zhipu-coding/glm-5.3','dashscope/qwen-plus'])
@pytest.mark.parametrize('chars,thinking,adaptive', [(1,False,False),(300,True,False)])
def test_other_channels_keep_two_prompt_thresholds(page, model, chars, thinking, adaptive):
    page.behavior['summary'] = '想' * chars
    out = run(page, kind='thinking_adaptive', model=model).json()
    assert out['ok'] and out['pass_thinking'] is thinking and out['pass'] is adaptive
    assert len(page.calls) == 2 and len(out['adaptive_subcalls']) == 2
    assert [v[0][1] for v in page.capabilities] == ['thinking','thinking_adaptive']


def test_siwc_thinking_shared_safe_evidence_and_historical_adaptive_read_synthesis(page, monkeypatch):
    import server
    from agent.llm_system import vision_caps
    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(server, 'redis_client_user', r)
    monkeypatch.setattr(vision_caps.redis_clients, 'redis_client_user', r)
    for name, fn in [('_get_model_vision_capabilities', vision_caps.get_model_vision_capabilities),
                     ('_persist_vision_capability', vision_caps.persist_vision_capability),
                     ('_persist_admin_vision_row_state_branch', server._persist_admin_vision_row_state_branch),
                     ('_load_all_admin_vision_row_states', server._load_all_admin_vision_row_states)]:
        monkeypatch.setattr(admin, name, fn)
    market = 'siwc/gpt-6.1-sol'; own = f'{page.uid}:{market}'; other = f'{page.other}:{market}'
    page.models[page.other] = [dict(page.models[page.uid][0])]
    seed = {branch: {'supports': True, 'updated_at':'historical-time', 'last_run_id':'historical-run'}
            for branch in vision_caps.VISION_CAP_BRANCHES}
    r.hset(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, market, json.dumps(seed))
    r.hset(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, 'openai/gpt-6.1-sol', json.dumps(seed))
    server._persist_admin_vision_row_state_branch(own, 'thinking_adaptive', {'ok':True, 'pass':True, 'pass_thinking':True})
    raw_before = r.hget(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, market)
    caps = vision_caps.get_model_vision_capabilities(own)
    assert caps['thinking_adaptive'] == {'supports':False,'updated_at':None,'last_run_id':None,'unsupported':True}
    assert caps['image_understanding'] == seed['image_understanding']
    assert r.hget(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, market) == raw_before
    assert vision_caps.get_model_vision_capabilities('openai/gpt-6.1-sol')['thinking_adaptive']['supports']
    monkeypatch.setattr(model_config, 'build_user_catalog_map', lambda _: {'fixture': own})
    config = model_config.get_model_config_payload(page.uid)
    assert config['model_capabilities'][market]['thinking_adaptive']['supports'] is False
    state = asyncio.run(page.request('GET', '/api/admin/vision-test/row-state')).json()['models'][own]
    assert state['thinkingBoth']['data']['unsupported'] and state['thinkingBoth']['data']['pass'] is None
    raw_state = json.loads(r.hget(server.FLOPS_ADMIN_VISION_TEST_ROW_STATE_HASH, own))
    assert raw_state['thinkingBoth']['data']['pass'] is True  # no rewrite of old test detail
    page.behavior.update(summary='', encrypted='fixture-upstream-encrypted')
    out = run(page, kind='thinking', model=own).json()
    assert out['pass'] and out['model_thinking']['persisted']
    stored = json.loads(r.hget(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, market))
    assert stored['thinking']['evidence']['sources'] == ['encrypted_content']
    assert stored['image_understanding'] == seed['image_understanding']
    assert 'fixture-upstream-encrypted' not in json.dumps(stored)
    assert vision_caps.get_model_vision_capabilities(own) == vision_caps.get_model_vision_capabilities(other)
    assert not r.hexists(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, own)
    state = asyncio.run(page.request('GET', '/api/admin/vision-test/row-state')).json()['models'][own]
    assert state['thinking']['data']['vision_test_run_id'] == out['vision_test_run_id']
    before = len(page.calls), len(page.resolved)
    assert run(page, kind='thinking', model=other).status_code == 403
    assert (len(page.calls),len(page.resolved)) == before


@pytest.fixture
def codex_page(page, monkeypatch):
    from agent.llm_system import codex_catalog
    from infra import redis_clients
    monkeypatch.setattr(redis_clients, "redis_client_user", redis.Redis(db=7))
    models = {owner: [{"slug": "fixture-codex", "display_name": "Fixture Codex",
                       "context_window": 272000, "supported_reasoning_levels": ["low", "high"],
                       "default_reasoning_level": "low", "supports_reasoning_summaries": True}]
              for owner in (page.uid, page.other)}
    monkeypatch.setattr(codex_catalog, "cached_models", lambda uid: models.get(uid, []))
    page.codex_models = models
    page.codex_id = page.uid + ":codex/fixture-codex"
    return page


def test_codex_admin_catalog_owner_guard_and_shared_client(codex_page):
    p = codex_page
    rows = asyncio.run(p.request("GET", "/api/admin/vision-test/catalog")).json()["models"]
    own = [row for row in rows if ":codex/" in row["model_id"]]
    assert len(own) == 1 and own[0]["model_id"] == p.codex_id
    assert own[0]["context_window_info"]["tokens"] == 272000
    assert own[0]["context_window_info"]["source"] == "provider"
    for mid in (p.other + ":codex/fixture-codex", "codex/fixture-codex", "flops_official:codex/fixture-codex", p.uid + ":codex/missing"):
        assert run(p, model=mid).status_code == 403
    assert not p.calls
    out = run(p, model=p.codex_id).json()
    assert out["ok"] and out["pass"] and out["reasoning_kind"] == "summary"
    assert out["litellm_kwargs_preview"]["flops_backend"] == "codex"
    assert len(p.calls) == 1 and p.calls[0]["flops_backend"] == "codex"
    assert p.wire[0][0] == "codex"


@pytest.mark.parametrize("summary,encrypted,passed", [("想", "", True), ("", "private-codex-evidence", True), ("", "", False)])
def test_codex_admin_independent_evidence_and_unsupported_modes(codex_page, summary, encrypted, passed):
    p = codex_page
    for mode in ("thinking_adaptive", "thinking_disabled"):
        out = run(p, kind=mode, model=p.codex_id).json()
        assert out["unsupported"] and out["pass"] is None
    assert not p.calls and not p.capabilities
    p.behavior.update(summary=summary, encrypted=encrypted)
    out = run(p, kind="thinking", model=p.codex_id).json()
    assert out["ok"] and out["pass"] is passed and out["reasoning_kind"] == "summary"
    assert out["thinking_kwargs"] == {"reasoning_effort": "high", "reasoning_summary": "auto"}
    assert len(p.calls) == 1
    assert "private-codex-evidence" not in json.dumps([out, p.logs, p.states, p.capabilities])


@pytest.mark.parametrize("terminal", ["incomplete", "failed", "disconnect"])
def test_codex_admin_terminal_error_never_passes(codex_page, terminal):
    p = codex_page
    p.behavior.update(terminal=terminal, summary="摘要", encrypted="private-codex-evidence")
    out = run(p, kind="thinking", model=p.codex_id).json()
    assert out["ok"] is False and out.get("pass") is not True
    assert not p.capabilities


def test_codex_admin_shared_market_caps_and_declared_none(codex_page, monkeypatch):
    from agent.llm_system import vision_caps
    p = codex_page
    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(vision_caps.redis_clients, "redis_client_user", r)
    monkeypatch.setattr(admin, "_persist_vision_capability", vision_caps.persist_vision_capability)
    out = run(p, kind="thinking", model=p.codex_id).json()
    assert out["pass"] and out["model_thinking"]["persisted"]
    market = "codex/fixture-codex"
    assert r.hexists(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, market)
    assert not r.hexists(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH, p.codex_id)
    shared = vision_caps.get_model_vision_capabilities(p.other + ":" + market)
    assert shared["thinking"]["supports"] and shared["thinking_adaptive"]["unsupported"]
    assert not vision_caps.get_model_vision_capabilities("siwc/fixture-codex")["thinking"]["supports"]
    p.codex_models[p.uid][0]["supported_reasoning_levels"].append("none")
    p.behavior.update(summary="", encrypted="")
    disabled = run(p, kind="thinking_disabled", model=p.codex_id).json()
    assert disabled["pass"] and p.wire[-1][1]["reasoning"]["effort"] == "none"
