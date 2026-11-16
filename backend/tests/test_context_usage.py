"""Display occupancy through the real runner/client/converter/store/GET, isolated DB only."""
import asyncio
import copy
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import redis
from uuid import uuid4

from agent.conversation_system import context_usage as cu
from agent.conversation_system import flops_runner as fr
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.llm_system import responses_backend, request_log
from flops_agent import Runtime
from flops_agent.seams.database import sync_session
from test_flops_agent_hooks import _mk_runner


@pytest.fixture
def path(monkeypatch):
    import server
    uid, cid = 'test-context-owner', 'test-context-' + uuid4().hex
    model = uid + ':siwc/gpt-6.1-sol'
    r = redis.Redis(decode_responses=True)
    r.set(f'user:{uid}', json.dumps({'id': uid}))
    r.set(f'access_token:{uid}:fixture-context', 'fixture-device')
    r.set('access_token_lookup:fixture-context', uid)
    monkeypatch.setattr(server.app.state, 'redis_user', r, raising=False)
    monkeypatch.setattr(server, 'redis_client_user', r)
    monkeypatch.setattr(server, 'get_conversation_model', lambda user, conv: conv.get('model', model))
    monkeypatch.setattr(cu, 'model_context_window_info', lambda mid: {'tokens': 500000 if mid == model else 200000, 'source': 'provider', 'is_fallback': False})
    monkeypatch.setattr(request_log, 'FLOPS_DEBUG_LLM_LOGS', False)
    monkeypatch.setattr(fr, 'get_litellm_model_and_kwargs', lambda mid: ('gpt-6.1-sol', {'api_key': 'fixture-secret', 'flops_backend': 'siwc'}))
    # The client receives an existing resolved key in this fixture; no token manager/network.
    monkeypatch.setattr(fr, 'get_litellm_api_key', lambda *a, **k: 'fixture-secret')
    db = FlopsDatabase(r, merge_root_meta=server._merge_conv_meta_from_redis_meta_key)
    db.create_session(cid, meta={'id': cid, 'model': model, 'context_projection_snapshot': {'total_projection_tokens': 615180, 'as_of': '2026-09-10T00:00:00'}}, owner_id=uid)
    rt = Runtime(database=db, llm=server._llm_stream_client, session_class=FlopsSession)
    session = rt.load_session_sync(cid, owner_id=uid)
    session.append({'role': 'user', 'content': 'fixture question'})
    sync_session(db, session)
    behavior = {'input': 134000, 'text': 'fixture answer', 'summary': 'not returned to SIWC', 'tools': True, 'terminal': 'completed'}
    wire, frames = [], []
    async def events(payload, token, config):
        assert token == 'fixture-secret'
        wire.append(payload)
        yield {'type': 'response.reasoning_summary_text.delta', 'item_id': 'rs', 'summary_index': 0, 'delta': behavior['summary']}
        yield {'type': 'response.output_text.delta', 'delta': behavior['text']}
        if behavior['tools']:
            yield {'type': 'response.output_item.added', 'output_index': 0, 'item': {'id': 'item1', 'type': 'function_call', 'call_id': 'call1', 'name': 'fixture_tool'}}
            yield {'type': 'response.function_call_arguments.delta', 'item_id': 'item1', 'delta': '{"x":1}'}
        if behavior['terminal'] == 'disconnect':
            return
        usage = {'output_tokens': 5000, 'output_tokens_details': {'reasoning_tokens': 4900}}
        if behavior['input'] is not None:
            usage['input_tokens'] = behavior['input']
        response = {'usage': usage}
        if behavior['terminal'] == 'incomplete':
            response['incomplete_details'] = {'reason': 'max_output_tokens'}
        yield {'type': 'response.' + behavior['terminal'], 'response': response}
    monkeypatch.setattr(responses_backend, 'iter_responses_events', events)
    def runner(run='run-context', request='req-context'):
        obj = _mk_runner()
        obj.runtime = rt
        obj.session = rt.load_session_sync(cid, owner_id=uid)
        obj.chat_messages = obj.session.messages
        obj.user_id, obj.conversation_id, obj.conv_key = uid, cid, f'conversation:{uid}:{cid}'
        obj.request_id, obj.chat_run_id = request, run
        obj.model_for_user = model
        obj.keys = {}
        obj.run = SimpleNamespace(id=run, stop_requested=False)
        obj.step = 0
        obj._step_system_content = 'fixture system'
        obj.available_tools = [{'type': 'function', 'function': {'name': 'fixture_tool', 'parameters': {'type': 'object', 'properties': {'x': {'type': 'integer'}}}}}]
        obj.primary_tok, obj.tools_tok = 4, 30
        obj.primary_cc, obj.tools_cc = 14, 120
        obj.request_start_time = 0
        obj._start_prefill_progress = AsyncMock()
        obj._stop_prefill_progress = AsyncMock()
        obj._prepare_context_for_request = AsyncMock()
        async def emit(e):
            frames.append(e)
        obj.emit = emit
        return obj
    async def get(owner=uid):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as c:
            resp = await c.get(f'/api/conversations/{cid}?messages_limit=20&mark_read=false', headers={'Authorization': 'Bearer fixture-context'})
            assert resp.status_code == 200, resp.text[:300]
            return resp.json()
    return SimpleNamespace(uid=uid, cid=cid, model=model, db=db, rt=rt, behavior=behavior, wire=wire, frames=frames, runner=runner, get=get)


