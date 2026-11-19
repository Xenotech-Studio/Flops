"""Real HTTP + shared client + Runtime + product completion validation.

Only entry/persistence/business tools are replaced; no OAuth or live model calls.
"""
import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest

from agent.conversation_system.flops_runner import FlopsRunner
from agent.llm_system import responses_backend as rb, codex_stream
from agent.llm_system.stream_chunks import ResponsesStateFinishChunk
from agent.usage_system.metering import ConversationUsageTracker
from flops_agent import Runtime, Runner, Session, Query, RunStatus, TextStreamChunk, ReasoningStreamChunk, ToolCallStreamChunk
from flops_agent.engine.runtime import LLMStreamRetryPolicy
from flops_agent.entities import events as ev
from test_codex_backend import upstream, event, done, item_done, MSG, REASON, CALL


@pytest.fixture
def harness(upstream):
    import server
    u = upstream
    box = SimpleNamespace(tools=[], runners=[])

    class Product(FlopsRunner):
        emit = Runner.emit
        on_event = Runner.on_event
        on_loop_end = Runner.on_loop_end
        on_cancelled = Runner.on_cancelled
        finalize = Runner.finalize
        before_dispatch = Runner.before_dispatch
        prepare_dispatch = Runner.prepare_dispatch
        should_continue = Runner.should_continue
        on_step_end = Runner.on_step_end

        async def on_loop_start(self):
            self.user_id = 'test-empty-owner'
            self.conversation_id = self.session.session_id
            self.chat_run_id = self.run.id
            self.request_id = 'req-empty-http'
            self.model_for_user = 'test-empty-owner:codex/fixture-codex'
            self.chat_messages = self.session.messages
            self.keys = {}
            self.request_params = {'reasoning_effort': 'low'}
            self.step_timings = {}
            self.usage_session = ConversationUsageTracker({})
            box.runners.append(self)

        async def plan_step(self):
            self._reset_stream_state()
            self._step_retry_count = self._empty_completion_count = self._attempt_serial = 0
            self._step_failed_attempts = []
            self._step_started_at = time.time()
            return await Runner.plan_step(self)

        async def build_request(self):
            return self.apply_reply_rescue({'model': 'openai/fixture-codex', 'api_key': u.cred['access_token'],
                    'flops_backend': 'codex', '_flops_retry_managed': True,
                    'messages': list(self.session.messages), 'reasoning_effort': 'low', 'reasoning_summary': 'auto'})

        async def _start_prefill_progress(self):
            pass

        async def build_reply(self):
            msg = await Runner.build_reply(self)
            if msg is not None:
                msg['metadata'] = {'llm': self.last_call_meta}
            return msg

        async def handle_tool_call(self, index, call):
            # Only this fixture function can execute, once the full stream passed.
            assert call.function.name == 'fixture_add'
            box.tools.append(call.id)
            self.session.append({'role': 'tool', 'tool_call_id': call.id, 'content': '3'})
            return True

    def runtime(max_attempts=3, backoffs=(0, 0)):
        return Runtime(llm=server._llm_stream_client, runner=Product,
            llm_stream_retry=LLMStreamRetryPolicy(max_attempts=max_attempts, backoffs=backoffs,
                                                is_retriable=server._is_transient_llm_error))

    async def drive(rt=None):
        rt = rt or runtime()
        assert rt.llm is server._llm_stream_client
        session = Session('test-empty-session', owner_id='test-empty-owner')
        run = rt.start(session, Query.text('fixture only'))
        events = [delivery.event async for delivery in run]
        return run, events, session
    box.runtime, box.drive, box.upstream = runtime, drive, u
    return box


def queue(h, *scripts):
    for script in scripts:
        h.upstream.queue.append((200, script))


def test_empty_then_text_real_runtime_preserves_each_attempt_usage(harness, caplog):
    h = harness
    caplog.set_level(logging.INFO)
    queue(h, [done(input_tokens=100, output_tokens=17)], [done([MSG], input_tokens=110, output_tokens=2)])
    run, events, session = asyncio.run(h.drive())
    assert run.status is RunStatus.DONE and len(h.upstream.calls) == 2
    assert len([e for e in events if isinstance(e, ev.LLMStreamRetrying)]) == 1
    replies = [m for m in session.messages if m.get('role') == 'assistant']
    assert len(replies) == 1 and replies[0]['content'] == 'OK'
    meta = replies[0]['metadata']['llm']
    assert meta['prompt_tokens'] == 110 and meta['completion_tokens'] == 2
    assert meta['retry_attempts'][0]['usage']['input_tokens'] == 100
    attempts = [json.loads(r.message.split('LLM_ATTEMPT_END ', 1)[1]) for r in caplog.records if 'LLM_ATTEMPT_END ' in r.message]
    assert [a['usage']['output_tokens'] for a in attempts] == [17, 2]
    assert all('_flops_retry_managed' not in c[2] for c in h.upstream.calls)


