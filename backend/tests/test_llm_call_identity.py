"""Real product stream hooks, SSE serializer, buffer replay and isolated persistence."""
import asyncio
import ast
import json
import os
import uuid
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest
import redis

from agent.conversation_system import flops_runner, run_finalize
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.llm_call_identity import new_call_identity, scope_sse, tool_call_identity
from agent.llm_system.stream_coalescer_impl import ChatV2StreamCoalescer
from flops_agent import Runner
from flops_agent.engine.runtime import LLMStreamRetryPolicy
from flops_agent.entities import events as ev
from flops_agent.entities.contracts import TextStreamChunk, ReasoningStreamChunk, ToolCallStreamChunk, FinishStreamChunk
from flops_agent.seams.database import sync_session


def server_serializer():
    # Compile the exact production serializer without booting the server or its workers.
    file = Path(__file__).resolve().parents[2] / 'server.py'
    tree = ast.parse(file.read_text())
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {'to_sse', '_sse_tool_result_chunk_payload'}]
    scope = {'Any': object, 'Dict': dict, '_ev': ev, 'json': json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(file), 'exec'), scope)
    return scope['to_sse']


class ScriptedLLM:
    def __init__(self, scripts):
        self.scripts = iter(scripts)

    async def acompletion(self, **_kwargs):
        script = next(self.scripts)
        async def stream():
            for chunk in script:
                if isinstance(chunk, BaseException):
                    raise chunk
                yield chunk
        return stream()


def script(step, text, tools=0, thinking=True):
    chunks = [ReasoningStreamChunk(f'第 {step} 次调用的思考')] if thinking else []
    if text:
        chunks.append(TextStreamChunk(text))
    chunks.extend(ToolCallStreamChunk(index=i, id=f't{step}-{i}', name='fixture_tool', arguments_delta=json.dumps({'step': step, 'index': i})) for i in range(tools))
    chunks.append(FinishStreamChunk(reason='tool_calls' if tools else 'stop', usage={'prompt_tokens': step * 100, 'completion_tokens': step * 10, 'total_tokens': step * 110}))
    return chunks


def make_runner(request, monkeypatch, scripts):
    socket = request.config._flops_test_redis_socket
    client = redis.Redis(unix_socket_path=socket, decode_responses=True)
    monkeypatch.setattr(flops_runner.redis_clients, 'redis_client_user', client)
    monkeypatch.setattr(flops_runner, '_event_to_wire', server_serializer())
    db = FlopsDatabase(client)
    cid, uid = 'test-call-' + uuid.uuid4().hex, 'test-call-identity'
    db.create_session(cid, owner_id=uid, meta={'title': 'isolated identity fixture'})
    session = FlopsSession(cid, owner_id=uid, meta={})
    frames = []
    async def emit(frame): frames.append(frame)
    runtime = SimpleNamespace(llm=ScriptedLLM(scripts), llm_stream_retry=LLMStreamRetryPolicy(max_attempts=2, backoffs=(0,), is_retriable=lambda error: isinstance(error, RuntimeError)), database=db)
    runner = flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
    Runner.__init__(runner, runtime=runtime, session=session, query=None, run=SimpleNamespace(id='fixture-run', stop_requested=False, emit=emit))
    runner._init_chat_state()
    runner.chat_messages = session.messages
    runner.user_id, runner.conversation_id, runner.chat_run_id = uid, cid, 'fixture-run'
    runner.request_id, runner.request_start_time = 'fixture-request', 0
    runner.model_for_user = 'fixture-model'
    runner.step_timings = {}
    runner.keys = None
    async def build_request(self): return {}
    runner.build_request = MethodType(build_request, runner)
    async def persist(): sync_session(db, session)
    runner._persist_after_interrupt = persist
    return runner, frames, db


def parse(frames): return [json.loads(f[5:]) for f in frames if f.startswith('data:')]