async def complete(p, runner):
    assert await runner.stream_llm()
    reply = await runner.build_reply()
    runner.session.append(reply)
    await runner._sync_messages_and_touch()
    response = await p.get()
    assert 'context_usage_snapshot' not in response
    return response['context_usage']


def test_real_main_request_tool_round_reanchor_and_reload(path):
    async def go():
        p = path
        first = p.runner()
        a = await complete(p, first)
        assert a['window']['tokens'] == 500000  # never 475K compression threshold
        assert a['basis'] == 'input_usage_plus_estimate'
        assert a['last_input']['tokens'] == 134000
        assert 0 < a['estimated_added_tokens'] < 500
        assert a['current_tokens'] == 134000 + a['estimated_added_tokens']
        assert a['current_tokens'] < 139000  # whole output/hidden reasoning usage is not added
        first.session.append({'role': 'tool', 'tool_call_id': 'call1', 'name': 'fixture_tool', 'content': 'fixture result ' * 100})
        await first._sync_messages_and_touch()
        b = (await p.get())['context_usage']
        assert b['estimated_added_tokens'] > a['estimated_added_tokens']
        assert b['estimated_added_tokens'] < 5000
        restored = p.runner(request='req-restored')
        p.behavior.update(input=136000, tools=False)
        c = await complete(p, restored)
        assert c['basis'] == 'input_usage_plus_estimate'
        assert c['last_input']['request_id'] == 'req-restored'
        assert c['last_input']['tokens'] == 136000
        assert c['estimated_added_tokens'] < b['estimated_added_tokens']
        assert c['current_tokens'] == 136000 + c['estimated_added_tokens']
        assert 'not returned to SIWC' not in json.dumps(p.wire[-1])
        numeric = p.db.load_meta(p.cid, owner_id=p.uid)[cu.SNAPSHOT_KEY]
        assert not any(s in json.dumps(numeric) for s in ('fixture-secret', 'fixture result', 'fixture question', 'fixture system'))
        assert (await p.get())['context_usage']['current_tokens'] == c['current_tokens']
    asyncio.run(go())


@pytest.mark.parametrize('input_tokens,valid', [(None, False), (0, True)])
def test_missing_usage_differs_from_real_zero(path, input_tokens, valid):
    async def go():
        path.behavior.update(input=input_tokens, tools=False)
        value = await complete(path, path.runner())
        assert (value['basis'] == 'input_usage_plus_estimate') is valid
        assert (value['last_input'] is not None) is valid
        if valid:
            assert value['last_input']['tokens'] == 0
        else:
            assert value['basis'] == 'wire_estimate'
    asyncio.run(go())


