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
    from agent.tools.subagent.steering import CAPABILITY, CLAUDE_CAPABILITY
    device, conv = 'test-device', 'test-parent'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    caps = [f'executor.{kind}.agent', 'executor.subagent.title.v1'] + ([CLAUDE_CAPABILITY if kind == 'claude' else CAPABILITY] if modern else [])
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
              'spawner_conversation_id': conv, 'kind': kind, f'{kind}_control': modern}))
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


@pytest.mark.parametrize("modern", [True, False])
def test_claude_busy_route_respects_capability_even_with_force(product, monkeypatch, modern):
    invoke = prepare_route(product, monkeypatch, busy=True, kind="claude", modern=modern)
    server, _, _ = product
    dispatch = AsyncMock(return_value={
        **receipt("append-task", "claude-queued-uuid"), "codex_control": False,
        "claude_control": True, "delivery": {"status": "queued"}, "background": True,
    })
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", dispatch)
    result = asyncio.run(invoke(force=True))
    if modern:
        args = dispatch.call_args.kwargs["arguments"]
        assert args["_claude_control_v1"] and args["message_id"] == "stable-id"
        assert args["_legacy_exec_busy"] is False
        assert result["delivery"]["status"] == "queued"
    else:
        dispatch.assert_not_awaited()
        assert result["error_code"] == "subagent_session_busy"


def test_claude_late_queued_and_unknown_receipts_preserve_confirmed_turn(product):
    from agent.tools.subagent.data import record_codex_receipt
    _, r, user = product

    def save(task, turn, delivery, *, terminal=False):
        data = receipt(task, turn, terminal=terminal)
        data.pop("codex_control")
        data.update(claude_control=True, delivery={"status": delivery}, background=True)
        if delivery == "unknown":
            data.update(execution_status="failed", agent_ok=False)
        return record_codex_receipt(r, user, "test-device", "test-parent", data)

    save("confirmed", "native-turn", "accepted")
    save("confirmed", "queued-confirmed", "queued")
    save("uncertain", "queued-uncertain", "queued")
    save("uncertain", "queued-uncertain", "unknown", terminal=True)
    save("uncertain", "queued-uncertain", "queued")
    latest = json.loads(r.get(f"subagent_session:{user}:test-thread"))
    assert latest["turn_id"] == "native-turn" and latest["delivery"]["status"] == "accepted"
    assert r.smembers(f"running_bg_tasks:{user}:test-parent") == {"confirmed"}


def test_claude_dispatch_disconnect_keeps_message_identity(product, monkeypatch):
    invoke = prepare_route(product, monkeypatch, kind="claude")
    server, _, _ = product
    dispatch = AsyncMock(return_value={"ok": False, "error": "executor disconnected"})
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", dispatch)
    result = asyncio.run(invoke())
    assert result["message_id"] == "stable-id"
    assert result["delivery"]["status"] == "unknown"


def test_claude_native_turn_replaces_same_sequence_provisional_failure(product):
    from agent.tools.subagent.data import record_codex_receipt
    _, r, user = product

    def save(task, turn, delivery, *, outcome="running"):
        data = receipt(task, turn, terminal=outcome != "running")
        data.pop("codex_control")
        data.update(claude_control=True, delivery={"status": delivery}, background=True)
        if outcome == "failed":
            data.update(execution_status="failed", agent_ok=False,
                        terminal_error={"code": "previous_error"}, result_text="previous output",
                        model_discovery={"available": []}, pending_question={"question": "previous"})
        elif outcome == "completed":
            data.update(result_text="new output")
        return record_codex_receipt(r, user, "test-device", "test-parent", data)

    def session():
        return json.loads(r.get(f"subagent_session:{user}:test-thread"))

    save("first", "claude-queued-first", "queued")
    save("first", "claude-queued-first", "unknown", outcome="failed")
    assert session()["terminal_error"] == {"code": "previous_error"}
    assert session()["result_summary"] == "previous output"

    save("next", "claude-turn-next", "accepted")
    save("first", "claude-queued-first", "unknown", outcome="failed")
    latest = session()
    assert latest["turn_id"] == "claude-turn-next"
    assert latest["status"] == "running"
    stale_fields = {"terminal_error", "result_summary", "model_discovery", "pending_question", "completion_status"}
    assert not stale_fields & latest.keys()
    assert r.smembers(f"running_bg_tasks:{user}:test-parent") == {"next"}

    # Simulate a running row written by an older worker before this fix.
    latest.update(terminal_error={"code": "previous_error"}, model_discovery={"available": []})
    r.set(f"subagent_session:{user}:test-thread", json.dumps(latest), keepttl=True)
    save("next", "claude-turn-next", "accepted", outcome="completed")
    save("next", "claude-turn-next", "accepted")
    latest = session()
    assert latest["status"] == "done"
    assert latest["result_summary"] == "new output"
    assert not {"terminal_error", "model_discovery"} & latest.keys()
    thin = receipt("first", "claude-queued-first", terminal=True)
    thin.pop("codex_control")
    thin.pop("result_text")
    thin.update(claude_control=True, delivery={"status": "unknown"}, execution_status="failed", agent_ok=False)
    record_codex_receipt(r, user, "test-device", "test-parent", thin)
    first = json.loads(r.get(f"subagent_task:{user}:first"))
    assert first["result_summary"] == "previous output"
    assert first["terminal_error"] == {"code": "previous_error"}


