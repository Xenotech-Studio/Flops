"""Codex-specific receipt transaction and real server entry-point regressions."""
from __future__ import annotations
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'backend'))


@pytest.fixture
def product(monkeypatch):
    import server
    from redis import Redis
    from infra import redis_clients
    from agent.tools import executor_routing
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(server, 'redis_client_user', r)
    monkeypatch.setattr(redis_clients, 'redis_client_user', r)
    monkeypatch.setattr(executor_routing, 'redis_client_user', r)
    monkeypatch.setattr(server, '_chatv2_store', ChatV2RunStore(r))
    monkeypatch.setattr(server, '_wake_spawner_for_subagent', AsyncMock())
    monkeypatch.setattr(server, '_inbox_sse_notify_task_status', AsyncMock())
    return server, r, 'test-steering-'+uuid.uuid4().hex


def receipt(task='task-one', turn='turn-1', sequence=1, track='notify', terminal=False):
    return {'task_id': task, 'session_id': 'test-thread', 'turn_id': turn, 'turn_sequence': sequence,
        'codex_control': True, 'subagent_kind': 'codex', 'subagent_track': track, 'conversation_id': 'test-parent',
        'delivery': {'status': 'accepted'}, 'message_id': task+'-message', 'message_ids': [task+'-message'],
        'execution_status': 'completed' if terminal else 'running', 'ok': True, 'agent_ok': True,
        'type': 'task_finished' if terminal else 'task_started', 'result_text': 'observed appended instruction'}


def test_finish_before_started_and_old_turn_cannot_reap_new_turn(product):
    from agent.tools.subagent.data import record_codex_receipt
    server, r, user = product
    def save(data): return record_codex_receipt(r, user, 'test-device', 'test-parent', data)
    save(receipt(terminal=True))
    save(receipt())
    save(receipt('late-started-subscription'))
    assert not r.smembers(f'running_bg_tasks:{user}:test-parent')
    assert json.loads(r.get(f'subagent_session:{user}:test-thread'))['status'] == 'done'
    save(receipt('new-task', 'turn-2', 2))
    save(receipt(terminal=True))
    latest = json.loads(r.get(f'subagent_session:{user}:test-thread'))
    assert latest['turn_id'] == 'turn-2' and latest['status'] == 'running'
    assert r.smembers(f'running_bg_tasks:{user}:test-parent') == {'new-task'}


def test_notifications_per_turn_and_conversation_not_overwritten(product):
    from agent.tools.subagent.data import record_codex_receipt
    _, r, user = product
    for task in ('first', 'steer-one', 'steer-two'):
        for _ in range(2):
            record_codex_receipt(r, user, 'test-device', 'test-parent', receipt(task, terminal=True))
    record_codex_receipt(r, user, 'test-device', 'another-parent', receipt('other', terminal=True))
    record_codex_receipt(r, user, 'test-device', 'test-parent', receipt('later', 'turn-2', 2, terminal=True))
    record_codex_receipt(r, user, 'test-device', 'test-parent', receipt('silent', 'turn-3', 3, track='none', terminal=True))
    assert r.llen(f'pending_task_events:{user}:test-parent') == 2
    assert r.llen(f'pending_task_events:{user}:another-parent') == 1
    assert not r.smembers(f'subagent_session_tasks:{user}:test-thread')


def test_event_ack_after_commit_replay_retries_wake_without_duplicate(product, monkeypatch):
    server, r, user = product
    websocket = SimpleNamespace(send_json=AsyncMock())
    data = receipt(terminal=True)
    # Simulate failure after Redis commit, before completion ACK.
    server._wake_spawner_for_subagent.side_effect = RuntimeError('temporary wake failure')
    asyncio.run(server._receive_codex_task_event(websocket, user, 'test-device', dict(data)))
    websocket.send_json.assert_not_awaited()
    assert r.llen(f'pending_task_events:{user}:test-parent') == 1
    server._wake_spawner_for_subagent.side_effect = None
    asyncio.run(server._receive_codex_task_event(websocket, user, 'test-device', dict(data)))
    assert websocket.send_json.call_args.args[0]['event'] == 'finished'
    assert r.llen(f'pending_task_events:{user}:test-parent') == 1
    assert server._wake_spawner_for_subagent.await_count == 2


def test_storage_failure_never_acks(product, monkeypatch):
    from agent.tools.subagent import data
    server, _, user = product
    monkeypatch.setattr(data, 'record_codex_receipt', lambda *a, **k: (_ for _ in ()).throw(OSError('storage down')))
    websocket = SimpleNamespace(send_json=AsyncMock())
    asyncio.run(server._receive_codex_task_event(websocket, user, 'test-device', receipt(terminal=True)))
    websocket.send_json.assert_not_awaited()
    server._wake_spawner_for_subagent.assert_not_awaited()