def test_disconnect_stream_delta_not_persisted_or_mistaken_for_usage(path):
    async def go():
        path.behavior.update(terminal='disconnect', tools=False)
        r = path.runner()
        with pytest.raises(Exception, match='(?i)(disconnect|terminat|stream|流)'):
            await r.stream_llm()
        streamed = [e.payload['context_usage'] for e in path.frames if getattr(e, 'kind', '') == 'context_usage' and e.payload['context_usage']['streaming']]
        assert streamed == []  # The per-chunk publisher remains disabled.
        assert any(type(e).__name__ == 'TextDelta' for e in path.frames)
        await r._publish_context_usage(persist=True)
        value = (await path.get())['context_usage']
        assert value['last_input'] is None
        assert value['streaming'] is False
        assert isinstance(value['current_tokens'], int) and value['current_tokens'] >= 0
        assert len(path.db.load_messages(path.cid, owner_id=path.uid)) == 1
    asyncio.run(go())


def test_history_summary_revision_invalidates_anchor_and_reload_cannot_resurrect(path):
    async def go():
        r = path.runner()
        path.behavior.update(tools=False)
        before = await complete(path, r)
        r.session.append({'role': 'user', 'content': 'a new delivered input'})
        await r._sync_messages_and_touch()
        after = (await path.get())['context_usage']
        assert after['current_tokens'] > before['current_tokens']
        r.session.meta.update(active_context_summary_id='fixture-summary', history_revision_seq=1,
            context_summaries=[{'id': 'fixture-summary', 'covers_exclusive_end': 2, 'summary_text': 'a small summary'}])
        from agent.conversation_system.store import append_compaction_record_and_set_active
        assert append_compaction_record_and_set_active(redis.Redis(decode_responses=True), r.conv_key, record=r.session.meta['context_summaries'][0], prune_above_exclusive_end=2, new_active_id='fixture-summary')
        path.db.patch_meta(path.cid, {'history_revision_seq': 1}, owner_id=path.uid)
        r._context_backfill = False
        await r._publish_context_usage(persist=True)
        compressed = (await path.get())['context_usage']
        assert compressed['basis'] == 'wire_estimate'
        assert compressed['reason'] == 'projection_changed'
        assert compressed['current_tokens'] < before['current_tokens']
        assert compressed['last_input']['tokens'] == 134000  # diagnostic only, not added
        assert (await path.get())['context_usage']['current_tokens'] == compressed['current_tokens']
    asyncio.run(go())


def test_scope_model_selection_copy_and_legacy_are_not_current_actual_usage(path):
    async def go():
        p = path
        await complete(p, p.runner())
        conversation = dict(p.db.load_meta(p.cid, owner_id=p.uid), messages=p.db.load_messages(p.cid, owner_id=p.uid))
        conversation['message_count'] = len(conversation['messages'])
        changed = cu.context_usage_for_api(conversation, user_id=p.uid, conversation_id=p.cid, selected_model_id='other/model')
        assert changed['model_id'] == p.model and changed['selected_model_id'] == 'other/model'
        assert changed['window']['tokens'] == 500000
        copied = cu.context_usage_for_api(conversation, user_id='test-other-owner', conversation_id='copied', selected_model_id='other/model')
        assert copied['basis'] == 'unknown' and copied['current_tokens'] is None
        assert copied['estimated_added_tokens'] is None
        legacy = copy.deepcopy(conversation)
        legacy.pop(cu.SNAPSHOT_KEY)
        value = cu.context_usage_for_api(legacy, user_id=p.uid, conversation_id=p.cid, selected_model_id=p.model)
        assert value['basis'] == 'unknown' and value['current_tokens'] is None
        assert value['last_input']['tokens'] == 134000
    asyncio.run(go())


