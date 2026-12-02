"""Synthetic authenticated TCP input through durable storage, run context and real tool HTTP."""
import asyncio
from functools import partial
import json
from pathlib import Path
import socket
import sys
import threading
import time
from unittest.mock import AsyncMock
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException, Request
import httpx
import pytest
import redis
import uvicorn

from flops_agent import Run, Runtime, ToolCall, ToolFunction, ToolRegistry
from agent.conversation_system import durable_input
from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
from agent.conversation_system.data import conversation, inbound
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_runner import FlopsRunner
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.request_intent import parse_chat_request
from agent.conversation_system.store import drain_pending_task_events
from agent.conversation_system.task_events import render_task_events_as_messages
from agent.conversation_system.task_origin import background_origin, task_origin
from agent.tools.flowdoc.tools import TOOL_DOC_DELETE, doc_delete_handler
from infra.device_attribution import DeviceAttributionMiddleware, current_origin_device_id


@pytest.fixture
def wire(request, monkeypatch, tmp_path):
    import server
    from agent.conversation_system import flops_runner
    monkeypatch.setattr(flops_runner, 'get_conversation_model', lambda *args, **kwargs: 'isolated-model')
    owner = 'test-origin-' + uuid.uuid4().hex
    conversation_id = uuid.uuid4().hex
    conversation.save_conversation({'id': conversation_id, 'user_id': owner, 'title': 'attribution test'})
    cache = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True)
    cache.set(f'conversation:{owner}:{conversation_id}', json.dumps({
        'id': conversation_id, 'user_id': owner, 'encrypted': False,
    }))
    store = ChatV2RunStore(cache)
    runtime = Runtime(database=FlopsDatabase(cache), run_store=store, registry=ToolRegistry())
    monkeypatch.setattr(server, 'redis_client_user', cache)
    monkeypatch.setattr(server, 'runtime', runtime)
    monkeypatch.setattr(server, '_chatv2_store', store)
    monkeypatch.setattr(server, '_spawn_send_queue_drain_run', AsyncMock())
    app = FastAPI()
    audit = tmp_path / 'wire.jsonl'
    app.add_middleware(DeviceAttributionMiddleware, audit_path=str(audit))

    def authenticate(authorization: str = Header('')):
        if authorization != 'Bearer isolated-test-only':
            raise HTTPException(401)
        return owner

    route = next(route for route in server.app.routes if getattr(route, 'name', '') == 'chat_stream')
    app.add_api_route(route.path, route.endpoint, methods=list(route.methods))
    app.dependency_overrides[server.get_current_user_id] = authenticate
    records = []

    @app.delete('/api/tree/item/{item_id}')
    async def record_delete(item_id: str, request: Request, user: str = Depends(authenticate)):
        records.append({'item': item_id, 'source': request.headers.get('X-Flops-Device-Id'), 'user': user})
        return {'ok': True}

    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(128)
    base = f'http://127.0.0.1:{listener.getsockname()[1]}'
    probe = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
    thread = threading.Thread(target=probe.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not probe.started and time.monotonic() < deadline:
        time.sleep(.01)
    assert probe.started
    runtime.registry.register_tool('/tools/flowdoc', 'doc_delete', TOOL_DOC_DELETE,
                                   partial(doc_delete_handler, base_url=base,
                                           auth_header='Bearer isolated-test-only'))
    try:
        yield owner, conversation_id, cache, store, runtime, base, records, audit
    finally:
        probe.should_exit = True
        thread.join(timeout=10)
        listener.close()
        assert not thread.is_alive()


def make_runner(runtime, store, session, body, run_id=None):
    run_id = run_id or uuid.uuid4().hex
    store.create_run(run_id, session.owner_id, session.session_id)
    run = Run(run_id, session_id=session.session_id, owner_id=session.owner_id, store=store)
    runner = FlopsRunner(runtime=runtime, session=session, query=None, run=run)
    runner.context = parse_chat_request(body, device_header=None)
    runner._bind_request_facts()
    runner.tool_domains_current = ['/tools', '/tools/flowdoc']
    return runner


async def delete(runner, item):
    call = ToolCall(id='call-' + item, function=ToolFunction(name='doc_delete', arguments={'item_ids': [item]}))
    result = await runner.execute_tool(call)
    assert result['success'], result
    assert current_origin_device_id() == ''


@pytest.mark.parametrize('source', ['dev_source_A', ''])
def test_real_input_completed_event_resume_and_http(wire, source, monkeypatch):
    import server
    owner, conversation_id, cache, store, runtime, base, records, audit = wire

    async def exercise():
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            unauthorized = await client.post(f'/api/conversations/{conversation_id}/chat_v2', json={'message': 'test'})
            assert unauthorized.status_code == 401
            response = await client.post(f'/api/conversations/{conversation_id}/chat_v2',
                headers={'Authorization': 'Bearer isolated-test-only', 'X-Flops-Device-Id': source},
                json={'message': 'isolated attribution input', 'client_msg_id': 'input-A', 'device_id': 'dev_target_B'})
            assert response.status_code == 200
            assert response.headers['X-Flops-Input-Id'] == 'input-A'
        accepted = inbound.next_input(owner, conversation_id)
        assert accepted['payload']['metadata']['origin_device_id'] == source
        session = FlopsSession(conversation_id, owner_id=owner)
        initial = make_runner(runtime, store, session, {'send_queue_trigger': True})
        session.messages.extend(durable_input.deliver(accepted, session=session, key=None, redis=cache,
                                                     run_id=initial.run.id))
        assert inbound.get(owner, conversation_id, 'input-A')['run_id'] == initial.run.id
        assert session.meta['active_device_id'] == 'dev_target_B'
        assert initial._tool_origin_device_id() == source
        assert store.get_origin_attribution(initial.run.id, owner, conversation_id)['device_id'] == source
        await delete(initial, 'new-run')
        saved = store.get_origin_attribution(initial.run.id, owner, conversation_id)
        assert saved['device_id'] == source
        store.mark_finished(initial.run.id)

        task = uuid.uuid4().hex
        assoc = {'session_id': 'isolated-child', 'spawner_conversation_id': conversation_id,
                 'track': 'notify', 'kind': 'codex', 'device_id': 'dev_target_B',
                 'origin_device_id': saved['device_id'], 'run_id': initial.run.id}
        server._subagent_cli_task_finished_push(owner, task, assoc,
                                               {'status': 'exited', 'exit_code': 0, 'origin_device_id': 'dev_wrong'})
        events = drain_pending_task_events(cache, owner, conversation_id)
        assert len(events) == 1
        assert events[0]['origin_attribution']['device_id'] == source
        event_messages = render_task_events_as_messages(events, arrival='trigger')
        runtime.database.append_messages(conversation_id, event_messages, owner_id=owner)
        restored = FlopsSession(conversation_id, owner_id=owner,
                                messages=runtime.database.load_messages(conversation_id, owner_id=owner))
        background = make_runner(runtime, store, restored, {'background_trigger': True})
        assert background._tool_origin_device_id() == source
        await delete(background, 'notification')
        restored.messages.append({'role': 'assistant', 'content': 'checkpoint'})
        resumed = make_runner(runtime, store, restored, {'internal_resume_run_id': background.run.id},
                              run_id=background.run.id)
        await delete(resumed, 'recovered-notification')
        source_resume = make_runner(runtime, store, session, {'internal_resume_run_id': initial.run.id},
                                    run_id=initial.run.id)
        await delete(source_resume, 'recovered-input')

        async def threaded_delete(item_ids):
            expected = current_origin_device_id()
            def in_thread():
                assert current_origin_device_id() == expected
                return asyncio.run(doc_delete_handler(item_ids, base_url=base,
                                                      auth_header='Bearer isolated-test-only'))
            return await asyncio.to_thread(in_thread)
        runtime.registry.register_tool('/tools/flowdoc', 'doc_delete', TOOL_DOC_DELETE, threaded_delete)
        await delete(resumed, 'threaded')
        assert [record['source'] for record in records] == [source or None] * 5
        with pytest.raises(ValueError, match='ownership'):
            store.get_origin_attribution(initial.run.id, 'other-user', conversation_id)
        assert current_origin_device_id() == ''

    asyncio.run(exercise())
    # The middleware writes the audit entry after sending the HTTP response.
    deadline = time.monotonic() + 5
    while True:
        audit_text = audit.read_text()
        audit_records = [json.loads(line) for line in audit_text.split('\n')[:-1]]
        writes = [entry for entry in audit_records if entry.get('method') == 'DELETE']
        remaining = deadline - time.monotonic()
        if len(writes) >= 5 or remaining <= 0:
            break
        time.sleep(min(.02, remaining))
    assert len(writes) == 5
    assert {entry['device'] for entry in writes} == {source or '-'}
    assert 'isolated-test-only' not in audit_text
    print('ATTRIBUTION_TCP', json.dumps(records), 'audit=', audit)


@pytest.mark.parametrize('reported,expected', [({'origin_device_id': 'dev_A'}, 'dev_A'),
                                            ({'device_id': 'dev_target_B'}, '')])
def test_legacy_task_uses_only_its_explicit_persisted_source(wire, reported, expected):
    import server
    owner, conversation_id, cache, *_ = wire
    assoc = {'spawner_conversation_id': conversation_id, 'track': 'notify'}
    server._subagent_cli_task_finished_push(owner, 'legacy-task', assoc, reported)
    messages = render_task_events_as_messages(drain_pending_task_events(cache, owner, conversation_id),
                                             arrival='trigger')
    assert background_origin(messages, owner, conversation_id) == expected


def test_native_completion_uses_exact_completed_run_not_latest(wire, monkeypatch):
    import server
    owner, parent, cache, store, *_ = wire
    child = uuid.uuid4().hex
    conversation.save_conversation({'id': child, 'user_id': owner, 'title': 'isolated child'})
    cache.set(f'conversation:{owner}:{child}', json.dumps({
        'subagent_spawner_conversation_id': parent, 'subagent_kind': 'flops',
        'subagent_track': 'notify', 'encrypted': True,
    }))
    original, later = uuid.uuid4().hex, uuid.uuid4().hex
    for run_id, source in [(original, 'dev_A'), (later, 'dev_other')]:
        store.create_run(run_id, owner, child)
        store.save_origin_attribution(run_id, owner, child, source, 'input-' + run_id)
        store.mark_finished(run_id)
    monkeypatch.setattr(server, '_wake_spawner_for_subagent', AsyncMock())
    assert asyncio.run(server._flops_subagent_finalize(owner, child, original, 'done')) == parent
    messages = render_task_events_as_messages(drain_pending_task_events(cache, owner, parent), arrival='trigger')
    assert background_origin(messages, owner, parent) == 'dev_A'


def test_owned_notifications_never_guess_from_history_or_target():
    user, conversation_id, task = 'isolated-user', 'isolated-conversation', 'task-A'
    event = {'task_id': task, 'origin_attribution': task_origin(user, conversation_id, task, 'dev_A')}
    messages = render_task_events_as_messages([event], arrival='trigger')
    historical = {'role': 'user', 'metadata': {'origin_device_id': 'dev_other', 'device_id': 'dev_target_B'}}
    assert background_origin([historical, *messages], user, conversation_id) == 'dev_A'
    assert background_origin(messages, 'different-user', conversation_id) == ''
    assert background_origin(messages, user, 'different-conversation') == ''
    assert background_origin([*messages, {'role': 'assistant'}], user, conversation_id) == ''
    unknown = render_task_events_as_messages([{'task_id': 'old', 'device_id': 'dev_target_B'}], arrival='trigger')
    assert background_origin([historical, *unknown], user, conversation_id) == ''
    assert background_origin([*messages, *unknown], user, conversation_id) == ''
    other = render_task_events_as_messages([{'task_id': 'task-B', 'origin_attribution':
        task_origin(user, conversation_id, 'task-B', 'dev_B')}], arrival='trigger')
    assert background_origin([*messages, *other], user, conversation_id) == ''
    event['task_id'] = 'different-task'
    assert background_origin(messages, user, conversation_id) == ''


def test_canonical_framework_product_context_imports():
    import flops_agent
    from agent.tools import chat_dispatch, registry
    from flops_agent.tools import dispatch_tool
    assert Path(flops_agent.__file__).resolve().is_relative_to(
        Path(__file__).resolve().parents[1] / 'flops_agent' / 'src')
    assert chat_dispatch.dispatch_tool is registry.dispatch_tool is dispatch_tool
    assert issubclass(registry.ToolContext, flops_agent.ToolContext)
    assert 'backend.infra.device_attribution' not in sys.modules
    assert 'backend.agent.tools.chat_dispatch' not in sys.modules