def test_claude_accepted_ack_echoes_event_identity(product):
    server, _, user = product
    websocket = SimpleNamespace(send_json=AsyncMock())
    data = receipt("accepted-task", "claude-turn-one")
    data.update(claude_control=True, delivery={"status": "accepted"}, event_id="accepted")
    asyncio.run(server._receive_codex_task_event(websocket, user, "test-device", data))
    websocket.send_json.assert_awaited_once_with(
        {"type": "task_event_ack", "task_id": "accepted-task", "event": "started", "event_id": "accepted"},
    )


def test_claude_terminal_retry_preserves_failure_and_fills_missing_details(product):
    from agent.tools.subagent.data import record_codex_receipt
    _, r, user = product
    row = receipt("terminal-task", "claude-turn-one", terminal=True)
    row.pop("codex_control")
    row.update(claude_control=True, execution_status="failed", agent_ok=False,
               terminal_error={"code": "failed"}, result_text="original output")

    def save(data):
        return record_codex_receipt(r, user, "test-device", "test-parent", data)

    key = f"subagent_task:{user}:terminal-task"
    save(row)
    first = json.loads(r.get(key))
    save(row)
    assert json.loads(r.get(key)) == first
    thin = {k: v for k, v in row.items() if k not in ("terminal_error", "result_text")}
    save(thin)
    assert json.loads(r.get(key)) == first
    save({**thin, "model_discovery": {"available": ["model"]}})
    completed = json.loads(r.get(key))
    assert completed["terminal_error"] == {"code": "failed"}
    assert completed["result_summary"] == "original output"
    assert completed["model_discovery"] == {"available": ["model"]}
    save({**thin, "execution_status": "completed", "agent_ok": True, "result_text": "conflicting"})
    assert json.loads(r.get(key)) == completed
    latest = json.loads(r.get(f"subagent_session:{user}:test-thread"))
    assert latest["status"] == "failed"
    assert latest["result_summary"] == "original output"


def test_claude_terminal_retry_backfills_empty_summary_and_allows_native_confirmation(product):
    from agent.tools.subagent.data import record_codex_receipt
    _, r, user = product
    row = receipt("confirmed-late", "claude-queued-original", terminal=True)
    row.pop("codex_control")
    row.pop("result_text")
    row.update(claude_control=True, execution_status="failed", agent_ok=False,
               delivery={"status": "unknown"})

    def save(data):
        return record_codex_receipt(r, user, "test-device", "test-parent", data)

    key = f"subagent_task:{user}:confirmed-late"
    save(row)
    save({**row, "result_text": "late diagnostic", "terminal_error": {"code": "unknown"}})
    assert json.loads(r.get(key))["result_summary"] == "late diagnostic"

    save({**row, "turn_id": "claude-turn-confirmed", "execution_status": "completed",
          "agent_ok": True, "delivery": {"status": "accepted"}, "result_text": "native output"})
    save(row)
    completed = json.loads(r.get(key))
    assert completed["status"] == "done"
    assert completed["turn_id"] == "claude-turn-confirmed"
    assert completed["result_summary"] == "native output"
    assert "terminal_error" not in completed