def test_real_loop_entry_persists_projection_before_database_refresh(path, monkeypatch):
    import subsystems.tts_system.audio_broker as audio
    async def go():
        p = path
        r = p.runner()
        r._bind_request_facts = lambda: None
        r._assemble_run_context = AsyncMock()
        r._prelude_frames = lambda: []
        r._tool_origin_device_id = lambda: ''
        r._run_model = lambda: p.model
        r.run.on_stop = lambda callback: None
        monkeypatch.setattr(audio, 'make_run_synthesizer', lambda *a, **k: None)
        monkeypatch.setattr(fr, 'llm_proxy_env_for_model', lambda m: nullcontext())
        await r.on_loop_start()
        try:
            fresh = r.session.meta['context_projection_snapshot']
            assert fresh['total_projection_tokens'] != 615180
            r._refresh_meta_from_database()
            assert r.session.meta['context_projection_snapshot'] == fresh
            assert p.db.load_meta(p.cid, owner_id=p.uid)['context_projection_snapshot'] == fresh
            assert (await p.get())['context_projection_l1']['total_projection_tokens'] == fresh['total_projection_tokens']
        finally:
            r._reset_step_contexts()
    asyncio.run(go())


def test_cancel_persists_only_actual_partial_and_retry_does_not_double_count(path):
    from flops_agent.engine.runtime import LLMStreamRetryPolicy
    async def go():
        p = path
        r = p.runner()
        p.behavior.update(tools=False)
        a = await complete(p, r)
        # Next step loses its stream: cancelled snapshot contains the actual partial
        # text, not the unreturned 5K output usage from a previous successful step.
        fresh = p.runner(request='req-cancel')
        p.behavior.update(terminal='disconnect')
        with pytest.raises(Exception):
            await fresh.stream_llm()
        fresh._persist_after_interrupt = fresh._sync_messages_and_touch
        await fresh.on_cancelled()
        cancelled = (await p.get())['context_usage']
        assert cancelled['current_tokens'] > a['current_tokens']
        assert cancelled['current_tokens'] < a['current_tokens'] + 500
        assert cancelled['streaming'] is False
        # Retry one failed partial attempt through the framework policy; no tools execute.
        p.rt.llm_stream_retry = LLMStreamRetryPolicy(max_attempts=2, backoffs=(0,), is_retriable=lambda _: True)
        retry = p.runner(request='req-retry')
        original = retry.on_llm_stream_retry
        async def retry_hook(*args):
            await original(*args)
            p.behavior.update(terminal='completed', input=140000)
        retry.on_llm_stream_retry = retry_hook
        value = await complete(p, retry)
        assert value['last_input']['tokens'] == 140000
        assert 0 < value['estimated_added_tokens'] < 100
        assert value['current_tokens'] == 140000 + value['estimated_added_tokens']
    asyncio.run(go())


def test_pending_queue_is_not_added_until_delivered_and_cross_owner_get_rejected(path):
    from agent.conversation_system.data import inbound
    import server
    async def go():
        p = path
        p.behavior.update(tools=False)
        r = p.runner()
        a = await complete(p, r)
        payload = {'content': 'queued fixture input ' * 20, 'metadata': {}}
        inbound.accept(p.uid, p.cid, 'client-queued', payload, 'fixture-hash', encrypted=False)
        assert inbound.pending(p.uid, p.cid)
        await r._publish_context_usage(persist=True)
        assert (await p.get())['context_usage']['current_tokens'] == a['current_tokens']
        r.session.append({'role': 'user', **payload})
        await r._sync_messages_and_touch()
        b = (await p.get())['context_usage']
        assert b['current_tokens'] > a['current_tokens']
        other = 'test-context-other'
        client = redis.Redis(decode_responses=True)
        client.set(f'user:{other}', json.dumps({'id': other}))
        client.set(f'access_token:{other}:fixture-context-other', 'fixture-device')
        client.set('access_token_lookup:fixture-context-other', other)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://test') as http:
            response = await http.get(f'/api/conversations/{p.cid}?mark_read=false', headers={'Authorization': 'Bearer fixture-context-other'})
        assert response.status_code in (403, 404)
    asyncio.run(go())


