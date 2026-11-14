"""Offline routing/transport contracts; no real provider or web requests."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import litellm
import pytest

from agent.llm_system import auxiliary_model as aux, responses_backend, siwc_stream


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch, tmp_path):
    # Tool package imports transport infrastructure. Supply a disposable test RSA key.
    import config
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = tmp_path / 'test-transport.pem'
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    monkeypatch.setattr(config, 'FLOPS_TRANSPORT_PRIVATE_KEY_PATH', str(key_path), raising=False)
    global engine_crawler, tools, reading
    from agent.tools.search_engine import engine_crawler, tools
    from agent.tools.web_reading import goal_reading as reading

    monkeypatch.setattr(aux, '_WEB_READ_MODEL_OVERRIDE', '')
    def forbidden(*args, **kwargs):
        pytest.fail('unexpected real LLM/token request')
    monkeypatch.setattr(litellm, 'completion', forbidden)
    monkeypatch.setattr(aux.siwc_tokens, 'get_valid_access_token', forbidden)
    monkeypatch.setattr(responses_backend, 'iter_responses_events', forbidden)


@pytest.mark.parametrize('market,expected', [
    ('siwc/gpt-6.1-sol', 'siwc/gpt-6.1-sol'),
    ('openrouter/openai/gpt-5', 'openrouter/openai/gpt-5'),
    ('kimicode/k3', 'kimicode/k3'),
    ('suanli/qwen/qwen3.7-max', 'suanli/qwen/qwen3.7-max'),
    ('dashscope/qwen-plus', 'dashscope/qwen-turbo'),
    ('deepseek/deepseek-pro', 'deepseek/deepseek-flash'),
    ('zhipu-coding/glm-5.3', 'zhipu-coding/glm-5.3-flash'),
    ('compshare/glm-5.3', 'compshare/glm-5.3-flash'),
])
def test_selection_keeps_channel_and_owner(market, expected):
    assert aux.auxiliary_task_model_id('test-reader:' + market, 'web_read') == 'test-reader:' + expected
    assert aux.auxiliary_task_model_id('', 'web_read') == ''


@pytest.mark.parametrize('override,expected', [
    ('dashscope/qwen-plus', 'test-reader:siwc/gpt-6.1-sol'),
    ('openrouter/openai/gpt-6.1-sol', 'test-reader:siwc/gpt-6.1-sol'),
    ('other:siwc/light', 'test-reader:siwc/gpt-6.1-sol'),
    ('siwc/light', 'test-reader:siwc/light'),
    ('test-reader:siwc/light', 'test-reader:siwc/light'),
])
def test_legacy_override_cannot_change_channel_or_owner(monkeypatch, override, expected):
    monkeypatch.setattr(aux, '_WEB_READ_MODEL_OVERRIDE', override)
    assert aux.auxiliary_task_model_id('test-reader:siwc/gpt-6.1-sol', 'web_read') == expected


def test_title_recall_policy_unchanged():
    for purpose in ('title', 'recall'):
        assert aux.get_auxiliary_model_id('test-reader:siwc/gpt-6.1-sol', purpose) == aux._TITLE_AGENT_MODEL


def response(content):
    return litellm.ModelResponse(choices=[{'message': {'role': 'assistant', 'content': content}}])


def test_chat_preserves_exact_channel_credentials_and_headers(monkeypatch):
    lookups, calls = [], []
    def key(owner, provider):
        lookups.append((owner, provider))
        return 'test-owned-key'
    monkeypatch.setattr(aux.user_provider_keys, 'get_user_provider_key', key)
    monkeypatch.setattr(litellm, 'completion', lambda **kw: calls.append(kw) or response('ok'))
    aux.auxiliary_completion('test-reader:kimicode/k3', messages=[], api_key='wrong', api_base='wrong', model='wrong')
    assert lookups == [('test-reader', 'kimicode')]
    assert calls[0]['model'] == 'openai/k3'
    assert calls[0]['api_base'] == aux.KIMICODE_API_BASE
    assert calls[0]['api_key'] == 'test-owned-key'
    assert calls[0]['extra_headers']['User-Agent'].startswith('claude-code/')
    assert 'flops_backend' not in calls[0]


@pytest.mark.parametrize('logical', ['', 'test-reader:dashscope/qwen-turbo'])
def test_missing_model_or_key_never_borrows_global_key(monkeypatch, logical):
    monkeypatch.setenv('LITELLM_OPENROUTER_API_KEY', 'test-global-must-not-use')
    monkeypatch.setattr(aux, '_DASHSCOPE_API_KEY', 'test-official-must-not-use')
    monkeypatch.setattr(aux.user_provider_keys, 'get_user_provider_key', lambda *_: None)
    out = reading._read_html_with_goal('<html><body><p>Public test page with enough content.</p></body></html>', 'https://example.test', 'summary', summarizer_model_id=logical)
    assert out['error']
    assert '未配置' in out['error']
    with pytest.raises(ValueError, match='搜索筛选模型'):
        engine_crawler.pick_top_n_results_via_llm_mask([{'url': 'a'}, {'url': 'b'}], ['q'], 1, logical_model_id=logical)


@pytest.mark.parametrize('stream', [False, True])
def test_siwc_uses_responses_contract_and_preserves_usage(monkeypatch, stream):
    monkeypatch.setattr(aux.siwc_tokens, 'get_valid_access_token', lambda uid: 'test-oauth' if uid == 'test-reader' else '')
    seen = []
    async def chunks(body, token, backend):
        seen.append((body, token, backend))
        yield {'choices': [{'index': 0, 'delta': {'content': 'summary'}, 'finish_reason': None}]}
        yield {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 4, 'completion_tokens': 2, 'total_tokens': 6}}
    monkeypatch.setattr(responses_backend, 'iter_chat_chunks', chunks)
    result = aux.auxiliary_completion('test-reader:siwc/gpt-6.1-sol', messages=[{'role': 'user', 'content': 'test'}], stream=stream)
    if stream:
        result = list(result)
        assert result[0].choices[0].delta.content == 'summary'
        assert result[-1].usage.total_tokens == 6
    else:
        assert result.choices[0].message.content == 'summary'
        assert result.usage.total_tokens == 6
    body, token, backend = seen[0]
    assert backend.name == siwc_stream.SIWC_BACKEND
    assert token == 'test-oauth'
    assert body['model'] == 'gpt-6.1-sol'
    assert not {'api_key', 'api_base', 'flops_backend', 'extra_headers'} & body.keys()


def test_siwc_missing_oauth_is_not_reported_as_byok(monkeypatch):
    monkeypatch.setattr(aux.siwc_tokens, 'get_valid_access_token', lambda _: '')
    with pytest.raises(ValueError, match='ChatGPT 订阅授权已失效'):
        aux.auxiliary_completion('test-reader:siwc/gpt-6.1-sol', messages=[])


def test_resource_node_uses_own_auth_convention(monkeypatch):
    calls = []
    monkeypatch.setattr(litellm, 'completion', lambda **kw: calls.append(kw) or response('ok'))
    monkeypatch.setattr(aux, '_flops_resource_llm_api_key', lambda: 'test-resource-auth')
    aux.auxiliary_completion('test-reader:flops/test-model', messages=[])
    assert calls[0]['api_key'] == 'test-resource-auth'
    assert calls[0]['api_base'] == aux._flops_resource_llm_api_base()


def test_standalone_explicit_call_compatibility(monkeypatch):
    seen = []
    monkeypatch.setattr(litellm, 'completion', lambda **kw: seen.append(kw) or response('10'))
    engine_crawler.pick_top_n_results_via_llm_mask([{'url': 'a'}, {'url': 'b'}], ['q'], 1, api_key='test-explicit', model='openrouter/test', api_base='https://example.test')
    assert seen[0]['api_key'] == 'test-explicit'
    assert seen[0]['model'] == 'openrouter/test'
    assert seen[0]['api_base'] == 'https://example.test'


def test_product_search_and_reading_use_responses(monkeypatch):
    monkeypatch.setattr(aux.siwc_tokens, 'get_valid_access_token', lambda _: 'test-oauth')
    async def chunks(body, token, backend):
        content = '10' if '搜索结果筛选器' in body['messages'][0]['content'] else '{"summary":{"overview":"test summary"},"takeaway":{"answers":[],"quotes":[]}}'
        yield {'choices': [{'index': 0, 'delta': {'content': content}, 'finish_reason': 'stop'}]}
    monkeypatch.setattr(responses_backend, 'iter_chat_chunks', chunks)
    monkeypatch.setattr(tools, 'tencent_web_search', lambda *_a, **_kw: {'success': True, 'results': [{'url': 'a'}, {'url': 'b'}]})
    logical = 'test-reader:siwc/gpt-6.1-sol'
    searched = asyncio.run(tools.multi_web_search_handler(queries=['test'], top_n=1, summarizer_model_id=logical))
    assert searched['results'] == [{'url': 'a'}]
    assert searched['web_read_model'] == logical
    monkeypatch.setattr(reading, '_fetch_page', lambda *_: ('<html><body><p>Test public page content.</p></body></html>', None))
    result = asyncio.run(tools.fetch_url_rendered_handler(items=[{'url': 'https://example.test'}], summarize=True, use_browser=False, summarizer_model_id=logical))
    assert result['success'] is True
    entry = next(iter(result['readings'].values()))
    assert not entry['error']
    assert entry['summarizer_model'] == logical
    assert entry['summary']['overview'] == 'test summary'


def test_product_adapters_use_conversation_identity_without_resolving_auth(monkeypatch):
    # Execute the actual adapter AST without importing server (which starts unrelated infrastructure).
    tree = ast.parse(Path('server.py').read_text())
    names = {'_u_search_engine', '_u_fetch_url_rendered'}
    nodes = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name in names]
    calls = []
    async def handler(**kwargs):
        calls.append(kwargs)
        return kwargs
    namespace = dict(Dict=dict, Any=object, ToolContext=object,
                     get_tool_handler=lambda *_: handler,
                     auxiliary_task_model_id=aux.auxiliary_task_model_id,
                     get_conversation_model=lambda uid, conversation_id: 'test-reader:siwc/gpt-6.1-sol',
                     _get_flowdoc_config=lambda *_a, **_kw: ('', ''))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'server.py', 'exec'), namespace)
    ctx = SimpleNamespace(user_id='test-reader', conversation_id='test-conversation', authorization=None, stream_sink=None)
    for name in names:
        asyncio.run(namespace[name]({'model': 'other:model', 'api_key': 'wrong', 'summarizer_model_id': 'other:model', 'summarize': False}, ctx))
    assert len(calls) == 2
    for call in calls:
        assert call['summarizer_model_id'] == 'test-reader:siwc/gpt-6.1-sol'
        assert call['api_key'] is None


def test_plain_fetch_does_not_call_llm(monkeypatch):
    async def plain(*args, **kwargs):
        return {'success': True, 'pages': []}
    monkeypatch.setattr(tools, '_fetch_url_rendered_plain', plain)
    assert asyncio.run(tools.fetch_url_rendered_handler(items=[], summarize=False, summarizer_model_id='test-reader:siwc/gpt-6.1-sol'))['success']


def test_search_preserves_outer_success_and_exposes_selection_error(monkeypatch):
    monkeypatch.setattr(aux.user_provider_keys, 'get_user_provider_key', lambda *_: None)
    monkeypatch.setenv('LITELLM_OPENROUTER_API_KEY', 'test-global-must-not-use')
    monkeypatch.setattr(tools, 'tencent_web_search', lambda *_a, **_kw: {'success': True, 'results': [{'url': 'a'}, {'url': 'b'}]})
    out = asyncio.run(tools.multi_web_search_handler(queries=['q'], top_n=1, summarizer_model_id='test-reader:dashscope/qwen-turbo'))
    assert out['success'] is True
    assert out['results'] == [{'url': 'a'}]
    assert '未配置' in out['web_read_error']
    assert out['web_read_model'] == 'test-reader:dashscope/qwen-turbo'


def test_reading_stream_worker_uses_responses_and_labels_success(monkeypatch):
    import queue
    monkeypatch.setattr(aux.siwc_tokens, 'get_valid_access_token', lambda _: 'test-oauth')
    async def chunks(body, token, backend):
        yield {'choices': [{'index': 0, 'delta': {'content': '{"summary":{"overview":"streamed"}}'}, 'finish_reason': 'stop'}]}
    monkeypatch.setattr(responses_backend, 'iter_chat_chunks', chunks)
    events = queue.Queue()
    logical = 'test-reader:siwc/gpt-6.1-sol'
    reading._litellm_reading_stream_worker(events, model=logical, api_key='', litellm_api_base=None, user_prompt='test', summarizer_model_id=logical)
    assert events.get()[0] == 'delta'
    kind, text = events.get()
    assert kind == 'done'
    result = reading._build_reading_from_llm_text(text, 'https://example.test', 'test', logical, logical)
    assert result['summary']['overview'] == 'streamed'
    assert result['summarizer_model'] == logical


def test_unregistered_backend_fails_closed(monkeypatch):
    monkeypatch.setattr(aux, 'get_litellm_model_and_kwargs', lambda _: ('openai/test', {'api_key': 'test', 'flops_backend': 'unknown-test-backend'}))
    with pytest.raises(responses_backend.ResponsesUpstreamError):
        aux.auxiliary_completion('test-reader:test/model', messages=[])