def test_three_empty_is_bounded_even_when_general_policy_allows_nine(harness):
    h = harness
    queue(h, *[[done(input_tokens=100, output_tokens=18)]] * 3)
    run, events, session = asyncio.run(h.drive(h.runtime(max_attempts=9)))
    assert run.status is RunStatus.FAILED and len(h.upstream.calls) == 3
    errors = [e.message for e in events if isinstance(e, ev.Error)]
    assert len(errors) == 1 and '已重试2次' in errors[0] and 'req-empty-http' in errors[0]
    assert not [m for m in session.messages if m.get('role') == 'assistant']
    assert len([e for e in events if isinstance(e, ev.LLMStreamRetrying)]) == 2


@pytest.mark.parametrize('opaque', [False, True])
def test_usage_only_and_encrypted_only_are_not_answers(harness, opaque, caplog):
    h = harness; caplog.set_level(logging.INFO)
    item = {**REASON, 'summary': []}
    queue(h, [done([item] if opaque else [], input_tokens=40, output_tokens=21)], [done([MSG])])
    run, events, session = asyncio.run(h.drive())
    assert run.status is RunStatus.DONE and len(h.upstream.calls) == 2
    assert not [e for e in events if isinstance(e, ev.ReasoningDelta)]
    assert REASON['encrypted_content'] not in caplog.text
    diagnostics = [json.loads(r.message.split('RESPONSES_ATTEMPT_END ',1)[1]) for r in caplog.records if 'RESPONSES_ATTEMPT_END ' in r.message]
    assert diagnostics[0]['usage']['output_tokens'] == 21
    if opaque:
        assert diagnostics[0]['output_items'][0]['encrypted_chars'] > 0


@pytest.mark.parametrize('with_summary', [False, True])
def test_hosted_tool_without_answer_is_not_replayed(harness, with_summary):
    h = harness
    hosted = {'type':'web_search_call','id':'ws','status':'completed','action':{'query':'fixture'}}
    queue(h, [item_done(hosted), done([hosted] + ([REASON] if with_summary else []))])
    run, events, session = asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls) == 1 and h.tools == []
    assert not [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert any('避免重复执行' in e.message for e in events if isinstance(e, ev.Error))


@pytest.mark.parametrize('code', ['insufficient_quota','context_length_exceeded','invalid_request_error','invalid_api_key'])
def test_permanent_failed_is_not_empty_or_retried(harness, code):
    h = harness
    queue(h, [event('response.failed',response={'status':'failed','error':{'code':code,'message':'fixture'}})])
    run, events, _ = asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls) == 1
    assert not [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert not any('空响应' in e.message for e in events if isinstance(e, ev.Error))


def test_http_503_has_one_runtime_budget_not_three_times_three(harness):
    h = harness
    for _ in range(3): h.upstream.queue.append((503, {'error': 'fixture transient'}))
    run, events, _ = asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls) == 3
    assert len([e for e in events if isinstance(e, ev.LLMStreamRetrying)]) == 2