@pytest.mark.parametrize("evidence", ["unknown", "transcript"])
@pytest.mark.parametrize("provisional_first", [True, False])
def test_claude_completion_notifies_only_for_native_outcomes(product, evidence, provisional_first):
    server, r, user = product
    websocket = SimpleNamespace(send_json=AsyncMock())
    native = receipt("append", "claude-turn-native", terminal=True)
    native.pop("codex_control")
    native.update(claude_control=True, delivery={"status": "accepted"})
    uncertain_delivery = ({"status": "unknown"} if evidence == "unknown" else
                          {"status": "accepted", "confirmed_by": "transcript"})
    provisional = {**native, "turn_id": "claude-queued-append", "execution_status": "failed",
                   "agent_ok": False, "delivery": uncertain_delivery}

    def receive(data):
        asyncio.run(server._receive_codex_task_event(websocket, user, "test-device", dict(data)))

    key = f"pending_task_events:{user}:test-parent"
    if provisional_first:
        receive(provisional)
        receive(provisional)
        assert r.llen(key) == 0
        server._wake_spawner_for_subagent.assert_not_awaited()
        assert json.loads(r.get(f"subagent_task:{user}:append"))["delivery"] == uncertain_delivery

    receive(native)
    receive(provisional)
    receive(native)
    receive({**native, "task_id": "another-subscription"})
    completed = json.loads(r.get(f"subagent_task:{user}:append"))
    assert completed["status"] == "done"
    assert completed["turn_id"] == "claude-turn-native"
    assert server._wake_spawner_for_subagent.await_count == 3

    real_failure = {**native, "task_id": "next", "turn_id": "claude-turn-next", "turn_sequence": 2,
                    "execution_status": "failed", "agent_ok": False}
    receive(real_failure)
    receive(real_failure)
    assert [(item["turn_id"], item["status"]) for item in map(json.loads, r.lrange(key, 0, -1))] == [
        ("claude-turn-native", "done"), ("claude-turn-next", "failed"),
    ]
    assert all(call.args[0]["event"] == "finished" for call in websocket.send_json.await_args_list)
    assert websocket.send_json.await_count == (8 if provisional_first else 6)


def test_claude_card_receipts_use_durable_task_not_shared_turn(product, monkeypatch):
    server, r, user = product
    from agent.tools.subagent.data import record_codex_receipt

    rpc = AsyncMock(side_effect=AssertionError('receipt query must not contact executor'))
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', rpc)
    websocket = SimpleNamespace(send_json=AsyncMock())
    device, conversation = 'test-device', 'test-parent'

    def event(task, delivery='accepted', execution='running', turn='real-turn'):
        return {
            **receipt(task, turn, track='none', terminal=execution != 'running'),
            'codex_control': False, 'claude_control': True,
            'delivery': {'status': delivery, **({'mode': 'injected' if task == 'steer' else 'turn_start'}
                                               if delivery == 'accepted' else {})},
            'execution_status': execution,
        }

    def read(task, owner=user, executor=device):
        return asyncio.run(server.get_local_executor_bg_task_detail(
            executor, task, tail_bytes=-1, user_id=owner,
        ))['receipt']

    def receive(data):
        asyncio.run(server._receive_codex_task_event(websocket, user, device, data))
        assert server._inbox_sse_notify_task_status.call_args.kwargs['task_id'] == data['task_id']

    for task in ('first', 'steer'):
        pending = event(task, 'queued', turn=f'claude-queued-{task}')
        pending['delivery']['submission_mode'] = 'idle' if task == 'first' else 'busy'
        record_codex_receipt(r, user, device, conversation, pending)
        assert read(task)['delivery'] == pending['delivery']
    receive(event('steer', 'unknown', 'failed', 'claude-queued-steer'))
    assert read('steer')['delivery']['status'] == 'unknown'
    receive(event('steer'))
    assert read('steer')['delivery']['status'] == 'accepted'
    assert read('first')['delivery']['status'] == 'queued'
    receive(event('first', execution='completed'))
    assert read('first')['execution_status'] == 'completed'
    receive(event('first'))  # started delivered after finished
    receive(event('steer', 'unknown', 'failed', 'claude-queued-steer'))
    assert read('first')['execution_status'] == 'completed'
    assert read('steer')['execution_status'] == 'running'
    receive(event('steer', execution='completed'))
    assert read('steer') == {
        'task_id': 'steer', 'conversation_id': conversation,
        'delivery': {'status': 'accepted', 'mode': 'injected'},
        'execution_status': 'completed', 'status': 'done',
    }
    assert read('steer', owner=user+'-other') is None
    assert read('steer', executor='another-device') is None
    assert read('missing') is None
    rpc.assert_not_awaited()


