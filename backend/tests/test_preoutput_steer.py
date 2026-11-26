"""Durable injection, stream ownership and actual Responses seam acceptance."""
import asyncio
import json
import uuid
from unittest.mock import AsyncMock
import pytest
import httpx
import redis
from redis.asyncio.connection import AbstractConnection
from agent.conversation_system import durable_input, run_thinking
from agent.conversation_system.data import inbound, conversation
from agent.conversation_system.inbox import FlopsInbox
from agent.llm_system import responses_backend as responses
from agent.llm_system.stream_chunks import ReasoningEvidenceFinishChunk, adapt_litellm_stream
from agent.llm_system.stream_diagnostics import observe_llm_stream
from flops_agent import Run, Runtime, Session, Query, RunStatus
from flops_agent.entities.contracts import TextStreamChunk, ReasoningStreamChunk, FinishStreamChunk
from flops_agent.seams.database import sync_session
from infra import redis_clients
from test_context_usage import path  # noqa: F401


def test_actual_client_runner_durable_admission_and_restore(path, monkeypatch):
    async def case():
        p = path
        p.rt.inbox = FlopsInbox()
        monkeypatch.setattr(redis_clients, 'redis_client_user', redis.Redis(decode_responses=True))
        ready, closed, wire = asyncio.Event(), asyncio.Event(), []
        async def events(payload, token, config):
            wire.append(payload)
            if len(wire) == 1:
                try:
                    yield {'type': 'response.reasoning_summary_text.delta', 'item_id': 'rs1', 'summary_index': 0, 'delta': 'discarded summary'}
                    ready.set()
                    await asyncio.Event().wait()
                finally: closed.set()
            else:
                assert closed.is_set()
                yield {'type': 'response.output_text.delta', 'delta': 'replacement answer'}
                yield {'type': 'response.completed', 'response': {'usage': {'input_tokens': 134020, 'output_tokens': 10, 'input_tokens_details': {'cached_tokens': 1200}}}}
        monkeypatch.setattr(responses, 'iter_responses_events', events)
        from agent.llm_system import siwc_tokens
        monkeypatch.setattr(siwc_tokens, 'get_user_siwc_models', lambda owner: ([{'slug': 'gpt-6.1-sol', 'context_window': 500000, 'supported_reasoning_levels': [{'effort': 'high'}, {'effort': 'xhigh'}], 'supports_reasoning_summaries': True}] if owner == p.uid else []))
        runner = p.runner()
        runner.run = Run('fixture-steer', session_id=p.cid, owner_id=p.uid)
        runner._thinking_selection = run_thinking.capture(p.model, {'thinking_strength': 'xhigh'}, input_id='first')
        runner.thinking_strength_request = 'xhigh'
        runner._step_arrivals = []
        runner.persist = AsyncMock(side_effect=lambda: sync_session(p.db, runner.session, keys={}))
        task = asyncio.create_task(runner.stream_llm())
        await asyncio.wait_for(ready.wait(), 2)
        selected = run_thinking.capture(p.model, {'thinking_strength': 'high'}, input_id='injected')
        durable_input.receive(p.uid, p.cid, 'injected', {'role': 'user', 'content': 'new instruction', 'metadata': {run_thinking.FIELD: selected.dump()}}, None)
        import server
        p.db.patch_meta(p.cid, {'active_chat_v2_run_id': runner.chat_run_id}, owner_id=p.uid)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as client:
            response = await client.post(f'/api/conversations/{p.cid}/send_queue/injected/inject', headers={'Authorization': 'Bearer fixture-context'})
        assert response.status_code == 200 and response.json()['injected'] == 'injected'
        assert await asyncio.wait_for(task, 3)
        assert len(wire) == 2 and closed.is_set()
        assert 'new instruction' in json.dumps(wire[1]['input'])
        assert 'discarded summary' not in json.dumps(wire[1])
        assert runner._thinking_selection.input_id == 'injected'
        assert runner._thinking_selection.requested == 'high'
        assert wire[0]['reasoning']['effort'] == 'xhigh'
        assert wire[1]['reasoning']['effort'] == 'high'
        assert runner.last_call_meta['prompt_tokens'] == 134020
        assert runner.last_call_meta['cached_tokens'] == 1200
        receipt = inbound.get(p.uid, p.cid, 'injected')
        assert receipt['state'] == 'delivered' and receipt['run_id'] == runner.chat_run_id
        assert len([m for m in runner.session.messages if (m.get('metadata') or {}).get('client_msg_id') == 'injected']) == 1
        resets = [e.payload for e in p.frames if getattr(e, 'payload', {}).get('type') == 'llm_attempt_reset']
        assert resets == [{'type': 'llm_attempt_reset', 'reason': 'steer', 'scope': 'reasoning'}]
        runner.session.append(await runner.build_reply())
        await runner._sync_messages_and_touch()
        restored = p.rt.load_session_sync(p.cid, owner_id=p.uid)
        assert [m.get('content') for m in restored.messages].count('new instruction') == 1
        assert not restored.messages[-1].get('reasoning_content')
        assert not inbound.injections(p.uid, p.cid)
        body = await p.get()
        assert body['context_usage']['last_input']['tokens'] == 134020
    asyncio.run(case())


