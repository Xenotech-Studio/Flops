"""No-history hot path and numeric end-of-stream correction (synthetic only)."""
import asyncio
from unittest.mock import AsyncMock

from agent.conversation_system import context_usage as cu
from agent.conversation_system.compress import estimate_tokens
from agent.conversation_system.flops_runner import FlopsRunner
from flops_agent.entities.contracts import TextStreamChunk, ReasoningStreamChunk, ToolCallStreamChunk
from test_flops_agent_hooks import _mk_runner


def test_incremental_estimate_is_partition_invariant_and_does_not_retain_text():
    text = ('Synthetic abc 中文 日本語 한글。' * 10000)
    counter = cu.stream_estimator('synthetic/model', has_tools=False)
    for i in range(0, len(text), 7):
        counter.feed(text[i:i+7])
    assert counter.tokens == estimate_tokens(text)
    assert counter.characters == len(text)
    assert all(not isinstance(v, (str, list, dict)) for v in vars(counter).values())
    counter.feed('hidden reasoning', reasoning=True)
    assert counter.characters == len(text)


def test_request_observation_reuses_existing_estimate(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('duplicate full estimate')
    monkeypatch.setattr(cu, 'build_final_wire_token_estimate', forbidden)
    obs = cu.observe_wire([], [], model_id='synthetic', run_id='r', request_id='q', step=1,
                          meta={}, estimate={'estimate_total': 123})
    snap = cu.build_snapshot(user_id='test-stream', conversation_id='test-stream',
        model_id='synthetic', run_id='r', request_id='q', step=1, meta={}, messages=[],
        wire=[], tools=[], anchor=None, observation=obs)
    assert snap['current_tokens'] == 123


def test_partial_publish_remains_disabled_even_for_older_event_hooks():
    # No constructor, history, session, event queue, or stream accumulator is needed.
    runner = FlopsRunner.__new__(FlopsRunner)
    async def go():
        for _ in range(10000):
            await runner._publish_context_usage(partial=True)
            await runner._publish_context_usage()  # intermediate tool results
    asyncio.run(go())


def test_actual_chunk_hook_counts_only_deltas_and_retry_discards_them(monkeypatch):
    async def go():
        runner = _mk_runner()
        runner.model_for_user = 'synthetic/model'
        runner.available_tools = []
        runner._context_usage_stream = cu.stream_estimator(runner.model_for_user, has_tools=False)
        runner._stop_prefill_progress = AsyncMock()
        runner._mark_stream_channel = lambda **kw: None
        runner._absorb_text_chunk = lambda text: None
        runner._absorb_reasoning_chunk = lambda text: None
        for _ in range(2000):
            await runner.on_chunk(TextStreamChunk('abc'))
            await runner.on_chunk(ReasoningStreamChunk('not replayed'))
            await runner.on_chunk(ToolCallStreamChunk(index=0, arguments_delta='x'))
        assert runner._context_usage_stream.characters == 8000
        assert runner._context_usage_stream.tokens == estimate_tokens('abcx' * 2000)
        runner._reset_stream_state()
        assert runner._context_usage_stream.characters == 0
    asyncio.run(go())


def test_final_usage_corrects_input_without_adding_hidden_output():
    counter = cu.stream_estimator('synthetic/model', has_tools=False)
    counter.feed('abcde')
    obs = {'wire_tokens': 123}
    snap = {'current_tokens': 123, 'basis': 'wire_estimate'}
    final = cu.stream_snapshot(snap, obs, counter, {'prompt_tokens': 0, 'completion_tokens': 5000})
    assert final['current_tokens'] == counter.tokens
    assert final['anchor']['input_tokens'] == 0
    missing = cu.stream_snapshot(snap, obs, counter, {})
    assert missing['current_tokens'] == 123 + counter.tokens
    assert missing['basis'] == 'wire_estimate'
    failed = cu.stream_snapshot(snap, obs, None, {})
    assert failed['current_tokens'] is None
    assert failed['basis'] == 'unknown'