@pytest.mark.parametrize('old_finish_payload', [
    # New executor: explicit superseded completion
    {
        'status': 'exited', 'exit_code': 0, 'agent_ok': True, 'agy_control': True,
        'execution_status': 'superseded', 'superseded': True, 'turn_sequence': 1,
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': 'agy-append-sid',
        'result_text': '',
    },
    # Old executor: false agy_delivery_unknown failure without superseded/turn_sequence fields
    {
        'status': 'exited', 'exit_code': 1, 'agent_ok': False,
        'execution_status': 'unknown',
        'terminal_error': {'code': 'agy_delivery_unknown', 'source': 'agy_acp', 'message': 'unknown'},
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': 'agy-append-sid',
        'result_text': '',
    },
])
def test_agy_consecutive_append_old_finish_preserves_running_new_task(product, monkeypatch, old_finish_payload):
    from agent.tools.subagent.steering import AGY_CAPABILITY
    server, r, user = product
    device, conv, sid = 'test-device', 'test-parent', 'agy-append-sid'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    executor = {'device_id': device, 'device_name': device,
                'capabilities': ['executor.agy.agent', 'executor.subagent.title.v1', AGY_CAPABILITY]}
    r.set(f'local_executor:{user}:{device}', json.dumps(executor))
    monkeypatch.setattr(server, '_list_online_local_executors', lambda _: [executor])
    monkeypatch.setattr(server, '_executor_online_state', lambda _: {'online': True})
    monkeypatch.setattr(server, '_resolve_executor_id', lambda *_: {'ok': True, 'device_id': device})
    monkeypatch.setattr(server, '_augment_local_result_with_executor', lambda *a: None)
    monkeypatch.setattr(server, '_record_executor_memory_success', lambda **k: None)
    monkeypatch.setattr(server, '_stash_spawner_keys_for_subagent', lambda *a, **k: None)

    # 1) Start task-1 on AGY session.
    dispatch1 = AsyncMock(return_value={
        'ok': True, 'success': True, 'agent_type': 'agy', 'agy_control': True,
        'task_id': 'agy-t1', 'session_id': sid, 'turn_sequence': 1, 'background': True,
        'delivery': {'status': 'accepted', 'method': 'session/prompt', 'submission_mode': 'idle',
                     'transport': 'written', 'upstream_confirmation': 'unknown'},
        'execution_status': 'running',
    })
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch1)
    r.sadd(f'running_bg_tasks:{user}:{conv}', 'agy-t1')
    r.sadd(f'running_bg_tasks_by_device:{user}:{device}', f'{conv}|agy-t1')
    asyncio.run(server._execute_via_executor(None, function_name='subagent_start', arguments={
        'agent_type': 'agy', 'title': 'AGY append test', 'prompt': 'first', 'device_id': device, 'track': 'notify',
    }, tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv))

    # 2) Consecutive append task-2 while task-1 is still running.
    dispatch2 = AsyncMock(return_value={
        'ok': True, 'success': True, 'agent_type': 'agy', 'agy_control': True,
        'task_id': 'agy-t2', 'session_id': sid, 'turn_sequence': 2, 'background': True,
        'delivery': {'status': 'accepted', 'method': 'session/prompt', 'submission_mode': 'busy',
                     'transport': 'written', 'upstream_confirmation': 'unknown'},
        'execution_status': 'running',
    })
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch2)
    r.sadd(f'running_bg_tasks:{user}:{conv}', 'agy-t2')
    r.sadd(f'running_bg_tasks_by_device:{user}:{device}', f'{conv}|agy-t2')
    asyncio.run(server._execute_via_executor(None, function_name='subagent_continue', arguments={
        'agent_type': 'agy', 'prompt': 'append', 'session_id': sid, 'device_id': device, 'track': 'notify',
    }, tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv))

    assert r.smembers(f'running_bg_tasks:{user}:{conv}') == {'agy-t2'}
    assert r.smembers(f'running_bg_tasks_by_device:{user}:{device}') == {f'{conv}|agy-t2'}
    assert r.get(f'subagent_task:{user}:agy-t2') is not None

    # 3) Old task-1 finishes (either superseded or legacy agy_delivery_unknown):
    #    MUST NOT mark session failed, MUST NOT reap running task-2, MUST NOT wake spawner.
    assoc1 = {'kind': 'agy', 'track': 'notify', 'session_id': sid,
              'spawner_conversation_id': conv, 'device_id': device}
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'agy-t1', assoc1, dict(old_finish_payload)))
    sess_mid = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess_mid['status'] == 'running'
    assert sess_mid['task_id'] == 'agy-t2'
    assert not sess_mid.get('terminal_error')
    assert r.smembers(f'running_bg_tasks:{user}:{conv}') == {'agy-t2'}
    assert r.smembers(f'running_bg_tasks_by_device:{user}:{device}') == {f'{conv}|agy-t2'}
    assert r.get(f'subagent_task:{user}:agy-t2') is not None
    assert r.llen(f'pending_task_events:{user}:{conv}') == 0
    server._wake_spawner_for_subagent.assert_not_awaited()

    # 4) New task-2 completes with real reply (even with background_tools_pending=True):
    #    updates session to done, reaps running set, pushes one completion event, wakes spawner once.
    assoc2 = json.loads(r.get(f'subagent_task:{user}:agy-t2'))
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'agy-t2', assoc2, {
        'status': 'exited', 'exit_code': 0, 'agent_ok': True, 'agy_control': True,
        'execution_status': 'completed', 'turn_sequence': 2, 'background_tools_pending': True,
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid,
        'result_text': '最终真实答复',
    }))
    sess_done = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess_done['status'] == 'done'
    assert sess_done['task_id'] == 'agy-t2'
    assert sess_done['result_summary'] == '最终真实答复'
    assert sess_done['background_tools_pending'] is True
    assert not sess_done.get('terminal_error')
    assert r.smembers(f'running_bg_tasks:{user}:{conv}') == set()
    assert r.llen(f'pending_task_events:{user}:{conv}') == 1
    ev = json.loads(r.lindex(f'pending_task_events:{user}:{conv}', 0))
    assert ev['status'] == 'done'
    assert ev['agent_ok'] is True
    assert ev['summary'] == '最终真实答复'
    assert ev['background_tools_pending'] is True
    assert server._wake_spawner_for_subagent.await_count == 1

    # 5) Even a late out-of-order unknown finish for task-1 after task-2 completed must not clobber task-2.
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'agy-t1', assoc1, {
        'status': 'exited', 'exit_code': 1, 'agent_ok': False, 'execution_status': 'unknown',
        'terminal_error': {'code': 'agy_delivery_unknown', 'source': 'agy_acp', 'message': 'late'},
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid, 'result_text': '',
    }))
    sess_after = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess_after['status'] == 'done'
    assert sess_after['result_summary'] == '最终真实答复'
    assert r.llen(f'pending_task_events:{user}:{conv}') == 1
    assert server._wake_spawner_for_subagent.await_count == 1


