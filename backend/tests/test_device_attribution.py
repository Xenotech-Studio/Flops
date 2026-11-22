import asyncio
import json
import threading
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient

from infra.device_attribution import (
    DeviceAttributionMiddleware, current_origin_device_id, origin_device_context,
    record_ws_update, sanitize_device_id,
)


def test_asgi_http_ws_isolation_and_bounded_safe_logs(tmp_path):
    audit = tmp_path / 'audit.jsonl'
    app = FastAPI()
    app.add_middleware(DeviceAttributionMiddleware, audit_path=str(audit))

    @app.post('/api/edit')
    async def edit(request: Request):
        await asyncio.sleep(0.01)
        return {'device': current_origin_device_id(), 'body': await request.json()}

    @app.websocket('/api/ws/doc')
    async def websocket(ws: WebSocket):
        await ws.accept()
        for _ in range(100):
            record_ws_update(ws.scope, 12)
        await ws.send_json({'device': current_origin_device_id()})
        await ws.close()

    async def simultaneous():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            responses = await asyncio.gather(*[
                client.post('/api/edit?token=must-not-log', headers={'X-Flops-Device-Id': device}, json={'text': 'private-body'})
                for device in ['dev_A', 'web_B', '']
            ])
        assert [response.json()['device'] for response in responses] == ['dev_A', 'web_B', '']
        assert current_origin_device_id() == ''

    asyncio.run(simultaneous())
    with TestClient(app) as client:
        for device in ['dev_A', 'web_B', '']:
            with client.websocket_connect('/api/ws/doc?origin_device_id=' + device) as ws:
                assert ws.receive_json()['device'] == device
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    summaries = [record for record in records if record['event'] == 'ws_updates']
    assert len(summaries) <= 6
    assert {record['device'] for record in summaries} == {'dev_A', 'web_B', '-'}
    assert all(record['updates'] == 100 for record in records if record['event'] == 'ws_disconnect')
    assert 'private-body' not in audit.read_text() and 'must-not-log' not in audit.read_text()
    assert sanitize_device_id('\r\n dev_A\x00\t') == 'dev_A'
    assert len(sanitize_device_id('a' * 200)) == 128
    assert sanitize_device_id(object()) == ''


@pytest.fixture
def upstream():
    records = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            records.append((self.path, self.headers.get('X-Flops-Device-Id'), body))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"ok":true,"item":{"id":"scratch"},"snapshot_id":"scratch-snapshot"}')

        do_PUT = do_POST
        do_DELETE = do_POST

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', records
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_actual_gateway_and_agent_http_preserve_source_not_target(upstream, monkeypatch, tmp_path):
    from agent.tools.flowdoc import api, client as doc_client
    from agent.tools import chat_dispatch
    from agent.tools.registry import ToolContext

    base, records = upstream
    monkeypatch.setattr(api, '_get_flowdoc_config', lambda *args, **kwargs: (base, 'Bearer scratch'))
    app = FastAPI()
    app.add_middleware(DeviceAttributionMiddleware, audit_path=str(tmp_path / 'gateway.jsonl'))
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user_id] = lambda: 'scratch-user'
    with TestClient(app) as client:
        assert client.post('/api/flowdoc/doc/scratch/snapshot', content=b'update', headers={'X-Flops-Device-Id': 'dev_A'}).status_code == 200
        assert client.put('/api/flowdoc/tx/item/scratch', json={'name': 'scratch'}, headers={'X-Flops-Device-Id': 'web_B'}).status_code == 200
        assert client.delete('/api/flowdoc/tx/item/scratch').status_code == 200
    assert [record[1] for record in records] == ['dev_A', 'web_B', None]

    async def dispatch(call, arguments, ctx, **kwargs):
        assert arguments['device_id'] == 'dev_target_B'
        assert ctx.origin_device_id in ('dev_source_A', 'web_other', '')
        await asyncio.sleep(0.01)
        return await doc_client.create_tree_item(base, 'Bearer scratch', name=ctx.user_id, item_type='document')

    monkeypatch.setattr(chat_dispatch, 'dispatch_tool', dispatch)
    monkeypatch.setattr(chat_dispatch, '_auto_resolve_tool_domains_for_execute', lambda *args, **kwargs: ['/tools'])
    call = SimpleNamespace(id='fixture-call', function=SimpleNamespace(name='fixture_edit', arguments={'device_id': 'dev_target_B'}))

    async def run():
        async def one(user, identity):
            ctx = ToolContext(user_id=user, conversation_id='fixture', function_name='fixture_edit', tool_domains=['/tools'], origin_device_id=identity)
            return await chat_dispatch._FlopsToolExecutor().execute(call, ctx)
        await asyncio.gather(one('user-a', 'dev_source_A'), one('user-b', 'web_other'), one('legacy-user', ''))
        assert current_origin_device_id() == ''

    asyncio.run(run())
    actual = {json.loads(body)['name']: device for _, device, body in records[3:]}
    assert actual == {'user-a': 'dev_source_A', 'user-b': 'web_other', 'legacy-user': None}