def test_wakeup_cancel_during_redis_pool_probe(monkeypatch):
    async def case():
        client = redis.Redis(decode_responses=True)
        monkeypatch.setattr(redis_clients, 'redis_client_user', client)
        session = Session('test-steer-cancel-probe', owner_id='test-steer-owner')
        channel = inbound.injection_channel(session.owner_id, session.session_id)
        original_probe = AbstractConnection.can_read_destructive
        probe_entered = asyncio.Event()

        async def probe(connection):
            probe_entered.set()
            asyncio.get_running_loop().call_soon(wake.cancel)
            return await original_probe(connection)

        monkeypatch.setattr(AbstractConnection, 'can_read_destructive', probe)
        wake = asyncio.create_task(FlopsInbox().wait_for_steer(session))
        try:
            done, _ = await asyncio.wait({wake}, timeout=1)
            assert probe_entered.is_set()
            assert wake in done and wake.cancelled()
        finally:
            if not wake.done():
                wake.cancel()
            await asyncio.gather(wake, return_exceptions=True)

        async def wait_for_disconnect():
            while client.pubsub_numsub(channel)[0][1]:
                await asyncio.sleep(.01)

        await asyncio.wait_for(wait_for_disconnect(), 1)
        client.close()

    asyncio.run(case())


def test_wakeup_is_owner_scoped_and_waiting_key_cannot_spin(monkeypatch):
    async def case():
        r = redis.Redis(decode_responses=True)
        monkeypatch.setattr(redis_clients, 'redis_client_user', r)
        uid, cid = 'test-steer-owner', 'test-steer-' + uuid.uuid4().hex
        conversation.save_conversation({'id': cid, 'user_id': uid, 'title': 'fixture'})
        session, inbox = Session(cid, owner_id=uid), FlopsInbox()
        durable_input.receive(uid, cid, 'pending', {'role': 'user', 'content': 'fixture'}, None)
        wake = asyncio.create_task(inbox.wait_for_steer(session))
        # A bounded absence check: an unrelated user's notification cannot deliver.
        inbound.notify_injection('test-other-owner', cid)
        with pytest.raises(asyncio.TimeoutError): await asyncio.wait_for(asyncio.shield(wake), .05)
        assert inbound.request_injection(uid, cid, 'pending')
        await asyncio.wait_for(wake, 1)
        assert await inbox.poll(session, 'steer') == [{'_durable_input_id': 'pending'}]
        # A recreated subscriber checks durable rows even if publish happened first.
        await asyncio.wait_for(FlopsInbox().wait_for_steer(session), 1)
        item = inbound.next_input(uid, cid, client_msg_id='pending')
        inbound.mark_waiting_key(item, "fixture-key-unavailable")
        wake = asyncio.create_task(inbox.wait_for_steer(session))
        with pytest.raises(asyncio.TimeoutError): await asyncio.wait_for(asyncio.shield(wake), .05)
        wake.cancel();await asyncio.gather(wake, return_exceptions=True)
        assert inbound.get(uid, cid, 'pending')['state'] == 'waiting_key'
        # Redis notices the socket close asynchronously after the subscriber exits.
        async def wait_for_disconnect():
            channel = inbound.injection_channel(uid, cid)
            while r.pubsub_numsub(channel)[0][1]:
                await asyncio.sleep(.01)
        await asyncio.wait_for(wait_for_disconnect(), 1)
    asyncio.run(case())