def test_disconnect_after_partial_text_keeps_kiki_retry_and_rolls_back_reply(harness):
    h = harness
    queue(h, [event('response.output_text.delta',delta='partial')], [done([MSG])])
    run, events, session = asyncio.run(h.drive())
    assert run.status is RunStatus.DONE and len(h.upstream.calls) == 2
    assert [m['content'] for m in session.messages if m.get('role') == 'assistant'] == ['OK']
    retries = [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert len(retries) == 1 and retries[0].partial_len == len('partial')


def test_empty_then_terminal_only_tool_executes_exactly_once(harness):
    h = harness
    queue(h, [done()], [done([CALL])], [done([MSG])])
    run, events, session = asyncio.run(h.drive())
    assert run.status is RunStatus.DONE and len(h.upstream.calls) == 3
    assert h.tools == ['call_fixture']
    assert len([m for m in session.messages if m.get('role') == 'tool']) == 1


@pytest.mark.parametrize('name', ['codex','siwc','deepseek','glm'])
def test_terminal_recovery_and_delta_done_dedup_common_to_channels(upstream, monkeypatch, name):
    from dataclasses import replace
    p=upstream
    config=replace(codex_stream.CODEX_BACKEND_CONFIG,name=name,base_url=p.base,use_proxy=False,
        preserve_response_items=(name=='codex'),emit_reasoning_summary=True)
    async def go():
        for script in ([done([MSG,REASON,CALL])],
          [event('response.output_item.added',output_index=0,item={**MSG,'content':[]}),
           event('response.output_text.delta',output_index=0,delta='O'),
           event('response.output_text.done',output_index=0,text='OK'), item_done(MSG),
           event('response.output_item.added',output_index=1,item={**REASON,'summary':[]}),
           event('response.reasoning_summary_text.delta',output_index=1,item_id='rs',summary_index=0,delta='Short '),
           item_done(REASON,1),event('response.output_item.added',output_index=2,item={**CALL,'arguments':''}),
           event('response.function_call_arguments.delta',output_index=2,item_id='fc',delta='{"a":1,'),
           event('response.function_call_arguments.done',output_index=2,item_id='fc',arguments=CALL['arguments']),
           item_done(CALL,2),done([MSG,REASON,CALL])]):
            p.queue.append((200,script))
            stream=await rb.open_responses_stream(config,model='fixture',api_key='fixture',messages=[{'role':'user','content':'test'}])
            chunks=[c async for c in stream]
            assert ''.join(c.text for c in chunks if isinstance(c,TextStreamChunk))=='OK'
            assert ''.join(c.text for c in chunks if isinstance(c,ReasoningStreamChunk))=='Short summary'
            assert ''.join(c.arguments_delta or '' for c in chunks if isinstance(c,ToolCallStreamChunk))==CALL['arguments']
            assert len([c for c in chunks if isinstance(c,ToolCallStreamChunk) and c.name])==1
    asyncio.run(go())


def test_cancel_during_retry_backoff_does_not_send_second_http(harness):
    h=harness
    queue(h,[done()])
    async def go():
        rt=h.runtime(backoffs=(10,10));session=Session('test-stop-empty',owner_id='test-empty-owner')
        run=rt.start(session,Query.text('fixture'))
        events=[]
        async for delivery in run:
            events.append(delivery.event)
            if isinstance(delivery.event,ev.LLMStreamRetrying):await run.stop()
        return run,events
    run,events=asyncio.run(asyncio.wait_for(go(),3))
    assert run.status is RunStatus.STOPPED and len(h.upstream.calls)==1
    assert not [e for e in events if isinstance(e,ev.Error)]


def test_visible_summary_uses_existing_rescue_not_empty_retry(harness):
    h=harness;queue(h,[done([REASON])],[done([MSG])])
    run,events,session=asyncio.run(h.drive())
    assert run.status is RunStatus.DONE and len(h.upstream.calls)==2
    assert not [e for e in events if isinstance(e,ev.LLMStreamRetrying)]
    assert [m['content'] for m in session.messages if m.get('role')=='assistant']==['OK']


def test_hosted_status_without_item_then_disconnect_is_not_replayed(harness):
    h=harness;queue(h,[event('response.web_search_call.searching',item_id='ws')])
    run,events,_=asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls)==1
    assert not [e for e in events if isinstance(e,ev.LLMStreamRetrying)]


def test_whitespace_already_emitted_is_not_reclassified_as_retryable_empty(harness):
    h=harness;queue(h,[event('response.output_text.delta',delta=' '),done()])
    run,events,_=asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls)==1
    assert not [e for e in events if isinstance(e,ev.LLMStreamRetrying)]


def test_unknown_output_is_an_explicit_nonretryable_protocol_error(harness):
    h=harness;queue(h,[done([{'type':'unknown_tool','content':'PRIVATE-FIXTURE'}])])
    run,events,_=asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls)==1
    errors=[e.message for e in events if isinstance(e,ev.Error)]
    assert errors and '空响应' not in errors[0] and 'PRIVATE-FIXTURE' not in errors[0]


def test_incomplete_is_not_normalized_into_empty_stop(harness):
    h=harness
    queue(h,*[[event('response.incomplete',response={'status':'incomplete','incomplete_details':{'reason':'max_output_tokens'},'usage':{'input_tokens':100,'output_tokens':10}})]]*3)
    run,events,_=asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls)==3
    assert all(e.exc_type!='EmptyLLMResponseError' for e in events if isinstance(e,ev.LLMStreamRetrying))
    assert not any('空响应' in e.message for e in events if isinstance(e,ev.Error))