def test_query_and_resume_use_original_source_not_target():
    from agent.conversation_system.request_intent import parse_chat_request
    from agent.conversation_system.flops_runner import FlopsRunner

    request = parse_chat_request({'message': 'scratch edit', 'device_id': 'dev_target_B'}, device_header='dev_source_A')
    assert request.origin_device_id == 'dev_source_A'
    runner = SimpleNamespace(context=request, user_id='fixture-user', conversation_id='fixture-conversation', session=SimpleNamespace(messages=[
        {'role': 'user', 'metadata': {'device_id': 'dev_target_B', 'origin_device_id': 'dev_source_A'}},
    ]))
    assert FlopsRunner._tool_origin_device_id(runner) == 'dev_source_A'
    runner.session.messages.append({'role': 'user', 'metadata': {'device_id': 'dev_target_B'}})
    assert FlopsRunner._tool_origin_device_id(runner) == ''
    runner.context = parse_chat_request({'continue_agent': True}, device_header='web_continue')
    runner._attribution_input = None
    assert FlopsRunner._tool_origin_device_id(runner) == 'web_continue'
    runner.context = parse_chat_request({'background_trigger': True}, device_header=None)
    runner._attribution_input = None
    assert FlopsRunner._tool_origin_device_id(runner) == ''
    with origin_device_context('outer'):
        with origin_device_context('inner'):
            assert current_origin_device_id() == 'inner'
        assert current_origin_device_id() == 'outer'
    assert current_origin_device_id() == ''


def test_resume_attribution_is_owned_and_durable(request):
    from redis import Redis
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
    from agent.conversation_system.request_intent import parse_chat_request
    from agent.conversation_system.flops_runner import FlopsRunner
    database = Redis(unix_socket_path=request.config._flops_test_redis_socket, db=21)
    store = ChatV2RunStore(database)
    store.create_run('attribution-fixture-run', 'fixture-user', 'fixture-conversation')
    store.save_origin_attribution('attribution-fixture-run', 'fixture-user', 'fixture-conversation', 'web_continue_B', 'original-input')
    with pytest.raises(ValueError):
        store.get_origin_attribution('attribution-fixture-run', 'other-user', 'fixture-conversation')
    with pytest.raises(ValueError):
        store.save_origin_attribution('attribution-fixture-run', 'fixture-user', 'other-conversation', 'wrong', '')
    runner = SimpleNamespace(
        context=parse_chat_request({'internal_resume_run_id': 'attribution-fixture-run'}, device_header=None),
        session=SimpleNamespace(messages=[{'role': 'user', '_msg_id': 'original-input', 'metadata': {'origin_device_id': 'dev_original_A'}}], meta={}, suspended_field='suspended'),
        runtime=SimpleNamespace(run_store=store), user_id='fixture-user', conversation_id='fixture-conversation', chat_run_id='attribution-fixture-run',
    )
    assert FlopsRunner._tool_origin_device_id(runner) == 'web_continue_B'
    runner.session.messages.append({'role': 'user', '_msg_id': 'queued-input', 'metadata': {'origin_device_id': 'ios_queued_C'}})
    assert FlopsRunner._tool_origin_device_id(runner) == 'ios_queued_C'
    assert store.get_origin_attribution('attribution-fixture-run', 'fixture-user', 'fixture-conversation')['device_id'] == 'ios_queued_C'
    store.save_origin_attribution('attribution-fixture-run', 'fixture-user', 'fixture-conversation', 'web_continue_B', 'original-input')
    runner._attribution_input = None
    assert FlopsRunner._tool_origin_device_id(runner) == 'ios_queued_C'
    database.close()