@pytest.mark.parametrize('kind', ['reasoning', 'encrypted', 'usage', 'empty'])
def test_nonbody_channels_remain_replaceable(kind):
    async def case():
        ready, closed = asyncio.Event(), asyncio.Event()
        class Client:
            n = 0
            async def acompletion(self, **kwargs):
                self.n += 1;n = self.n
                async def stream():
                    if n == 1:
                        try:
                            yield {'reasoning': ReasoningStreamChunk('summary'), 'encrypted': ReasoningEvidenceFinishChunk(encrypted_content_chars=300), 'usage': FinishStreamChunk(usage={'prompt_tokens': 100, 'completion_tokens': 900}), 'empty': TextStreamChunk('')}[kind]
                            ready.set();await asyncio.Event().wait()
                        finally: closed.set()
                    else:
                        assert closed.is_set();yield TextStreamChunk('new')
                return stream()
        rt = Runtime(llm=Client());s = Session('nonbody')
        run = rt.start(s, Query.text('original'))
        await asyncio.wait_for(ready.wait(), 1)
        rt.deliver('nonbody', {'role':'user', 'content':'steer'}, when='step')
        assert await asyncio.wait_for(run.wait(), 1) is RunStatus.DONE
        assert [m['content'] for m in s.messages] == ['original', 'steer', 'new']
        assert s.messages[-1].get('reasoning_content', '') == ''
    asyncio.run(case())


@pytest.mark.parametrize('started', [False, True])
def test_nested_streams_close_even_before_first_iteration(started):
    async def case():
        class Raw:
            closes = 0
            def __aiter__(self): return self
            async def __anext__(self): return {'choices':[{'delta': {'reasoning_content': 'fixture'}}]}
            async def aclose(self): self.closes += 1
        source = Raw()
        stream = observe_llm_stream(adapt_litellm_stream(source), model='fixture')
        if started: assert isinstance(await stream.__anext__(), ReasoningStreamChunk)
        await stream.aclose();await stream.aclose()
        assert source.closes == 1
    asyncio.run(case())


def test_responses_open_closed_before_outer_iteration(monkeypatch):
    async def case():
        closed = asyncio.Event()
        async def chunks(*args):
            try:
                yield {'choices': [{'delta': {'role': 'assistant'}}]}
                await asyncio.Event().wait()
            finally: closed.set()
        monkeypatch.setattr(responses, 'iter_chat_chunks', chunks)
        from agent.llm_system.siwc_stream import SIWC_BACKEND_CONFIG
        stream = await responses.open_responses_stream(SIWC_BACKEND_CONFIG, model='fixture', api_key='fixture-only')
        observed = observe_llm_stream(stream, model='fixture')
        await observed.aclose()
        assert closed.is_set()
    asyncio.run(case())


def test_attempt_reset_and_accepted_inputs_survive_coalesced_replay():
    from agent.llm_system.stream_coalescer_impl import ChatV2StreamCoalescer
    from flops_agent.seams.run_store import InMemoryRunStore

    async def case():
        store = InMemoryRunStore()
        run = Run('fixture-reset-replay', session_id='fixture-replay',
                  owner_id='test-steer-owner', store=store,
                  coalescer=ChatV2StreamCoalescer())
        events = [
            {'type': 'tool_result_chunk', 'index': 0, 'set': {'stdout': 'previous tool'}},
            {'type': 'tool_result', 'index': 0, 'result': 'previous tool'},
            {'type': 'thinking_delta', 'delta': 'discard one'},
            {'type': 'llm_attempt_reset', 'reason': 'steer', 'scope': 'reasoning'},
            {'type': 'user_injection', 'client_msg_id': 'one', 'content': 'first addition'},
            {'type': 'thinking_delta', 'delta': 'discard two'},
            {'type': 'llm_attempt_reset', 'reason': 'steer', 'scope': 'reasoning'},
            {'type': 'user_injection', 'client_msg_id': 'two', 'content': 'second addition'},
            {'type': 'thinking_delta', 'delta': 'current reasoning'},
            {'content': 'replacement body', 'done': True},
        ]
        for event in events:
            await run.emit('data: ' + json.dumps(event) + '\n\n')
        await run.finish()
        cached = store.buffer_range(run.id, 0)
        assert [json.loads(chunk.removeprefix('data: ')) for chunk in cached] == events
        # Every reconnect cursor preserves reset-before-injection ordering. A
        # reset never overwrites a previous tool snapshot or another injection.
        for cursor in range(len(cached) + 1):
            replay = [item.event async for item in run.subscribe(from_cursor=cursor)]
            assert replay == cached[cursor:]

    asyncio.run(case())


