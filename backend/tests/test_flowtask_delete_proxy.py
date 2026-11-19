"""Exercise the real delete client and gateway together without production services."""
import ast
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional, cast

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from infra.device_attribution import origin_headers

SOURCE = Path(__file__).parents[1] / 'agent/tools/flowtask'


def load_functions(filename, names, env):
    env['origin_headers'] = origin_headers
    module = ast.parse((SOURCE / filename).read_text())
    selected = [node for node in module.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE / filename), 'exec'), env)


@pytest.mark.parametrize('upstream_status', [200, 400, 401, 403, 404, 409, 422, 429, 500, 503])
def test_delete_preserves_client_errors(monkeypatch, caplog, upstream_status):
    seen = []
    payload = {'message': 'deleted'} if upstream_status == 200 else {'detail': 'Task not found'}

    def upstream(request):
        seen.append(request)
        return httpx.Response(upstream_status, json=payload)

    response = run_delete(monkeypatch, upstream)
    assert response.status_code == (502 if upstream_status >= 500 else upstream_status)
    if upstream_status < 500:
        assert response.json() == payload
    assert len(seen) == 1
    assert seen[0].url.path == '/api/delete_task'
    assert json.loads(seen[0].content) == {'task_id': 'legacy-task-id'}
    assert seen[0].headers['Authorization'] == 'Bearer private-token'
    assert seen[0].headers['X-Client-Instance-Id'] == 'desktop-client'
    assert 'private-token' not in response.text + caplog.text
    if upstream_status != 200:
        assert 'legacy-task-id' in caplog.text


@pytest.mark.parametrize('failure', ['timeout', 'connection', 'invalid_json', 'invalid_shape'])
def test_delete_upstream_failures_remain_502(monkeypatch, caplog, failure):
    def upstream(request):
        if failure == 'timeout':
            raise httpx.ReadTimeout('https://upstream?access_token=private-token', request=request)
        if failure == 'connection':
            raise httpx.ConnectError('https://upstream?access_token=private-token', request=request)
        if failure == 'invalid_json':
            return httpx.Response(200, text='not json')
        return httpx.Response(200, json=['unexpected'])

    response = run_delete(monkeypatch, upstream)
    assert response.status_code == 502
    assert 'private-token' not in response.text + caplog.text


def run_delete(monkeypatch, upstream):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(transport=httpx.MockTransport(upstream), **kwargs))

    async def user():
        return 'alice'

    env = dict(httpx=httpx, Dict=Dict, Any=Any, Optional=Optional, cast=cast,
               logger=logging.getLogger('test_delete_proxy'), FLOWTASK_SERVER_URL='https://upstream',
               router=APIRouter(), HTTPException=HTTPException, Request=Request, Depends=Depends,
               get_current_user_id=user,
               # Cookie-authenticated production requests use this server-side
               # fallback; this test still proves a caller's Bearer header wins.
               get_user_access_token=lambda _user_id: 'server-side-token')
    load_functions('client.py', {'_origin_headers_from', 'delete_task_in_flowtask'}, env)
    load_functions('api.py', {'_collect_origin_headers', 'delete_flowtask_task'}, env)
    app = FastAPI()
    app.include_router(env['router'])
    return TestClient(app).post('/api/flowtask/delete_task', json={'task_id': ' legacy-task-id '},
                               headers={'Authorization': 'Bearer private-token',
                                        'X-Client-Instance-Id': 'desktop-client'})
