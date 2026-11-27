"""SIWC account-scoped budgets, advertised controls, summaries and terminal integrity."""
import asyncio

import pytest

from agent.conversation_system import compress
from agent.llm_system import model_config, model_runtime_params, siwc_tokens, thinking_config
from agent.llm_system import responses_backend as core, siwc_stream
from agent.llm_system.reasoning_wire import wire_assistant_messages_for_model
from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks
from flops_agent.entities.contracts import ReasoningStreamChunk


@pytest.fixture
def catalog(monkeypatch):
    models = {
        'test-owner-a': [{'slug': 'gpt-6.1-sol', 'context_window': 500_000,
                          'max_context_window': 872_000,
                          'supported_reasoning_levels': [{'effort': e} for e in ('low', 'medium', 'high', 'xhigh', 'max', 'ultra')],
                          'default_reasoning_level': 'low', 'supports_reasoning_summaries': True}],
        'test-owner-b': [{'slug': 'gpt-6.1-sol', 'context_window': 272_000}],
    }
    monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', lambda owner: models.get(owner, []))
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: None)
    return models


def test_owner_window_changes_and_payload_share_budget(catalog, monkeypatch):
    a, b = 'test-owner-a:siwc/gpt-6.1-sol', 'test-owner-b:siwc/gpt-6.1-sol'
    assert compress.model_max_input_tokens_for(a) == model_config.manual_context_window(a) == 500_000
    assert compress.model_max_input_tokens_for(b) == 272_000
    old_soft = compress.verbatim_max_tokens_limit(a)
    catalog['test-owner-a'][0]['context_window'] = 300_000
    assert compress.model_max_input_tokens_for(a) == model_config.manual_context_window(a) == 300_000
    assert compress.verbatim_max_tokens_limit(a) < old_soft
    projection = compress.build_context_projection_l1_for_api({'messages': []}, model_id=a)
    assert projection['model_max_input_tokens'] == 300_000
    assert projection['verbatim_max_tokens'] == compress.verbatim_max_tokens_limit(a)
    assert projection['verbatim_hard_max_tokens'] == compress.verbatim_hard_max_tokens(a)
    monkeypatch.setattr(model_runtime_params, 'get_model_num_ctx', lambda _: 250_000)
    assert compress.model_max_input_tokens_for(a) == model_config.manual_context_window(a) == 250_000
    # The same owner-qualified catalog id must be used for front-end controls and budgets.
    monkeypatch.setattr(model_config, 'build_user_catalog_map', lambda *_: {'SIWC': a})
    payload = model_config.get_model_config_payload('test-owner-a')
    assert payload['model_context_windows']['siwc/gpt-6.1-sol'] == 250_000
    assert payload['model_thinking_strengths']['siwc/gpt-6.1-sol'] == ['low', 'medium', 'high', 'xhigh', 'max']


@pytest.mark.parametrize('bad', [None, 0, -1, True, '500000', float('inf')])
def test_missing_invalid_metadata_falls_back_without_experimental_window(catalog, bad):
    catalog['test-owner-a'][0]['context_window'] = bad
    assert compress.model_max_input_tokens_for('test-owner-a:siwc/gpt-6.1-sol') == 500_000
    assert compress.model_max_input_tokens_for('test-missing:siwc/gpt-6-astra') == 272_000
    assert compress.model_max_input_tokens_for('siwc/new-model') == siwc_tokens.SIWC_UNKNOWN_CONTEXT_WINDOW


def test_independent_input_output_limits(catalog):
    entry = catalog['test-owner-a'][0]
    entry.update(max_input_tokens=123_000, max_output_tokens=16_000)
    assert siwc_tokens.model_input_window('test-owner-a:siwc/gpt-6.1-sol') == 123_000
    assert siwc_tokens.model_metadata('test-owner-a:siwc/gpt-6.1-sol')['max_output_tokens'] == 16_000