def test_wire_changed_system_tools_clipping_or_model_cannot_reuse_input():
    base = [{'role': 'system', 'content': 'original system'}, {'role': 'user', 'content': 'original history'}]
    observation = cu.observe_wire(base, [], model_id='model-a', run_id='run-a', request_id='request-a', step=1, meta={})
    anchor = cu.anchor_with_usage(observation, {'prompt_tokens': 134000})
    for wire, tools, model in [([{'role': 'user', 'content': 'clipped'}], [], 'model-a'),
                               ([{'role': 'system', 'content': 'new system'}, base[1]], [], 'model-a'),
                               (base, [{'function': {'name': 'new-tool'}}], 'model-a'),
                               (base, [], 'model-b')]:
        value = cu.build_snapshot(user_id='test-a', conversation_id='test-c', model_id=model, run_id='run-b', request_id='request-b', step=1, meta={}, messages=[], wire=wire, tools=tools, anchor=anchor)
        assert value['basis'] == 'wire_estimate'
        assert value['estimated_added_tokens'] is None
        assert value['current_tokens'] < 134000


def test_framework_tool_step_uses_product_persistence_and_next_model_request(path):
    from flops_agent.engine.interaction import StepPlan, ToolGate, Interaction
    async def go():
        p = path
        r = p.runner()
        r.plan_step = AsyncMock(return_value=StepPlan.call_llm())
        r.prepare_dispatch = AsyncMock(side_effect=lambda calls: calls)
        r.before_dispatch = r._sync_messages_and_touch
        r.record_dispatches = lambda: None
        r.settle_dispatches = lambda: None
        r.before_tool = AsyncMock(return_value=ToolGate.proceed())
        r.on_tool_executing = AsyncMock()
        r.after_execute = AsyncMock(return_value=Interaction.proceed())
        r.pending_step_input = AsyncMock(return_value=[])
        r.execute_tool = AsyncMock(return_value={'fixture': 'tool result ' * 20})
        r.after_tool = AsyncMock(side_effect=lambda call, result: result)
        # Actual run_step, build_tool_message, on_tool_result and on_step_end execute.
        assert await r.run_step()
        value = (await p.get())['context_usage']
        assert value['basis'] == 'input_usage_plus_estimate'
        assert value['last_input']['tokens'] == 134000
        assert value['estimated_added_tokens'] > 0
        assert r.execute_tool.await_count == 1
        observations=[e.payload['context_usage'] for e in p.frames if getattr(e,'kind','')=='context_usage']
        # End-of-stream correction is numeric; per-tool rebuilds are disabled.
        assert sum(item['streaming'] for item in observations) == 1
        assert observations[-1]['streaming'] is False
        p.behavior.update(tools=False, input=135000)
        r.step += 1
        assert await r.run_step()
        await r._sync_messages_and_touch()
        next_value = (await p.get())['context_usage']
        assert next_value['last_input']['step'] == 2
        assert next_value['last_input']['tokens'] == 135000
        assert r.execute_tool.await_count == 1
        assert any(item.get('type') == 'function_call_output' for item in p.wire[-1]['input'])
    asyncio.run(go())


@pytest.mark.parametrize('model,has_tools,returned', [('test-owner:siwc/gpt-6.1-sol', True, False),
    ('deepseek/deepseek-reasoner', True, True), ('zhipu-coding/glm-5', True, True), ('deepseek/deepseek-reasoner', False, False)])
def test_display_reasoning_is_counted_only_when_actual_wire_returns_it(model, has_tools, returned):
    tools = [{'type': 'function', 'function': {'name': 'fixture'}}] if has_tools else []
    rows = [{'role': 'user', 'content': 'question'}, {'role': 'assistant', 'content': 'answer', 'reasoning_content': 'reasoning fixture ' * 20}]
    wire = cu.project_display_wire({}, rows, model_id=model, system='system', tools=tools, primary_tokens=2, tools_tokens=10)
    assert ('reasoning fixture' in json.dumps(wire)) is returned


