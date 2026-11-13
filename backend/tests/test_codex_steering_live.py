"""Opt-in isolated tool -> WS -> RuntimeService -> native Codex acceptance.

Run from repository root under TestSandbox, FLOPS_CODEX_LIVE_TEST=1. Auth is
copied privately into a disposable CODEX_HOME and deleted in finally. No service
lifespan/reload/business database is started. Only Codex contacts its provider.
"""
from __future__ import annotations
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'backend'))
sys.path.insert(0, str(ROOT/'FlopsDesktop'))

pytestmark = pytest.mark.skipif(os.environ.get('FLOPS_CODEX_LIVE_TEST') != '1', reason='explicit live Codex opt-in')


def test_tool_to_native_steering_same_writer_and_following_turn(tmp_path, monkeypatch):
    import server
    from redis import Redis
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from infra import redis_clients
    from agent.tools import executor_routing
    from agent.tools.subagent.api import DISCOVERY_CAPABILITY
    from agent.tools.subagent.steering import CAPABILITY
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
    from python_core.shared.service import runtime_service
    from python_core.executor import codex_sessions, codex_cli, result_outbox
    from python_core.executor.codex_app_server import AppServer
    from python_core.executor.bg_task_registry import BgTaskRegistry

    evidence_dir = Path(os.environ.get('FLOPS_CODEX_EVIDENCE_DIR', str(tmp_path/'evidence')))
    evidence_dir.mkdir(parents=True, exist_ok=True)
    private_home, workspace = tmp_path/'codex-home', tmp_path/'workspace'
    private_home.mkdir(mode=0o700); workspace.mkdir()
    original_home = Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex')))
    auth = private_home/'auth.json'
    shutil.copyfile(original_home/'auth.json', auth); auth.chmod(0o600)
    (private_home/'config.toml').write_text('approval_policy = "never"\nsandbox_mode = "read-only"\n')
    monkeypatch.setenv('CODEX_HOME', str(private_home))
    monkeypatch.setenv('FLOPS_CODEX_STATE_DIR', str(tmp_path/'controller-state'))
    user, conv, device = 'test-live-'+uuid.uuid4().hex, 'test-parent', 'test-native-executor'
    r = Redis(db=7, decode_responses=True)
    for module in (server, redis_clients, executor_routing):
        monkeypatch.setattr(module, 'redis_client_user', r)
    monkeypatch.setattr(server, '_chatv2_store', ChatV2RunStore(r))
    wake = AsyncMock()
    monkeypatch.setattr(server, '_wake_spawner_for_subagent', wake)
    monkeypatch.setattr(server, '_inbox_sse_notify_task_status', AsyncMock())
    monkeypatch.setattr(server, '_executor_ws_lock', asyncio.Lock())
    monkeypatch.setattr(server, 'get_user_id_from_token', lambda token, _: user if token == 'synthetic-test' else None)
    r.set(f'conversation:{user}:{conv}', json.dumps({}))
    registry = BgTaskRegistry()
    outbox = result_outbox.ResultOutbox(tmp_path/'outbox.sqlite')
    monkeypatch.setattr(result_outbox, 'get_outbox', lambda: outbox)
    monkeypatch.setattr(runtime_service, 'get_bg_task_registry', lambda: registry)
    config = SimpleNamespace(load=lambda: {'device_id': device, 'device_name': 'isolated native test', 'workspace_root': str(workspace)})
    runtime = runtime_service.RuntimeService(SimpleNamespace(load=lambda: SimpleNamespace(user_id=user)), config)
    proof, writers, background_errors = [], [], []
    proof_lock = threading.Lock()
    command_running = threading.Event()
    def record(direction, method, payload):
        with proof_lock:
            proof.append({'seq': len(proof)+1, 'at': time.monotonic(), 'direction': direction, 'method': method, 'payload': payload})
    class RecordedServer(AppServer):
        def __init__(self, exe, cwd, callback):
            def event(method, payload):
                record('notification', method, payload)
                callback(method, payload)
                if method == 'item/started' and payload.get('item', {}).get('type') == 'commandExecution':
                    command_running.set()
            super().__init__(exe, cwd, event)
            writers.append(self)
        def call(self, method, params):
            record('request', method, params)
            result, rid = super().call(method, params)
            record('response', method, {'rpc_id': rid, 'result': result})
            return result, rid
    real_manager = codex_sessions.CodexSessions
    monkeypatch.setattr(codex_sessions, 'CodexSessions', lambda *a, **kw: real_manager(*a, **kw, factory=RecordedServer, sandbox='read-only'))
    app = FastAPI()
    app.state.redis_user = r
    app.add_api_websocket_route('/executor', server.ws_executor)
    @app.post('/invoke')
    async def invoke(body: dict):
        return await server._execute_via_executor(None, function_name=body['name'], arguments=body['arguments'],
            tool_domains=['/tools/subagent'], user_id=user, conversation_id=conv)
    stop = threading.Event()
    report = {'codex_version': subprocess.check_output([codex_cli.resolve_codex_cli()[0], '--version'], text=True).strip(), 'transport': 'isolated ASGI + real executor WS + RuntimeService + Codex app-server'}
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=4) as pool:
            with client.websocket_connect('/executor') as ws:
                def receive(timeout=5):
                    if hasattr(ws, '_send_queue'):
                        message = ws._send_queue.get(timeout=timeout)
                    else:
                        import anyio
                        async def bounded_receive():
                            with anyio.move_on_after(timeout) as scope:
                                message = await ws._send_rx.receive()
                            if scope.cancel_called:
                                raise queue.Empty
                            return message
                        message = ws.portal.call(bounded_receive)
                    if isinstance(message, BaseException): raise message
                    ws._raise_on_close(message)
                    return json.loads(message['text'])
                send_lock = threading.Lock()
                def send(payload):
                    with send_lock: ws.send_json(payload)
                send({'type': 'auth', 'access_token': 'synthetic-test', 'device_id': device, 'core_version': '999.0.0',
                      'capabilities': ['executor.codex.agent', CAPABILITY, DISCOVERY_CAPABILITY]})
                assert receive()['type'] == 'auth_ok'
                registry.set_async_event_sender(send)
                def execute(message):
                    try:
                        name, args = message['tool_name'], message.get('arguments') or {}
                        if name == 'local_subagent_list_models':
                            result = runtime.list_subagent_models(args)
                        elif name == 'local_codex_agent':
                            result = runtime.run_codex_agent(args, task_context={'user_id': user, 'device_id': device,
                                'conversation_id': conv}, task_id=message['task_id'])
                        elif name == 'local_codex_get_session':
                            result = runtime.get_codex_agent_session(args)
                        else: raise AssertionError(name)
                        record('executor_result', name, result)
                        send({'type': 'result', 'task_id': message['task_id'], 'result': result})
                    except BaseException as exc:
                        background_errors.append(repr(exc))
                        send({'type': 'result', 'task_id': message['task_id'], 'result': {'ok': False, 'error': repr(exc)}})
                def executor_loop():
                    while not stop.is_set():
                        try: message = receive(.2)
                        except queue.Empty: continue
                        if message['type'] == 'run_tool': pool.submit(execute, message)
                        elif message['type'] == 'task_event_ack':
                            record('event_ack', message['event'], message)
                            outbox.ack(message['task_id']+'|'+message['event'])
                        elif message['type'] == 'ping': send({'type': 'pong'})
                worker = threading.Thread(target=executor_loop, daemon=True); worker.start()
                def tool(name, **args):
                    response = client.post('/invoke', json={'name': name, 'arguments': {'agent_type': 'codex', 'device_id': device, **args}})
                    assert response.status_code == 200, response.text
                    value = response.json()
                    assert value.get('ok', value.get('status') in ('ok', 'partial')), value
                    return value
                catalog = tool('subagent_list_models', cwd=str(workspace))
                (evidence_dir/'models.json').write_text(json.dumps(catalog, indent=2, ensure_ascii=False))
                ids = [m['id'] for m in catalog['models']]
                assert 'gpt-6-astra' in ids, catalog
                model = 'gpt-6-astra'
                initial = tool('subagent_start', title='Codex steering protocol test', track='notify', cwd=str(workspace), model=model,
                    prompt='This is an isolated protocol test. Call a shell tool to run exactly `sleep 15`. Do not write files or inspect anything. After it completes, include any later appended user instruction in your final answer. If none arrived, reply INITIAL_ONLY.')
                assert initial['delivery']['status'] == 'accepted' and initial['execution_status'] == 'running'
                assert command_running.wait(90), 'Codex did not start the requested sleep'
                token = 'STEER_REAL_' + uuid.uuid4().hex[:16]
                steer_args = dict(track='notify', session_id=initial['session_id'], message_id='live-steer-stable',
                    timeout_seconds=None, stream_idle_timeout_seconds=None,
                    prompt='Additional instruction for the current running turn: include '+token+' in your final answer. Also report the number of copies of THIS additional instruction you saw. Do not run another command.')
                steered = tool('subagent_continue', **steer_args)
                duplicated = tool('subagent_continue', **steer_args)
                assert steered['delivery']['method'] == 'turn/steer'
                assert steered['delivery']['status'] == 'accepted'
                assert steered['turn_id'] == initial['turn_id'] and steered['session_id'] == initial['session_id']
                assert steered['pid'] == initial['pid']
                assert duplicated['deduplicated']
                assert len(writers) == 1 and writers[0].proc.poll() is None
                owner = runtime._codex_sessions.owners[initial['session_id']]
                assert owner.turn(initial['turn_id'])['event'].wait(180)
                final = tool('subagent_continue', **steer_args)
                assert final['execution_status'] == 'completed', final
                assert token in final['stdout']
                deadline = time.monotonic()+10
                while r.llen(f'pending_task_events:{user}:{conv}') < 1 and time.monotonic() < deadline: stop.wait(.05)
                assert r.llen(f'pending_task_events:{user}:{conv}') == 1
                continued = tool('subagent_continue', track='sync', session_id=initial['session_id'],
                    message_id='live-normal-continue', timeout_seconds=0, stream_idle_timeout_seconds=180, prompt='Without tools, repeat the unique STEER_REAL_ token from the previous turn, then say SAME_THREAD_CONTINUE.')
                assert continued['delivery']['method'] == 'turn/start'
                assert continued['turn_id'] != initial['turn_id']
                assert token in continued['stdout'] and 'SAME_THREAD_CONTINUE' in continued['stdout']
                # A later notify turn must receive its own notification, not be
                # suppressed by the first turn's task/event deduplication key.
                later = tool('subagent_continue', track='notify', session_id=initial['session_id'],
                    message_id='live-later-notify', prompt='Without tools, reply LATER_NOTIFY_OK.')
                assert owner.turn(later['turn_id'])['event'].wait(120)
                deadline = time.monotonic()+10
                while r.llen(f'pending_task_events:{user}:{conv}') < 2 and time.monotonic() < deadline: stop.wait(.05)
                notices = [json.loads(v) for v in r.lrange(f'pending_task_events:{user}:{conv}',0,-1)]
                assert len(notices) == 2 and {n['turn_id'] for n in notices} == {initial['turn_id'], later['turn_id']}
                native = codex_cli.codex_read_native_session(None, initial['session_id'], 'all')
                assert token in json.dumps(native)
                assert not background_errors
                requests = [x for x in proof if x['direction'] == 'request']
                assert sum(x['method'] == 'thread/start' for x in requests) == 1
                assert sum(x['method'] == 'turn/steer' for x in requests) == 1
                assert not any(x['method'] == 'turn/interrupt' for x in requests)
                ack = next(x for x in proof if x['direction'] == 'response' and x['method'] == 'turn/steer')
                completed = next(x for x in proof if x['method'] == 'turn/completed' and x['payload']['turn']['id'] == initial['turn_id'])
                command_end = next(x for x in proof if x['method'] == 'item/completed' and x['payload'].get('item',{}).get('type') == 'commandExecution')
                assert ack['seq'] < command_end['seq'] < completed['seq']
                assert len(writers) == 1
                report.update(model=model, thread_id=initial['session_id'], first_turn_id=initial['turn_id'],
                    next_turn_id=continued['turn_id'], writer_pid=initial['pid'], writer_count=1,
                    delivery=steered['delivery'], final_delivery=final['delivery'], token=token, final_text=final['stdout'],
                    steer_ack_seq=ack['seq'], command_completed_seq=command_end['seq'], turn_completed_seq=completed['seq'],
                    ack_before_completion_seconds=completed['at']-ack['at'],
                    duplicate_native_submissions=0, interrupt_count=0, notifications=notices,
                    transcript_compatible=True, start=initial, steer=steered, normal_continue=continued,
                    checks='passed')
                runtime._codex_sessions.close_idle()
                report['natural_exit_code'] = writers[0].proc.returncode
                stop.set(); worker.join(2)
    finally:
        stop.set()
        auth.unlink(missing_ok=True)
        if runtime._codex_sessions and not runtime._codex_sessions.stopped.is_set():
            # Only our temporary turns: allow natural completion, never kill.
            for owner in list(runtime._codex_sessions.owners.values()):
                if owner.active: owner.turn(owner.active)['event'].wait(180)
            if not any(o.active for o in runtime._codex_sessions.owners.values()):
                runtime._codex_sessions.close_idle()
        registry._shutdown_event.set()
        outbox.close()
        (evidence_dir/'native-e2e-protocol.json').write_text(json.dumps(proof, indent=2, ensure_ascii=False))
        (evidence_dir/'native-e2e-summary.json').write_text(json.dumps(report, indent=2, ensure_ascii=False))