def test_thinking_is_account_scoped_and_no_false_disabled(catalog):
    mid = 'test-owner-a:siwc/gpt-6.1-sol'
    assert thinking_config.supported_strengths_for_model(mid) == ['low', 'medium', 'high', 'xhigh', 'max']
    assert thinking_config.thinking_kwargs_smart(mid, 'disabled') == {'reasoning_effort': 'low', 'reasoning_summary': 'auto'}
    assert thinking_config.thinking_kwargs_smart(mid, 'xhigh')['reasoning_effort'] == 'xhigh'
    for unknown in ('siwc/gpt-6.1-sol', 'test-owner-b:siwc/gpt-6.1-sol', 'test-owner-a:siwc/new'):
        assert thinking_config.supported_strengths_for_model(unknown) == []
        assert thinking_config.thinking_kwargs_smart(unknown) == {}


def test_summary_request_and_no_summary_replay():
    history = [{'role': 'assistant', 'content': 'answer', 'reasoning_content': 'display summary'}]
    body = {'model': 'gpt-6.1-sol', 'messages': history, 'reasoning_effort': 'low', 'reasoning_summary': 'auto'}
    payload, dropped = siwc_stream.build_responses_payload(body)
    assert payload['reasoning'] == {'effort': 'low', 'summary': 'auto'}
    assert not dropped
    assert 'display summary' not in str(payload)
    assert 'reasoning_content' not in wire_assistant_messages_for_model('siwc/gpt-6.1-sol', history, has_tools=True)[0]


@pytest.mark.parametrize('done_only', [False, True])
def test_summary_delta_done_is_not_duplicated(monkeypatch, done_only):
    async def events(*_):
        for index, text in enumerate(('first', 'second')):
            base = {'item_id': 'rs1', 'summary_index': index}
            if not done_only:
                yield {**base, 'type': 'response.reasoning_summary_text.delta', 'delta': text}
            yield {**base, 'type': 'response.reasoning_summary_text.done', 'text': text}
            yield {**base, 'type': 'response.reasoning_summary_text.done', 'text': text}
        yield {'type': 'response.completed', 'response': {}}
    monkeypatch.setattr(core, 'iter_responses_events', events)
    async def run():
        return [typed for c in [c async for c in core.iter_chat_chunks({}, 'fixture', siwc_stream.SIWC_BACKEND_CONFIG)]
                for typed in openai_chunk_to_stream_chunks(c)]
    chunks = asyncio.run(run())
    assert ''.join(c.text for c in chunks if isinstance(c, ReasoningStreamChunk)) == 'firstsecond'


@pytest.mark.parametrize('terminal', [None, {'type': 'response.failed', 'response': {'error': {'message': 'quota'}}},
                                      {'type': 'response.incomplete', 'response': {'incomplete_details': {'reason': 'unknown'}}},
                                      {'type': 'response.incomplete', 'response': {'incomplete_details': {'reason': 'max_output_tokens'}}},
                                      {'type': 'response.incomplete', 'response': {'incomplete_details': {'reason': 'content_filter'}}}])
def test_partial_summary_never_reports_success(monkeypatch, terminal):
    async def events(*_):
        yield {'type': 'response.reasoning_summary_text.delta', 'delta': 'partial'}
        if terminal:
            yield terminal
    monkeypatch.setattr(core, 'iter_responses_events', events)
    with pytest.raises(core.ResponsesUpstreamError):
        asyncio.run(core.collect_chat_completion({}, 'fixture', siwc_stream.SIWC_BACKEND_CONFIG))


def test_incomplete_summary_is_rejected(monkeypatch):
    monkeypatch.setattr(compress, 'get_litellm_model_and_kwargs', lambda _: ('openai/gpt-6.1-sol', {'api_key': 'fixture', 'flops_backend': 'siwc'}))
    async def events(*_):
        yield {'type': 'response.output_text.delta', 'delta': 'partial summary'}
        yield {'type': 'response.incomplete', 'response': {'incomplete_details': {'reason': 'max_output_tokens'}}}
    monkeypatch.setattr(core, 'iter_responses_events', events)
    with pytest.raises(compress.IncompleteContextSummary, match='incomplete: length') as rejected:
        compress._call_summary_llm('history', 'test-owner:siwc/gpt-6.1-sol')
    assert rejected.value.candidate == 'partial summary'
    assert 'partial summary' not in str(rejected.value)