def test_agy_stale_launch_result_cannot_clobber_or_reap_newer_task(product, monkeypatch):
    from agent.tools.subagent.steering import AGY_CAPABILITY
    server, r, user = product
    device, conv, sid = 'test-device', 'test-parent', 'agy-stale-launch-sid'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    executor = {'device_id': device, 'device_name': device,
                'capabilities': ['executor.agy.agent', 'executor.subagent.title.v1', AGY_CAPABILITY]}
    r.set(f'local_executor:{user}:{device}', json.dumps(executor))
    monkeypatch.setattr(server, '_list_online_local_executors', lambda _: [executor])
    monkeypatch.setattr(server, '_executor_online_state', lambda _: {'online': True})
    monkeypatch.setattr(server, '_resolve_executor_id', lambda *_: {'ok': True, 'device_id': device})
    monkeypatch.setattr(server, '_augment_local_result_with_executor', lambda *a: None)
    monkeypatch.setattr(server, '_record_executor_memory_success', lambda **k: None)
    monkeypatch.setattr(server, '_stash_spawner_keys_for_subagent', lambda *a, **k: None)

    # Newer task t2 (turn_sequence=2) is already running on the session.
    dispatch2 = AsyncMock(return_value={
        'ok': True, 'success': True, 'agent_type': 'agy', 'agy_control': True,
        'task_id': 'agy-t2', 'session_id': sid, 'turn_sequence': 2, 'background': True,
        'delivery': {'status': 'accepted', 'method': 'session/prompt', 'submission_mode': 'busy',
                     'transport': 'written', 'upstream_confirmation': 'unknown'},
        'execution_status': 'running',
    })
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch2)
    r.sadd(f'running_bg_tasks:{user}:{conv}', 'agy-t2')
    r.sadd(f'running_bg_tasks_by_device:{user}:{device}', f'{conv}|agy-t2')
    asyncio.run(server._execute_via_executor(None, function_name='subagent_continue', arguments={
        'agent_type': 'agy', 'prompt': 'second', 'session_id': sid, 'device_id': device, 'track': 'notify',
    }, tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv))

    # 1) Delayed async run_tool result for older t1 (turn_sequence=1) arrives late (e.g. outbox replay).
    dispatch1_delayed = AsyncMock(return_value={
        'ok': True, 'success': True, 'agent_type': 'agy', 'agy_control': True,
        'task_id': 'agy-t1', 'session_id': sid, 'turn_sequence': 1, 'background': True,
        'delivery': {'status': 'accepted', 'method': 'session/prompt', 'submission_mode': 'idle',
                     'transport': 'written', 'upstream_confirmation': 'unknown'},
        'execution_status': 'running',
    })
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch1_delayed)
    asyncio.run(server._execute_via_executor(None, function_name='subagent_continue', arguments={
        'agent_type': 'agy', 'prompt': 'stale first', 'session_id': sid, 'device_id': device, 'track': 'notify',
    }, tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv))

    # 2) Superseded sync run_tool result for older t0 arrives while t2 is still running.
    dispatch0_sync = AsyncMock(return_value={
        'ok': True, 'success': True, 'agent_type': 'agy', 'agy_control': True,
        'task_id': 'agy-t0', 'session_id': sid, 'turn_sequence': 1, 'background': False,
        'superseded': True, 'execution_status': 'superseded',
        'delivery': {'status': 'accepted', 'method': 'session/prompt', 'submission_mode': 'idle',
                     'transport': 'written', 'upstream_confirmation': 'unknown'},
    })
    monkeypatch.setattr(server, '_send_run_tool_and_wait_stream', dispatch0_sync)
    asyncio.run(server._execute_via_executor(None, function_name='subagent_start', arguments={
        'agent_type': 'agy', 'title': 'sync superseded', 'prompt': 'old sync', 'device_id': device, 'track': 'sync',
    }, tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv))

    # Neither stale launch return may overwrite running t2 or reap t2 from running_bg_tasks.
    sess = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess['status'] == 'running'
    assert sess['task_id'] == 'agy-t2'
    assert sess['turn_sequence'] == 2
    assert r.smembers(f'running_bg_tasks:{user}:{conv}') == {'agy-t2'}
    assert r.smembers(f'running_bg_tasks_by_device:{user}:{device}') == {f'{conv}|agy-t2'}
    assert r.get(f'subagent_task:{user}:agy-t2') is not None