def test_completed_legacy_exec_can_resume_in_native_controller(tmp_path, monkeypatch):
    """An idle historical exec rollout remains usable; no writer overlaps."""
    import subprocess
    from python_core.executor import codex_cli, result_outbox
    from python_core.executor.codex_sessions import CodexSessions
    from python_core.executor.bg_task_registry import BgTaskRegistry
    from python_core.shared.service.runtime_service import RuntimeService
    private_home, workspace = tmp_path/'legacy-home', tmp_path/'legacy-workspace'
    private_home.mkdir(mode=0o700); workspace.mkdir()
    auth = private_home/'auth.json'
    shutil.copyfile(Path(os.environ.get('CODEX_HOME', str(Path.home()/'.codex')))/'auth.json', auth)
    auth.chmod(0o600)
    monkeypatch.setenv('CODEX_HOME', str(private_home))
    config = SimpleNamespace(load=lambda: {'device_id': 'test-device', 'device_name': 'test', 'workspace_root': str(workspace)})
    service = RuntimeService(None, config)
    registry = BgTaskRegistry()
    outbox = result_outbox.ResultOutbox(tmp_path/'outbox.sqlite')
    monkeypatch.setattr(result_outbox, 'get_outbox', lambda: outbox)
    manager = None
    try:
        catalog = service.list_subagent_models({'agent_type': 'codex', 'cwd': str(workspace)})
        assert 'gpt-6-astra' in [m['id'] for m in catalog['models']]
        exe = codex_cli.resolve_codex_cli()[0]
        token = 'LEGACY_MEMORY_' + uuid.uuid4().hex[:12]
        proc = subprocess.Popen([exe, 'exec', '--json', '--skip-git-repo-check', '--sandbox', 'read-only', '-m', 'gpt-6-astra',
            'No tools or files. Reply exactly '+token], cwd=workspace, env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = proc.communicate(timeout=180)
        assert proc.returncode == 0, 'Isolated legacy exec failed'
        sid = codex_cli.extract_codex_session_id(stdout.decode())
        assert sid and token in stdout.decode()
        # No takeover: the exec writer has exited before thread/resume is sent.
        manager = CodexSessions(exe, registry, tmp_path/'state', sandbox='read-only')
        resumed = manager.run({'prompt': 'Without tools, repeat the LEGACY_MEMORY_ token from our previous turn.',
            'resume_session_id': sid, 'message_id': 'legacy-resume', '_subagent_track': 'sync'},
            {'user_id': 'test-legacy-user', 'conversation_id': 'test-parent', 'device_id': 'test-device'},
            task_id='test-legacy-resume', cwd=str(workspace))
        assert resumed['ok'] and resumed['session_id'] == sid
        assert resumed['delivery']['method'] == 'turn/start' and token in resumed['stdout']
        evidence = Path(os.environ.get('FLOPS_CODEX_EVIDENCE_DIR', str(tmp_path/'evidence')))
        evidence.mkdir(exist_ok=True)
        (evidence/'legacy-resume.json').write_text(json.dumps({'checks': 'passed', 'session_id': sid,
            'old_exec_pid': proc.pid, 'old_exec_exit': proc.returncode, 'writer_overlap': False,
            'native_resume_result': resumed}, indent=2, ensure_ascii=False))
    finally:
        auth.unlink(missing_ok=True)
        if manager:
            for owner in manager.owners.values():
                if owner.active: owner.turn(owner.active)['event'].wait(180)
            if not any(o.active for o in manager.owners.values()): manager.close_idle()
        registry._shutdown_event.set()
        outbox.close()
