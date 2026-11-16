"""Per-call cache through the real client, converter, runner, store and GET."""
import asyncio
from types import SimpleNamespace

import pytest

from agent.llm_system import responses_backend as responses
from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks
from agent.usage_system.metering import (
    build_llm_call_meta, extract_context_cache_stats_from_usage, parse_usage_mapping,
)
from _codex_runner_fixture import path  # noqa: F401 -- isolated client/runner/DB fixture


@pytest.mark.parametrize('cached', [0, 84608, None, 'missing', -1, True])
def test_responses_seam_and_message_meta_preserve_cache_knowledge(cached):
    source = {'input_tokens': 210105, 'output_tokens': 829, 'total_tokens': 210934}
    if cached != 'missing':
        source['input_tokens_details'] = {'cached_tokens': cached}
    converted = responses.convert_usage(source)
    finish = openai_chunk_to_stream_chunks({'choices': [], 'usage': converted})[0]
    meta = build_llm_call_meta('test-owner:siwc/gpt-6.1-sol', parse_usage_mapping(finish.usage), extract_context_cache_stats_from_usage(finish.usage))
    expected = cached if type(cached) is int and cached >= 0 else None
    assert meta['cached_tokens'] == expected
    if expected is None:
        assert 'cache_hit_rate' not in meta
    else:
        assert meta['cache_hit_rate'] == round(expected / 210105, 4)
    assert meta['prompt_tokens'] == 210105


@pytest.mark.parametrize('usage,expected', [
    ({'prompt_tokens_details': {'cached_tokens': 768}}, 768),  # GLM/OpenAI/LiteLLM
    ({'prompt_cache_hit_tokens': 768}, 768),                 # DeepSeek alias
    ({'cache_read_input_tokens': 768}, 768),
    ({'input_tokens_details': {'cached_tokens': 768}}, 768),
    ({'prompt_tokens_details': {'cached_tokens': 0}, 'cache_read_input_tokens': 768}, 0),
    ({'prompt_tokens_details': {'cached_tokens': None}, 'cache_read_input_tokens': 768}, 768),
    ({'prompt_tokens_details': {}}, None),
    ({}, None),
])
@pytest.mark.parametrize('shape', ['dict', 'object', 'model_dump'])
def test_provider_cache_shapes_and_explicit_zero_precedence(usage, expected, shape):
    fields = {'prompt_tokens': 1000, 'completion_tokens': 20, **usage}
    raw = fields if shape == 'dict' else SimpleNamespace(**fields)
    if shape == 'model_dump':
        raw.model_dump = lambda: fields
    finish = openai_chunk_to_stream_chunks(SimpleNamespace(choices=[], usage=raw))[0]
    assert extract_context_cache_stats_from_usage(finish.usage)['cached_tokens'] == expected


def test_unknown_invalid_and_zero_denominator():
    for raw in [None, {}, {'prompt_tokens_details': {'cached_tokens': None}},
                {'prompt_tokens_details': {'cached_tokens': ''}},
                {'prompt_tokens_details': {'cached_tokens': False}},
                {'prompt_tokens_details': {'cached_tokens': float('nan')}}]:
        stats = extract_context_cache_stats_from_usage(raw)
        assert stats['cached_tokens'] is None
        meta = build_llm_call_meta('fixture', {'prompt_tokens': 100}, stats)
        assert meta['cached_tokens'] is None and 'cache_hit_rate' not in meta
    meta = build_llm_call_meta('fixture', {'prompt_tokens': 0, 'total_tokens': 100}, {'cached_tokens': 0})
    assert meta['cached_tokens'] == 0 and 'cache_hit_rate' not in meta


@pytest.mark.parametrize('cached', [0, 84608, None, 'missing'])
def test_real_client_runner_persistence_and_refresh(path, monkeypatch, cached):
    async def events(payload, token, config):
        assert payload['stream'] and not payload['store']
        assert config.log_label == 'siwc'
        yield {'type': 'response.output_text.delta', 'delta': 'cache fixture answer'}
        usage = {'input_tokens': 210105, 'output_tokens': 829, 'total_tokens': 210934}
        if cached != 'missing':
            usage['input_tokens_details'] = {'cached_tokens': cached}
        yield {'type': 'response.completed', 'response': {'usage': usage}}
    monkeypatch.setattr(responses, 'iter_responses_events', events)

    async def check():
        runner = path.runner()
        assert await runner.stream_llm()
        before = runner.last_call_meta
        expected = cached if type(cached) is int else None
        assert before['cached_tokens'] == expected
        assert before['prompt_tokens'] == 210105
        message = await runner.build_reply()
        assert message['metadata']['llm'] == before
        runner.session.append(message)
        await runner._sync_messages_and_touch()
        for _ in range(2):  # done-triggered GET and a later history refresh
            body = await path.get()
            persisted = next(m['metadata']['llm'] for m in body['messages'] if m['role'] == 'assistant')
            assert persisted == before
            if expected is None:
                assert 'cache_hit_rate' not in persisted
            else:
                assert persisted['cache_hit_rate'] == round(expected / 210105, 4)
    asyncio.run(check())