def test_agy_restart_recovery_out_of_order_and_post_restart_round(product, monkeypatch):
    from agent.conversation_system.store import upsert_subagent_session
    server, r, user = product
    device, conv, sid = 'test-device', 'test-parent', 'agy-restart-sid'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    upsert_subagent_session(r, user, sid, {
        'kind': 'agy', 'track': 'notify', 'spawner_conversation_id': conv, 'device_id': device,
        'status': 'running', 'task_id': 'agy-t2', 'turn_sequence': 2, 'agy_control': True,
        'background_tools_pending': True,
    })

    # Core restarted while t1 (seq=1) and t2 (seq=2) were both pending; t2 arrives first, then t1.
    assoc2 = {'kind': 'agy', 'track': 'notify', 'session_id': sid,
              'spawner_conversation_id': conv, 'device_id': device, 'agy_control': True, 'turn_sequence': 2}
    assoc1 = {'kind': 'agy', 'track': 'notify', 'session_id': sid,
              'spawner_conversation_id': conv, 'device_id': device, 'agy_control': True, 'turn_sequence': 1}
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'agy-t2', assoc2, {
        'status': 'exited', 'exit_code': 1, 'agent_ok': False, 'agy_control': True,
        'execution_status': 'unknown', 'result_state': 'receipt_unknown', 'turn_sequence': 2,
        'terminal_error': {'code': 'agy_controller_restarted', 'source': 'agy_acp_recovery', 'message': 'restarted'},
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid, 'result_text': '',
    }))
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'agy-t1', assoc1, {
        'status': 'exited', 'exit_code': 1, 'agent_ok': False, 'agy_control': True,
        'execution_status': 'unknown', 'result_state': 'receipt_unknown', 'turn_sequence': 1,
        'terminal_error': {'code': 'agy_controller_restarted', 'source': 'agy_acp_recovery', 'message': 'restarted'},
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid, 'result_text': '',
    }))
    sess_failed = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess_failed['status'] == 'failed'
    assert sess_failed['task_id'] == 'agy-t2'
    assert sess_failed['turn_sequence'] == 2
    assert r.llen(f'pending_task_events:{user}:{conv}') == 1
    assert server._wake_spawner_for_subagent.await_count == 1

    # Round 3 after restart (monotonic turn_sequence=3) completes cleanly without background tools:
    # must NOT be dropped and must clear stale background_tools_pending and terminal_error.
    assoc3 = {'kind': 'agy', 'track': 'notify', 'session_id': sid,
              'spawner_conversation_id': conv, 'device_id': device, 'agy_control': True, 'turn_sequence': 3}
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'agy-t3', assoc3, {
        'status': 'exited', 'exit_code': 0, 'agent_ok': True, 'agy_control': True,
        'execution_status': 'completed', 'turn_sequence': 3,
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid, 'result_text': '重启后第3轮完成',
    }))
    sess_done = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess_done['status'] == 'done'
    assert sess_done['task_id'] == 'agy-t3'
    assert sess_done['turn_sequence'] == 3
    assert sess_done['result_summary'] == '重启后第3轮完成'
    assert sess_done['background_tools_pending'] is False
    assert not sess_done.get('terminal_error')
    assert r.llen(f'pending_task_events:{user}:{conv}') == 2
    assert server._wake_spawner_for_subagent.await_count == 2