def test_foreign_owner_never_reads_live_window_catalog(monkeypatch):
    seen = []
    monkeypatch.setattr(cu, 'model_context_window_info', lambda model: seen.append(model) or {'tokens':500000})
    conv = {'messages': [{'role':'assistant','metadata':{'llm':{'model':'test-other:siwc/gpt-6.1-sol','prompt_tokens':134000}}}]}
    data = cu.context_usage_for_api(conv, user_id='test-self', conversation_id='copied', selected_model_id='test-self:siwc/gpt-6.1-sol')
    assert seen == []
    assert data['current_tokens'] is None and data['window']['source'] == 'default'


def test_legacy_ownerless_model_keeps_shared_resolver_fallback(monkeypatch):
    from agent.llm_system.context_window import model_context_window_info
    mid = 'siwc/gpt-6.1-sol'
    expected = model_context_window_info(mid)
    assert expected['is_fallback'] is True
    calls = []
    def resolve(model):
        calls.append(model)
        return expected
    monkeypatch.setattr(cu, 'model_context_window_info', resolve)
    data = cu.context_usage_for_api({'messages': []}, user_id='test-self', conversation_id='legacy', selected_model_id=mid)
    assert calls == [mid]  # no other account is added or read
    assert data['window'] == expected
    assert data['current_tokens'] is None


def test_final_wire_transform_never_falls_back_to_untrimmed_current_count(path, monkeypatch):
    async def go():
        p=path
        p.behavior.update(tools=False)
        r=p.runner()
        # Exercise the real final-wire guard; the fixture records a transform
        # without changing budgets or sending a large/provider request.
        r._context_hard_drain_failed=True
        monkeypatch.setattr(fr,'emergency_trim_wire_messages',lambda wire:(wire,1))
        value=await complete(p,r)
        assert value['basis']=='unknown' and value['current_tokens'] is None
        assert value['reason']=='final_wire_unavailable'
        assert value['last_input']['tokens']==134000
        restored=p.runner(request='req-after-transform')
        await restored._publish_context_usage(persist=True)
        assert (await p.get())['context_usage']['current_tokens'] is None
        p.behavior.update(input=136000)
        clean=await complete(p,restored)
        assert clean['basis']=='input_usage_plus_estimate'
        assert clean['current_tokens']==136000+clean['estimated_added_tokens']
    asyncio.run(go())


def test_embedded_image_requires_final_wire_observation_without_fetch():
    assert cu.contains_embedded_image([{'content':[{'type':'image_url','image_url':{'url':'data:image/png;base64,fixture'}}]}])
    assert not cu.contains_embedded_image([{'content':[{'type':'image_url','image_url':{'url':'https://fixture.invalid/image.png'}}]}])


def test_failed_transformed_request_keeps_unknown_across_reload(path, monkeypatch):
    async def go():
        p=path
        p.behavior.update(tools=False)
        await complete(p,p.runner())
        p.behavior['terminal']='disconnect'
        failed=p.runner(request='req-transform-disconnect')
        failed._context_hard_drain_failed=True
        monkeypatch.setattr(fr,'emergency_trim_wire_messages',lambda wire:(wire,1))
        with pytest.raises(Exception):
            await failed.stream_llm()
        failed._persist_after_interrupt=failed._sync_messages_and_touch
        await failed.on_cancelled()
        assert (await p.get())['context_usage']['current_tokens'] is None
        restored=p.runner(request='req-restored-disconnect')
        await restored._publish_context_usage(persist=True)
        value=(await p.get())['context_usage']
        assert value['current_tokens'] is None
        assert value['last_input']['tokens']==134000
    asyncio.run(go())


def test_error_finalization_cannot_certify_unsaved_messages(path):
    async def go():
        p=path
        p.behavior.update(tools=False)
        r=p.runner()
        await complete(p,r)
        r.session.append({'role':'assistant','content':'uncommitted fixture output'})
        await r._publish_context_usage(persist=True)
        frames=[e.payload['context_usage'] for e in p.frames if getattr(e,'kind','')=='context_usage']
        assert frames[-1]['current_tokens'] is None and frames[-1]['reason']=='history_changed'
        assert (await p.get())['context_usage']['current_tokens'] is None
        assert len(p.db.load_messages(p.cid,owner_id=p.uid))==2
    asyncio.run(go())