def test_incomplete_tool_cannot_execute(monkeypatch):
    async def events(*_):
        yield {'type': 'response.output_item.added', 'item': {'type': 'function_call', 'id': 'fc1', 'call_id': 'c1', 'name': 'write'}}
        yield {'type': 'response.function_call_arguments.delta', 'item_id': 'fc1', 'delta': '{}'}
        yield {'type': 'response.incomplete', 'response': {'incomplete_details': {'reason': 'max_output_tokens'}}}
    monkeypatch.setattr(core, 'iter_responses_events', events)
    with pytest.raises(core.ResponsesUpstreamError, match='Incomplete tool'):
        asyncio.run(core.collect_chat_completion({}, 'fixture', siwc_stream.SIWC_BACKEND_CONFIG))


def test_verified_output_limit_only_and_independent_ceiling():
    body = {'model': 'gpt-6.1-sol', 'max_tokens': 16000, 'siwc_output_limit': 8000}
    payload, _ = siwc_stream.build_responses_payload(body)
    assert payload['max_output_tokens'] == 8000
    payload, _ = siwc_stream.build_responses_payload({**body, 'model': 'unknown'})
    assert 'max_output_tokens' not in payload
    assert 'siwc_output_limit' not in payload


def test_summary_kind_survives_product_finalization():
    from agent.conversation_system.flops_runner import FlopsRunner
    runner = FlopsRunner.__new__(FlopsRunner)
    runner._init_chat_state()
    runner.model_for_user = 'test-owner:siwc/gpt-6.1-sol'
    runner.chat_run_id = 'test-run'
    message = runner._assistant_with_reasoning('answer', 'summary')
    assert message['metadata']['reasoning_kind'] == 'summary'
    runner.model_for_user = 'test-owner:deepseek/deepseek-flash'
    assert 'reasoning_kind' not in runner._assistant_with_reasoning('answer', 'reasoning').get('metadata', {})


def test_siwc_midstream_retry_discards_partial_tool(monkeypatch):
    from test_llm_midstream_retry import _mk_flops_runner, _policy
    calls = []
    async def events(*_):
        calls.append(1)
        yield {'type': 'response.reasoning_summary_text.delta', 'delta': 'summary'}
        yield {'type': 'response.output_item.added', 'item': {'type': 'function_call', 'id': 'fc', 'call_id': 'call', 'name': 'lookup'}}
        yield {'type': 'response.function_call_arguments.delta', 'item_id': 'fc', 'delta': '{}'}
        if len(calls) == 1:
            yield {'type': 'response.failed', 'response': {'error': {'message': 'transient'}}}
        else:
            yield {'type': 'response.completed', 'response': {}}
    monkeypatch.setattr(core, 'iter_responses_events', events)
    class Client:
        async def acompletion(self, **kwargs):
            return await siwc_stream.open_siwc_stream(api_key='fixture', **kwargs)
    runner, _ = _mk_flops_runner(Client(), _policy(max_attempts=2))
    assert asyncio.run(runner.stream_llm())
    assert len(calls) == 2
    assert runner.reasoning_text == 'summary'
    assert len(runner.tool_calls) == 1
    assert runner.tool_calls[0].function.arguments == '{}'


def test_model_cache_merge_reads_record_after_refresh_lock(monkeypatch):
    record = {'access_token': 'fixture-old', 'refresh_token': 'fixture-refresh-old'}
    stored = []
    def acquire(_):
        record.update(access_token='fixture-new', refresh_token='fixture-refresh-new')
        return True
    monkeypatch.setattr(siwc_tokens, '_acquire_cross_process_lock', acquire)
    monkeypatch.setattr(siwc_tokens, '_release_cross_process_lock', lambda _: None)
    monkeypatch.setattr(siwc_tokens, '_load_record', lambda _: dict(record))
    monkeypatch.setattr(siwc_tokens, '_store_record', lambda _, rec: stored.append(rec))
    siwc_tokens.store_user_siwc_models('test-owner', [{'slug': 'test'}])
    assert stored[0]['access_token'] == 'fixture-new'
    assert stored[0]['refresh_token'] == 'fixture-refresh-new'
    assert stored[0]['models'] == [{'slug': 'test'}]