def test_agy_fast_new_turn_failure_on_pre_sequence_session_and_inflight_supersede(product, monkeypatch):
    from agent.conversation_system.store import upsert_subagent_session
    server, r, user = product
    device, conv, sid = 'test-device', 'test-parent', 'agy-preseq-sid'
    r.set(f'conversation:{user}:{conv}', json.dumps({}))

    # 1) Pre-sequence completed session (no turn_sequence); new sequenced ACP turn fails fast before launch reply.
    upsert_subagent_session(r, user, sid, {
        'kind': 'agy', 'track': 'notify', 'spawner_conversation_id': conv, 'device_id': device,
        'status': 'done', 'task_id': 'legacy-t1', 'result_summary': 'old done',
    })
    assoc_new = {'kind': 'agy', 'track': 'notify', 'session_id': sid,
                 'spawner_conversation_id': conv, 'device_id': device, 'agy_control': True, 'turn_sequence': 1}
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'acp-t2', assoc_new, {
        'status': 'exited', 'exit_code': 1, 'agent_ok': False, 'agy_control': True,
        'execution_status': 'unknown', 'turn_sequence': 1,
        'terminal_error': {'code': 'agy_delivery_unknown', 'source': 'agy_acp', 'message': 'disconnect'},
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid, 'result_text': '',
    }))
    sess1 = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess1['status'] == 'failed'
    assert sess1['task_id'] == 'acp-t2'
    assert sess1['turn_sequence'] == 1
    assert r.llen(f'pending_task_events:{user}:{conv}') == 1
    assert server._wake_spawner_for_subagent.await_count == 1

    # 2) If a newer AGY continue updates session_rec DURING await _enrich_subagent_model_failure,
    #    the older finish must neither overwrite session_rec nor wake spawner.
    async def slow_enrich(result, *a, **k):
        upsert_subagent_session(r, user, sid, {
            'status': 'running', 'task_id': 'acp-t3', 'turn_sequence': 2, 'agy_control': True,
        })
        return result

    monkeypatch.setattr(server, '_enrich_subagent_model_failure', slow_enrich)
    asyncio.run(server._subagent_cli_task_finished_with_models(user, 'acp-t2', assoc_new, {
        'status': 'exited', 'exit_code': 1, 'agent_ok': False, 'agy_control': True,
        'execution_status': 'unknown', 'turn_sequence': 1,
        'terminal_error': {'code': 'agy_delivery_unknown', 'source': 'agy_acp', 'message': 'late'},
        'subagent_kind': 'agy', 'subagent_track': 'notify', 'session_id': sid, 'result_text': '',
    }))
    sess2 = json.loads(r.get(f'subagent_session:{user}:{sid}'))
    assert sess2['status'] == 'running'
    assert sess2['task_id'] == 'acp-t3'
    assert sess2['turn_sequence'] == 2
    assert r.llen(f'pending_task_events:{user}:{conv}') == 1
    assert server._wake_spawner_for_subagent.await_count == 1