def prepare_route(product, monkeypatch, *, modern=True, busy=False, kind='codex'):
    server, r, user = product
    from agent.tools.subagent.steering import CAPABILITY
    device, conv = 'test-device', 'test-parent'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    caps = [f'executor.{kind}.agent', 'executor.subagent.title.v1'] + ([CAPABILITY] if modern else [])
    executor = {'device_id': device, 'device_name': device, 'capabilities': caps}
    r.set(f'local_executor:{user}:{device}', json.dumps(executor))
    monkeypatch.setattr(server, '_list_online_local_executors', lambda _: [executor])
    monkeypatch.setattr(server, '_executor_online_state', lambda _: {'online': True})
    monkeypatch.setattr(server, '_resolve_executor_id', lambda *_: {'ok': True, 'device_id': device})
    monkeypatch.setattr(server, '_augment_local_result_with_executor', lambda *a: None)
    monkeypatch.setattr(server, '_record_executor_memory_success', lambda **k: None)
    monkeypatch.setattr(server, '_stash_spawner_keys_for_subagent', lambda *a, **k: None)
    if busy:
        r.set(f'subagent_session:{user}:test-thread', json.dumps({'task_id': 'old-task', 'status': 'running',
              'spawner_conversation_id': conv, 'kind': kind, 'codex_control': modern}))
        r.sadd(f'running_bg_tasks:{user}:{conv}', 'old-task')
    async def invoke(kind=kind, **changes):
        args = {'agent_type': kind, 'prompt': 'append', 'session_id': 'test-thread',
                'device_id': device, 'track': 'notify', 'message_id': 'stable-id', **changes}
        function_name = args.pop('_function_name', 'subagent_continue')
        if function_name == 'subagent_start':
            args.setdefault('title', 'Timeout contract test')
        return await server._execute_via_executor(None, function_name=function_name, arguments=args,
            tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv)
    return invoke


def test_tool_route_busy_codex_dispatches_native_and_keeps_notify_note(product, monkeypatch):
    invoke = prepare_route(product, monkeypatch, busy=True)
    server, _, _ = product
    dispatch = AsyncMock(return_value={**receipt('new-task'), 'background': True, 'note': '消息已送达。'})
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch)
    result = asyncio.run(invoke())
    assert result['delivery']['status'] == 'accepted'
    args = dispatch.call_args.kwargs['arguments']
    assert args['_codex_control_v1'] and args['message_id'] == 'stable-id'
    assert args['_legacy_exec_busy'] is False
    assert '任务完成后会主动通知' in result['note']


def test_tool_route_busy_agy_dispatches_single_owner_append(product, monkeypatch):
    from agent.tools.subagent.steering import AGY_CAPABILITY
    server, r, user = product
    device, conv = 'test-device', 'test-parent'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    executor = {'device_id': device, 'device_name': device,
                'capabilities': ['executor.agy.agent', 'executor.subagent.title.v1', AGY_CAPABILITY]}
    r.set(f'local_executor:{user}:{device}', json.dumps(executor))
    r.set(f'subagent_session:{user}:agy-thread', json.dumps({
        'task_id': 'old-task', 'status': 'running', 'spawner_conversation_id': conv,
        'kind': 'agy', 'agy_control': True,
    }))
    r.sadd(f'running_bg_tasks:{user}:{conv}', 'old-task')
    monkeypatch.setattr(server, '_list_online_local_executors', lambda _: [executor])
    monkeypatch.setattr(server, '_executor_online_state', lambda _: {'online': True})
    monkeypatch.setattr(server, '_resolve_executor_id', lambda *_: {'ok': True, 'device_id': device})
    monkeypatch.setattr(server, '_augment_local_result_with_executor', lambda *a: None)
    monkeypatch.setattr(server, '_record_executor_memory_success', lambda **k: None)
    monkeypatch.setattr(server, '_stash_spawner_keys_for_subagent', lambda *a, **k: None)
    dispatch = AsyncMock(return_value={
        'ok': True, 'success': True, 'agent_type': 'agy', 'task_id': 'append-task',
        'session_id': 'agy-thread', 'background': True,
        'delivery': {'status': 'accepted', 'method': 'session/prompt',
                     'transport': 'written', 'upstream_confirmation': 'unknown'},
        'execution_status': 'running',
    })
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch)
    result = asyncio.run(server._execute_via_executor(None, function_name='subagent_continue', arguments={
        'agent_type': 'agy', 'prompt': 'append', 'session_id': 'agy-thread', 'device_id': device,
        'track': 'notify', 'message_id': 'stable-agy-id',
    }, tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv))
    assert result['delivery']['status'] == 'accepted'
    args = dispatch.call_args.kwargs['arguments']
    assert args['_agy_acp_control_v1'] is True
    assert args['_legacy_exec_busy'] is False
    assert args['message_id'] == 'stable-agy-id'