def test_steer_during_empty_backoff_accepts_once_without_new_retry_charge(harness):
    h=harness;queue(h,[done()],[done([MSG])])
    async def go():
        rt=h.runtime(backoffs=(10,10));session=Session('test-empty-steer',owner_id='test-empty-owner')
        run=rt.start(session,Query.text('original'))
        events=[]
        async for delivery in run:
            events.append(delivery.event)
            if isinstance(delivery.event,ev.LLMStreamRetrying):
                rt.deliver('test-empty-steer',{'role':'user','content':'added once'},when='step')
        return run,events,session
    run,events,session=asyncio.run(asyncio.wait_for(go(),3))
    assert run.status is RunStatus.DONE and len(h.upstream.calls)==2
    assert len([e for e in events if isinstance(e,ev.LLMStreamRetrying)])==1
    assert [m.get('content') for m in session.messages].count('added once')==1
    assert json.dumps(h.upstream.calls[1][2]['input']).count('added once')==1
    assert [r['outcome'] for r in h.runners[0]._step_failed_attempts]==['empty']


def test_safe_diagnostics_preserve_counts_without_payloads(harness,caplog):
    h=harness;caplog.set_level(logging.INFO)
    secret='PRIVATE-FIXTURE-NEVER-LOG'
    msg={**MSG,'content':[{'type':'output_text','text':secret}]}
    reason={**REASON,'encrypted_content':secret,'summary':[{'type':'summary_text','text':secret}]}
    queue(h,[done([msg,reason],input_tokens=45,output_tokens=21,output_tokens_details={'reasoning_tokens':17})])
    run,_,_=asyncio.run(h.drive());assert run.status is RunStatus.DONE
    records=[json.loads(r.message.split('RESPONSES_ATTEMPT_END ',1)[1]) for r in caplog.records if 'RESPONSES_ATTEMPT_END ' in r.message]
    assert len(records)==1 and records[0]['events']=={'response.completed':1}
    assert records[0]['terminal']['finish_reason']=='stop'
    assert records[0]['usage']['output_tokens_details']['reasoning_tokens']==17
    assert records[0]['output_items'][0]['text_chars']==len(secret)
    assert secret not in json.dumps(records)
    assert 'PRIVATE-FIXTURE' not in '\n'.join(r.message for r in caplog.records if 'LLM_ATTEMPT_END ' in r.message)


@pytest.mark.parametrize('status,code',[(400,'context_length_exceeded'),(401,'invalid_api_key'),(429,'insufficient_quota')])
def test_http_auth_length_and_quota_never_enter_empty_retry(harness,status,code):
    h=harness;h.upstream.queue.append((status,{'error':{'code':code,'message':'fixture'}}))
    run,events,_=asyncio.run(h.drive())
    assert run.status is RunStatus.FAILED and len(h.upstream.calls)==1
    assert not [e for e in events if isinstance(e,ev.LLMStreamRetrying)]


def test_explicit_context_overflow_is_excluded_from_generic_transient_retry():
    import server

    class WrappedOverflow(RuntimeError):
        status_code = 502
        body = {"error": {"code": "context_length_exceeded"}}

    class TransientFailure(RuntimeError):
        status_code = 503

    assert server._is_transient_llm_error(WrappedOverflow("responses wrapper")) is False
    assert server._is_transient_llm_error(TransientFailure("server unavailable")) is True


def test_retry_emits_existing_wire_rollback_and_final_error(harness):
    import server
    h=harness;queue(h,*[[done()]]*3)
    run,events,_=asyncio.run(h.drive())
    wires=[json.loads(server.to_sse(e).removeprefix('data: ').strip()) for e in events if isinstance(e,(ev.LLMStreamRetrying,ev.ProductEvent,ev.Error))]
    assert len([v for v in wires if v.get('type')=='v2_step_rollback'])==2
    assert len([v for v in wires if v.get('type')=='llm_retrying'])==2
    terminal=[v for v in wires if v.get('error')]
    assert len(terminal)==1 and terminal[0]['done'] and '已重试2次' in terminal[0]['error']


from test_context_usage import path


def test_cancel_finalization_accounts_known_usage_once_without_reply(path):
    from flops_agent import FinishStreamChunk
    p=path;r=p.runner();seen=[]
    r.usage_session=SimpleNamespace(add_step=lambda model,usage:seen.append(usage))
    async def go():
        await r.before_llm_call()
        await r.on_chunk(FinishStreamChunk(usage={'prompt_tokens':77,'completion_tokens':17,'total_tokens':94}))
        await r.finalize(RunStatus.STOPPED)
        await r.finalize(RunStatus.STOPPED)
    asyncio.run(go())
    assert len(seen)==1 and seen[0]['prompt_tokens']==77
    assert r._step_failed_attempts[0]['outcome']=='cancelled'
    # The attempt keeps only its call identity; no usage may leak onto a later reply.
    assert set(r.last_call_meta or {}) <= {'request_id','run_id','step','attempt'}
    assert r._step_retry_count==0