_SERVER_REPLAY_PROCESS = """
import asyncio
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

sys.path.insert(0, str(Path.cwd() / 'backend'))
try:
    import config
except ModuleNotFoundError:
    config = sys.modules['config'] = ModuleType('config')
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(Path(os.environ['FLOPS_TEST_ROOT']) / 'transport-private.pem')
import server
from redis import Redis
from FlopsDesktop.python_core.executor.result_outbox import ResultOutbox, acknowledge_task_event

outbox = ResultOutbox(Path(sys.argv[1]))
user, phase = sys.argv[2:]
server.redis_client_user = Redis(db=7, decode_responses=True)

async def noop(*args, **kwargs):
    pass

async def lose_process_before_ack(*args, **kwargs):
    os._exit(79)

async def accept_ack(data):
    assert data['type'] == 'task_event_ack' and data['event'] == 'finished'
    assert acknowledge_task_event(outbox, data)

server._inbox_sse_notify_task_status = noop
server._wake_spawner_for_subagent = lose_process_before_ack if phase == 'crash' else noop
server._executor_event_can_wake = lambda *args: True
websocket = SimpleNamespace(send_json=accept_ack)
[(key, event)] = outbox.iter_pending()
assert key == 'task-one|finished'
asyncio.run(server._receive_codex_task_event(websocket, user, 'test-device', event))
assert phase == 'replay' and not outbox.iter_pending()
outbox.close()
"""


def test_codex_redis_commit_survives_server_process_exit_before_ack(product, tmp_path):
    import subprocess

    from FlopsDesktop.python_core.executor.result_outbox import ResultOutbox

    _, r, user = product
    path = tmp_path / 'executor-outbox.sqlite'
    event = receipt(terminal=True)
    outbox = ResultOutbox(path)
    outbox.put('task-one|finished', event)
    outbox.close()

    def run(phase, expected):
        completed = subprocess.run([sys.executable, '-c', _SERVER_REPLAY_PROCESS, str(path), user, phase],
                                   cwd=ROOT, text=True, capture_output=True, timeout=30)
        assert completed.returncode == expected, completed.stderr

    run('crash', 79)
    assert r.llen(f'pending_task_events:{user}:test-parent') == 1
    assert json.loads(r.get(f'subagent_session:{user}:test-thread'))['status'] == 'done'
    pending = ResultOutbox(path)
    try:
        assert pending.iter_pending() == [('task-one|finished', event)]
    finally:
        pending.close()

    run('replay', 0)
    assert r.llen(f'pending_task_events:{user}:test-parent') == 1
    acked = ResultOutbox(path)
    try:
        assert not acked.iter_pending()
    finally:
        acked.close()