@pytest.mark.parametrize('phase', ['preheaders', 'headers', 'summary', 'encrypted'])
def test_local_http_through_singleton_responses_transport(path, monkeypatch, phase):
    from dataclasses import replace
    from agent.llm_system import siwc_stream
    from agent.llm_system.responses_backend import iter_responses_events
    # The shared context fixture replaces transport only; use the actual module
    # implementation for this local TCP acceptance test.
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('fixture_real_responses_transport', Path(responses.__file__))
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(responses, 'iter_responses_events', module.iter_responses_events)

    async def case():
        accepted = asyncio.Queue(); closed = asyncio.Event(); requests = []; handlers = set(); thoughts = asyncio.Event()
        async def handle(reader, writer):
            task = asyncio.current_task();handlers.add(task)
            index = 0
            try:
                header = await reader.readuntil(b'\r\n\r\n')
                length = next(int(h.split(b':',1)[1]) for h in header.split(b'\r\n') if h.lower().startswith(b'content-length:'))
                requests.append(json.loads(await reader.readexactly(length)));index=len(requests)
                if index != 1 or phase != 'preheaders':
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n')
                    events = []
                    if index == 1:
                        events.append({'type':'response.created','response':{'id':'fixture-response'}})
                        if phase == 'summary':events.append({'type':'response.reasoning_summary_text.delta','item_id':'rs1','summary_index':0,'delta':'temporary summary'})
                        if phase == 'encrypted':events.append({'type':'response.output_item.done','item':{'type':'reasoning','id':'rs1','encrypted_content':'fixture-nonsecret-proof'}})
                    else:
                        events = [{'type':'response.output_text.delta','delta':'new result'}, {'type':'response.completed','response':{'usage':{'input_tokens':100,'output_tokens':3}}}]
                    for event in events:writer.write(('data: '+json.dumps(event)+'\n\n').encode())
                    await writer.drain()
                await accepted.put(index)
                if index == 1:
                    if phase != 'summary':
                        await reader.read()  # no natural completion
                    else:
                        eof = asyncio.create_task(reader.read())
                        try:
                            while not eof.done():
                                writer.write(('data: '+json.dumps({'type':'response.reasoning_summary_text.delta','item_id':'rs1','summary_index':0,'delta':'still reasoning '})+'\n\n').encode())
                                await writer.drain()
                                try: await asyncio.wait_for(asyncio.shield(eof), .005)
                                except asyncio.TimeoutError: pass
                        finally:
                            if not eof.done(): eof.cancel()
                            await asyncio.gather(eof,return_exceptions=True)
            finally:
                writer.close();await writer.wait_closed();handlers.discard(task)
                if index == 1:closed.set()
        upstream = await asyncio.start_server(handle,'127.0.0.1',0)
        endpoint='http://127.0.0.1:'+str(upstream.sockets[0].getsockname()[1])+'/v1/responses'
        monkeypatch.setattr(siwc_stream,'SIWC_BACKEND_CONFIG',replace(siwc_stream.SIWC_BACKEND_CONFIG,base_url=endpoint.rsplit("/responses",1)[0],use_proxy=False))
        p=path; p.rt.inbox=FlopsInbox()
        monkeypatch.setattr(redis_clients,'redis_client_user',redis.Redis(decode_responses=True))
        runner=p.runner();runner.run=Run('fixture-local',session_id=p.cid,owner_id=p.uid);runner._step_arrivals=[]
        original_chunk = runner.on_chunk
        reasoning_count = 0
        async def observe_chunk(chunk):
            nonlocal reasoning_count
            await original_chunk(chunk)
            if isinstance(chunk, ReasoningStreamChunk):
                reasoning_count += 1
                if reasoning_count >= 3:thoughts.set()
        runner.on_chunk = observe_chunk
        work=asyncio.create_task(runner.stream_llm())
        try:
            assert await asyncio.wait_for(accepted.get(),2)==1
            if phase == 'summary':await asyncio.wait_for(thoughts.wait(),1)
            durable_input.receive(p.uid,p.cid,'tcp-input',{'role':'user','content':'included in replacement'},None)
            import time
            start=time.monotonic()
            assert inbound.request_injection(p.uid,p.cid,'tcp-input')
            assert await asyncio.wait_for(accepted.get(),2)==2
            elapsed=time.monotonic()-start
            assert await asyncio.wait_for(work,2)
            await asyncio.wait_for(closed.wait(),1)
            assert len(requests)==2 and 'included in replacement' in json.dumps(requests[1]['input'])
            assert runner.reasoning_text=='' and runner.last_call_meta['prompt_tokens']==100
            print(f'Flops singleton Responses {phase}: cancel/reissue_ms={elapsed*1000:.1f}, requests=2, admitted=1')
        finally:
            if not work.done():work.cancel()
            await asyncio.gather(work,return_exceptions=True)
            upstream.close();await upstream.wait_closed()
            for task in list(handlers):task.cancel()
            await asyncio.gather(*handlers,return_exceptions=True)
    asyncio.run(case())
