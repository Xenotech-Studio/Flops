"""Exercise the real history routes/client without unrelated server bootstrap."""
import ast
import asyncio
from pathlib import Path
from typing import Any, Dict, Optional, cast
from urllib.parse import quote

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.testclient import TestClient

SOURCE = Path(__file__).parents[1] / 'agent/tools/flowtask'


def load_functions(filename, names, env):
    from infra.device_attribution import origin_headers
    env['origin_headers'] = origin_headers
    tree = ast.parse((SOURCE / filename).read_text())
    selected = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE / filename), 'exec'), env)


@pytest.mark.parametrize('upstream_status,expected', [(200,200),(400,400),(401,401),(403,403),(500,502)])
def test_proxy_auth_pagination_and_safe_errors(upstream_status, expected):
    seen = []
    async def upstream(uid, token, scope, eid, **kwargs):
        seen.append((uid, token, scope, eid, kwargs))
        if upstream_status != 200:
            response = httpx.Response(upstream_status, request=httpx.Request('GET', 'https://upstream/events?access_token=private'))
            response.raise_for_status()
        return {'items':[], 'next_cursor':None, 'has_more':False}
    async def user(): return 'alice'
    env = dict(router=APIRouter(), httpx=httpx, HTTPException=HTTPException, Query=Query,
               Depends=Depends, Optional=Optional, Dict=Dict, Any=Any,
               get_user_access_token=lambda _: 'private', get_current_user_id=user,
               get_task_events_from_flowtask=upstream)
    load_functions('api.py', {'_flowtask_events_page','list_flowtask_task_events','list_flowtask_project_events'}, env)
    app=FastAPI(); app.include_router(env['router'])
    client=TestClient(app)
    for scope in ['tasks','projects']:
        response=client.get(f'/api/flowtask/{scope}/id/events?limit=7&cursor=next')
        assert response.status_code == expected
        assert 'private' not in response.text
        assert seen[-1] == ('alice','private',scope,'id',{'limit':7,'cursor':'next'})
    assert client.get('/api/flowtask/tasks/id/events?limit=201').status_code == 422
    env['get_user_access_token'] = lambda _: None
    assert client.get('/api/flowtask/tasks/id/events').status_code == 401


def test_upstream_client_url_auth_cursor(monkeypatch):
    seen=[]
    def handler(request):
        seen.append(request)
        return httpx.Response(200,json={'items':[], 'next_cursor':None,'has_more':False})
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(handler),**kwargs))
    env=dict(httpx=httpx,Dict=Dict,Any=Any,Optional=Optional,cast=cast,quote=quote,FLOWTASK_SERVER_URL='https://upstream')
    load_functions('client.py',{'get_task_events_from_flowtask'},env)
    result=asyncio.run(env['get_task_events_from_flowtask']('alice','private','tasks','id',limit=7,cursor='next'))
    assert result['items'] == []
    assert seen[0].url.path == '/api/tasks/id/events'
    assert dict(seen[0].url.params) == {'user_id':'alice','access_token':'private','limit':'7','cursor':'next'}
