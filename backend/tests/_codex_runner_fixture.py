"""Existing isolated runner fixture, extracted without context-usage UI dependencies."""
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