def test_actual_gateway_websocket_reconnect_keeps_origin(monkeypatch, tmp_path):
    import uvicorn
    from websockets import connect
    from agent.tools.flowdoc import api
    remote = FastAPI()

    @remote.websocket('/api/ws/{doc_id}')
    async def receive(ws: WebSocket, doc_id: str):
        await ws.accept()
        await ws.send_json({'header': ws.headers.get('X-Flops-Device-Id', ''), 'query': ws.query_params.get('origin_device_id', '')})
        data = await ws.receive_bytes()
        await ws.send_bytes(data)
        await ws.close()

    gateway = FastAPI()
    gateway.add_middleware(DeviceAttributionMiddleware, audit_path=str(tmp_path / 'gateway-ws.jsonl'))
    gateway.include_router(api.router)
    monkeypatch.setattr(api, 'get_user_id_from_token', lambda *args: 'scratch-user')
    monkeypatch.setattr(api.redis_clients, 'redis_client_user', SimpleNamespace())

    async def scenario():
        listeners = [socket.socket(), socket.socket()]
        for listener in listeners:
            listener.bind(('127.0.0.1', 0))
        monkeypatch.setitem(sys.modules, 'config', SimpleNamespace(FLOWDOC_API_BASE_URL=f'http://127.0.0.1:{listeners[0].getsockname()[1]}'))
        services = [uvicorn.Server(uvicorn.Config(app, lifespan='off', log_level='error')) for app in [remote, gateway]]
        running = [asyncio.create_task(service.serve(sockets=[listener])) for service, listener in zip(services, listeners)]
        try:
            for _ in range(100):
                if all(service.started for service in services):
                    break
                await asyncio.sleep(.02)
            for source in ['dev_A', 'web_B', '']:
                url = f'ws://127.0.0.1:{listeners[1].getsockname()[1]}/api/flowdoc/ws/scratch?access_token=fixture&origin_device_id={source}'
                async with connect(url) as ws:
                    assert json.loads(await asyncio.wait_for(ws.recv(), 3)) == {'header': source, 'query': source}
                    await ws.send(b'\x00\x00')
                    assert await asyncio.wait_for(ws.recv(), 3) == b'\x00\x00'
        finally:
            for service in services:
                service.should_exit = True
            await asyncio.wait_for(asyncio.gather(*running), 5)
            for listener in listeners:
                listener.close()
    asyncio.run(scenario())


def test_real_executor_envelope_separates_source_and_target():
    import ast
    from pathlib import Path
    from typing import Any, Callable, Dict, Optional
    from flops_agent.executor import protocol
    from agent.tools import executor_sharing
    tree = ast.parse((Path(__file__).parents[2] / 'server.py').read_text())
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == '_send_run_tool_and_wait_stream')
    messages = []
    async def noop(*args):
        pass
    async def dispatch(**kwargs):
        messages.append(kwargs['message'])
        return {'ok': True}
    scope = dict(Any=Any, Callable=Callable, Dict=Dict, Optional=Optional,
                 _executor_ws_lock=asyncio.Lock(), _executor_ws_connections={('owner', 'dev_B'): SimpleNamespace(send_json=noop)},
                 _executor_protocol=protocol, _executor_register_inflight=noop, _executor_unregister_inflight=noop,
                 _executor_link=SimpleNamespace(dispatch=dispatch),
                 _xref=lambda u, d: executor_sharing.ExecRef(u, u, d, d, False), _xshare=executor_sharing)
    exec(compile(ast.Module(body=[function], type_ignores=[]), 'server.py', 'exec'), scope)
    async def scenario():
        for source in ['dev_A', '']:
            with origin_device_context(source):
                await scope['_send_run_tool_and_wait_stream']('owner', 'dev_B', 'fixture', 'doc_edit', {'device_id': 'dev_B'}, None, 1)
    asyncio.run(scenario())
    assert [message['origin_device_id'] for message in messages] == ['dev_A', '']
    assert all(message['arguments']['device_id'] == 'dev_B' for message in messages)