def test_fetch_preserves_only_capability_fields(monkeypatch):
    import httpx
    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, *args, **kwargs):
            return httpx.Response(200, json={'models': [{'slug': 'test', 'visibility': 'list',
                'context_window': 123000, 'max_context_window': 872000, 'max_input_tokens': 120000,
                'max_output_tokens': 3000, 'supported_reasoning_levels': [{'effort': 'low'}],
                'default_reasoning_level': 'low', 'supports_reasoning_summaries': True,
                'unknown_field': 'must not propagate'}]})
    monkeypatch.setattr(siwc_tokens.httpx, 'Client', Client)
    entry = siwc_tokens.fetch_models('fixture')[0]
    assert entry['max_input_tokens'] == 120000 and entry['max_output_tokens'] == 3000
    assert entry['supports_reasoning_summaries'] is True
    assert 'unknown_field' not in entry


@pytest.mark.parametrize('mode', ['item_done', 'completed', 'both', 'added_only'])
def test_reasoning_evidence_traverses_real_four_type_converter_without_blob(monkeypatch, mode):
    from agent.llm_system.stream_chunks import ReasoningEvidenceFinishChunk
    from flops_agent.engine.stream import StreamAccumulator
    from flops_agent.entities.contracts import FinishStreamChunk
    item = {'type': 'reasoning', 'id': 'reasoning-1', 'encrypted_content': 'fixture-encrypted-blob',
            'summary': [{'type':'summary_text', 'text':'想'}]}
    async def events(*_):
        yield {'type':'response.output_item.added', 'output_index':0, 'item': item}
        if mode in ('item_done', 'both'):
            for _ in range(2):
                yield {'type':'response.output_item.done', 'output_index':0, 'item': item}
        yield {'type':'response.output_text.delta', 'delta':'answer'}
        yield {'type':'response.completed','response':{'output':[item] if mode in ('completed','both') else []}}
    monkeypatch.setattr(core, 'iter_responses_events', events)
    async def collect():
        stream = await siwc_stream.open_siwc_stream(model='openai/gpt-6.1-sol', api_key='fixture', messages=[])
        return [chunk async for chunk in stream]
    chunks = asyncio.run(collect())
    acc = StreamAccumulator()
    for chunk in chunks: list(acc.feed(chunk))
    terminal = next(c for c in chunks if isinstance(c, ReasoningEvidenceFinishChunk))
    assert isinstance(terminal, FinishStreamChunk) and terminal.reason == 'stop'
    assert terminal.encrypted_content_chars == (0 if mode=='added_only' else len(item['encrypted_content']))
    assert terminal.reasoning_summary_chars == (0 if mode=='added_only' else 1)
    assert acc.reasoning == ('' if mode=='added_only' else '想')
    assert acc.text == 'answer' and not acc.tool_calls()
    assert 'fixture-encrypted-blob' not in repr(chunks)


def test_siwc_encrypted_include_preserves_caller_fields_and_does_not_mutate():
    includes = ['message.output_text.logprobs', 'reasoning.encrypted_content']
    body = {'model':'openai/gpt-6.1-sol', 'messages':[], 'include':includes}
    payload, dropped = siwc_stream.build_responses_payload(body)
    assert payload['store'] is False and payload['include'] == includes and 'include' not in dropped
    payload['include'].append('fixture-extra')
    assert len(includes) == 2


def test_terminal_evidence_accepts_only_nonnegative_counts():
    from agent.llm_system.stream_chunks import ReasoningEvidenceFinishChunk
    chunks = openai_chunk_to_stream_chunks({'choices':[{'delta':{},'finish_reason':'stop'}],
        '_flops_reasoning_evidence': {'reasoning_summary_chars':True, 'encrypted_content_chars':-3,
                                    'encrypted_content':'fixture-must-not-cross'}})
    assert isinstance(chunks[0], ReasoningEvidenceFinishChunk)
    assert chunks[0].reasoning_summary_chars == chunks[0].encrypted_content_chars == 0
    assert 'fixture-must-not-cross' not in repr(chunks)