def test_protocol_to_persistence_fixture(request, monkeypatch):
    texts = ['第一段正文，来自第一次 LLM 调用。', '第二段正文，来自第二次 LLM 调用。', '', '连续纯文本：第一段', '连续纯文本：第二段']
    scripts = [script(1, texts[0], 2), script(2, texts[1], 1), script(3, '', 1, False), script(4, texts[3], 0, False),
               [TextStreamChunk('discard retry partial'), RuntimeError('scripted retry')], script(5, texts[4], 0, False)]
    runner, frames, db = make_runner(request, monkeypatch, scripts)
    async def execute():
        for step in range(1, 6):
            runner.request_params = {'temperature': step / 10}
            runner._reset_stream_state()
            assert await runner.stream_llm()
            if runner.reasoning_started_ts is not None:
                runner.reasoning_started_ts -= 4  # Deterministic visible duration for the UI fixture.
            reply = await runner.build_reply()
            runner.session.append(reply)
            for index, tool in enumerate(runner.tool_calls):
                await runner.emit(ev.ToolCallReady(index, tool.function.name, tool.function.arguments))
                await runner.emit(ev.ToolExecuting(index))
                await runner.emit(ev.ToolResultDelta(index, {'stdout_append': 'fixture output'}))
                await runner.emit(ev.ToolResult(index, tool.function.name, {'step': step}))
                runner.session.append({'role': 'tool', 'tool_call_id': tool.id, 'content': json.dumps({'step': step})})
            # Actual finalization must preserve the previous plain-text step on continue.
            if not runner.tool_calls:
                assert not run_finalize.drop_kernel_appended_tail(runner.chat_messages, runner.chat_run_id)
                result = run_finalize.land_final_assistant_message(runner.chat_messages, text=runner.assistant_text, reasoning=runner.reasoning_text,
                    call_meta=runner.last_call_meta, continue_agent=True, build_message=lambda text: runner._assistant_with_reasoning(text, runner.reasoning_text))
                assert result == run_finalize.LANDED_REPLACE
            sync_session(db, runner.session)
            await runner.emit(ev.StepCompleted(runner.step))
            runner.step += 1
    asyncio.run(execute())
    canonical = db.load_messages(runner.conversation_id, owner_id=runner.user_id)
    assistants = [m for m in canonical if m['role'] == 'assistant']
    assert [m['content'] or '' for m in assistants] == texts
    assert len({m['metadata']['llm']['request_id'] for m in assistants}) == 5
    assert assistants[-1]['metadata']['llm']['attempt'] == 2
    events = parse(frames)
    starts = [e['llm_call'] for e in events if e.get('type') == 'llm_call_start']
    assert len(starts) == 6 and len({c['request_id'] for c in starts}) == 6
    assert all(e.get('llm_call') for e in events if e.get('type') in {'tool_call_delta', 'tool_result_chunk', 'step_complete'})
    assert [e['llm_call']['request_id'] for e in events if e.get('type') == 'llm_call_end'] == [m['metadata']['llm']['request_id'] for m in assistants]
    coalescer = ChatV2StreamCoalescer()
    replay = []
    for frame in frames: replay.extend(coalescer.feed(frame))
    replay.extend(coalescer.flush())
    replay_events = parse([p if isinstance(p, str) else p.event for p in replay])
    assert all(e.get('llm_call') for e in replay_events if e.get('type') in {'tool_call_delta', 'tool_result_chunk'})
    # Capture cancellation after a previous successful call: no stale usage or identity.
    cancel_runner, cancel_frames, cancel_db = make_runner(request, monkeypatch, [script(1, 'prior'), [ReasoningStreamChunk('cancel thought'), TextStreamChunk('cancel partial'), asyncio.CancelledError()]])
    async def cancel():
        assert await cancel_runner.stream_llm()
        cancel_runner.session.append(await cancel_runner.build_reply())
        cancel_runner.step += 1
        cancel_runner._reset_stream_state()
        with pytest.raises(asyncio.CancelledError): await cancel_runner.stream_llm()
        await cancel_runner._persist_cancel_snapshot()
        await cancel_runner.emit(ev.Cancelled())
    asyncio.run(cancel())
    cancel_messages = cancel_db.load_messages(cancel_runner.conversation_id, owner_id=cancel_runner.user_id)
    last = cancel_messages[-1]['metadata']['llm']
    assert last['request_id'] != cancel_messages[0]['metadata']['llm']['request_id']
    assert 'prompt_tokens' not in last
    assert parse(cancel_frames)[-1]['llm_call']['request_id'] == last['request_id']
    target = os.environ.get('FLOPS_CALL_FIXTURE')
    if target:
        assert Path(target).resolve().is_relative_to(Path('/tmp').resolve())
        Path(target).write_text(json.dumps({'events': events, 'replay': replay_events, 'messages': canonical, 'cancel_events': parse(cancel_frames), 'cancel_messages': cancel_messages}, ensure_ascii=False))


def test_identity_folding_and_legacy_fallback():
    first, second = new_call_identity('r', 1), new_call_identity('r', 2)
    coalescer = ChatV2StreamCoalescer()
    frames = [scope_sse('data: {"content":"A","done":false}\n\n', first), scope_sse('data: {"content":"B","done":false}\n\n', second)]
    result = []
    for frame in frames: result.extend(coalescer.feed(frame))
    result.extend(coalescer.flush())
    assert [p['content'] for p in parse(result)] == ['A', 'B']
    legacy = 'data: {"content":"legacy"}\n\n'
    assert scope_sse(legacy, None) == legacy
    messages = [{'role': 'assistant', 'metadata': {'llm': first}, 'tool_calls': [{'id': 't'}]}]
    assert tool_call_identity(messages, ['t']) == first


def test_resume_keeps_original_tool_call_identity(request, monkeypatch):
    runner, frames, db = make_runner(request, monkeypatch, [script(1, 'original tool call', 1)])
    async def execute():
        assert await runner.stream_llm()
        runner.session.append(await runner.build_reply())
        sync_session(db, runner.session)
        saved = runner.llm_call_identity.copy()
        runner.llm_call_identity = new_call_identity('later-run', 1)
        await runner.emit(ev.InteractionResolved('question', 'fixture_tool', 't1-0', {'answer': 'local'}))
        assert parse(frames)[-1]['llm_call'] == saved
        runner.resume_dispatch_only_this_step = True
        await runner.before_dispatch()
        assert runner.llm_call_identity == saved
        await runner.emit(ev.ToolResult(0, 'fixture_tool', {'resumed': True}))
        assert parse(frames)[-1]['llm_call'] == saved
    asyncio.run(execute())


def test_cancel_during_retry_backoff_does_not_restore_discarded_partial(request, monkeypatch):
    runner, frames, db = make_runner(request, monkeypatch, [[TextStreamChunk('discarded'), RuntimeError('retry')]])
    original_sleep = asyncio.sleep
    async def cancel_sleep(delay):
        if runner.stream_acc is None:
            raise asyncio.CancelledError()
        await original_sleep(delay)
    monkeypatch.setattr(asyncio, 'sleep', cancel_sleep)
    async def execute():
        with pytest.raises(asyncio.CancelledError): await runner.stream_llm()
        assert runner.stream_acc is None
        await runner._persist_cancel_snapshot()
    asyncio.run(execute())
    saved = db.load_messages(runner.conversation_id, owner_id=runner.user_id)
    assert not any('discarded' in str(m.get('content')) for m in saved)
