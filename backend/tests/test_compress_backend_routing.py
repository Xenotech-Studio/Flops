"""Summary requests retain the same protocol routing as main conversation requests."""
from types import SimpleNamespace

import pytest

from agent.conversation_system import compress
from agent.llm_system import responses_backend, zhipu_responses


def test_summary_collects_responses_text_without_reasoning(monkeypatch):
    monkeypatch.setattr(compress, 'get_litellm_model_and_kwargs', lambda _: (
        'openai/glm-5.3', {'api_key': 'test-key', 'api_base': zhipu_responses.ZHIPU_RESPONSES_API_BASE,
                           'flops_backend': 'zhipu-coding'}))
    seen = []

    async def chunks(body, token, backend):
        seen.append((body, token, backend))
        yield {'choices': [{'delta': {'reasoning_content': 'private reasoning'}}]}
        yield {'choices': [{'delta': {'content': '中文'}}]}
        yield {'choices': [{'delta': {'content': '摘要'}, 'finish_reason': 'stop'}]}

    def no_chat(**kwargs):
        pytest.fail('Responses summary must not use Chat Completions')

    monkeypatch.setattr(responses_backend, 'iter_chat_chunks', chunks)
    monkeypatch.setattr(compress.litellm, 'completion', no_chat)
    assert compress._call_summary_llm('需要压缩的对话', 'zhipu-coding/glm-5.3') == '中文摘要'
    body, token, backend = seen[0]
    assert backend is zhipu_responses.ZHIPU_BACKEND_CONFIG
    assert token == 'test-key'
    assert body['model'] == 'glm-5.3'
    assert body['messages'][-1]['content'] == '需要压缩的对话'
    assert not {'api_key', 'api_base', 'flops_backend'} & body.keys()


def test_summary_chat_preserves_provider_options(monkeypatch):
    monkeypatch.setattr(compress, 'get_litellm_model_and_kwargs', lambda _: (
        'openai/example', {'api_key': 'test-key', 'extra_headers': {'User-Agent': 'test-client'}}))
    seen = []

    def chat(**kwargs):
        seen.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=' chat summary '))])

    monkeypatch.setattr(compress.litellm, 'completion', chat)
    assert compress._call_summary_llm('history', 'example/model') == 'chat summary'
    assert seen[0]['extra_headers'] == {'User-Agent': 'test-client'}
    assert 'flops_backend' not in seen[0]


def test_summary_unknown_backend_fails_closed(monkeypatch):
    monkeypatch.setattr(compress, 'get_litellm_model_and_kwargs', lambda _: (
        'openai/example', {'api_key': 'test-key', 'flops_backend': 'unregistered-summary-backend'}))
    with pytest.raises(responses_backend.ResponsesUpstreamError):
        compress._call_summary_llm('history', 'example/model')


def test_summary_auxiliary_fallback_resolves_backend(monkeypatch):
    monkeypatch.setattr(compress, 'auxiliary_task_litellm_bundle', lambda *_: SimpleNamespace(
        logical_model_id='zhipu-coding/glm-5.3-flash'))
    routed = []

    def route(model):
        routed.append(model)
        return 'openai/glm-5.3-flash', {
            'api_key': 'test-key', 'flops_backend': 'zhipu-coding',
            'api_base': zhipu_responses.ZHIPU_RESPONSES_API_BASE,
        }

    async def chunks(body, token, backend):
        yield {'choices': [{'delta': {'content': '辅助摘要'}, 'finish_reason': 'stop'}]}

    monkeypatch.setattr(compress, 'get_litellm_model_and_kwargs', route)
    monkeypatch.setattr(responses_backend, 'iter_chat_chunks', chunks)
    assert compress._call_summary_llm('history', '') == '辅助摘要'
    assert routed == ['zhipu-coding/glm-5.3-flash']