def test_busy_agy_on_old_executor_is_not_delivered(product, monkeypatch):
    invoke = prepare_route(product, monkeypatch, modern=False, busy=True, kind='agy')
    server, _, _ = product
    dispatch = AsyncMock()
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch)
    result = asyncio.run(invoke())
    assert result['error_code'] == 'executor_upgrade_required'
    assert result['delivery']['status'] == 'not_delivered'
    dispatch.assert_not_awaited()


@pytest.mark.parametrize('kind,force,expected', [('codex', False, 'executor_upgrade_required'),
    ('codex', True, 'executor_upgrade_required'), ('claude', False, 'subagent_session_busy')])
def test_old_core_and_other_agents_keep_busy_semantics(product, monkeypatch, kind, force, expected):
    invoke = prepare_route(product, monkeypatch, modern=False, busy=True, kind=kind)
    server, _, _ = product
    dispatch = AsyncMock()
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch)
    result = asyncio.run(invoke(force=force))
    assert result['error_code'] == expected
    dispatch.assert_not_awaited()


def test_offline_executor_never_dispatches(product, monkeypatch):
    invoke = prepare_route(product, monkeypatch)
    server, r, user = product
    r.delete(f'local_executor:{user}:test-device')
    dispatch = AsyncMock()
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch)
    result = asyncio.run(invoke())
    assert result['error_code'] == 'executor_offline'
    dispatch.assert_not_awaited()


@pytest.mark.parametrize('function_name,busy', [
    ('subagent_start', False), ('subagent_continue', False), ('subagent_continue', True),
])
@pytest.mark.parametrize('options,expected_total,expected_idle', [
    ({}, 0, 3600),
    ({'timeout_seconds': None, 'stream_idle_timeout_seconds': None}, 0, 3600),
    ({'timeout_seconds': '', 'stream_idle_timeout_seconds': ''}, 0, 86400),
    ({'timeout_seconds': 0, 'stream_idle_timeout_seconds': 180}, 0, 180),
    ({'timeout_seconds': 120, 'stream_idle_timeout_seconds': 180}, 120, 180),
    ({'timeout_seconds': -1}, None, None),
    ({'timeout_seconds': float('nan')}, None, None),
    ({'stream_idle_timeout_seconds': -1}, None, None),
])
def test_optional_timeout_route_to_native_delivery(product, monkeypatch, tmp_path,
        function_name, busy, options, expected_total, expected_idle):
    monkeypatch.setenv("FLOPS_SUBAGENT_TITLE_DIR", str(tmp_path / "titles"))
    import importlib.util
    sys.path.insert(0, str(ROOT/'FlopsDesktop'))
    spec = importlib.util.spec_from_file_location('timeout_executor_fakes',
        ROOT/'FlopsDesktop/python_core/tests/test_codex_steering.py')
    fakes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fakes)
    manager = fakes.CodexSessions('fake', fakes.Registry(), tmp_path/'controller',
        factory=fakes.FakeRPC, probe=lambda _: {})
    invoke = prepare_route(product, monkeypatch, busy=busy)
    server, _, user = product
    context = {'user_id': user, 'conversation_id': 'test-parent', 'device_id': 'test-device'}
    if busy:
        manager.run({'prompt': 'isolated seed', 'background': True, 'resume_session_id': 'test-thread'}, context,
            task_id='seed', cwd=str(tmp_path))
    async def dispatch(**kwargs):
        result = manager.run(kwargs['arguments'], context, task_id='timeout-route-test', cwd=str(tmp_path))
        return result
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch)
    try:
        result = asyncio.run(invoke(_function_name=function_name, **options))
        if expected_total is None:
            assert result['error_code'] == 'invalid_timeout'
            assert result['delivery']['status'] == 'not_delivered'
        else:
            assert result['delivery']['status'] == 'accepted'
            assert result['delivery']['native_item_id']
            assert result['delivery']['method'] == ('turn/steer' if busy else 'turn/start')
            sub = manager.owners[result['session_id']].subscribers['timeout-route-test']
            assert sub['payload']['timeout_seconds'] == expected_total
            assert sub['payload']['stream_idle_timeout_seconds'] == expected_idle
    finally:
        for owner in manager.owners.values():
            if owner.rpc.active:
                owner.rpc.finish()
        manager.close_idle()
