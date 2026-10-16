"""Geometry receipt contract without live services or user data."""
import ast
import asyncio
from functools import wraps
import hashlib
import json
from pathlib import Path
from typing import Any, Awaitable, Callable, cast

import pytest


def definitions():
    path = Path(__file__).parents[1] / 'agent/tools/flowtask/layout.py'
    tree = ast.parse(path.read_text())
    env = dict(cast=cast, Any=Any, Awaitable=Awaitable, Callable=Callable, hashlib=hashlib, json=json, wraps=wraps)
    body = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), env)
    return env


def test_full_graph_issues_survive_pagination_and_reject_stale_cursor():
    env = definitions()
    tasks = [{'id': str(n)} for n in range(70)]
    report = {'nodes': tasks, 'issues': [{'nodeIds': ['68', '69'], 'kind': 'overlap'}]}
    first = env['page_report'](report, tasks, None, 20)
    assert first['checkedNodeCount'] == 70
    assert first['issues'] == report['issues']  # collision beyond node page wasn't omitted
    assert first['hasMore']
    second = env['page_report'](report, tasks, first['nextCursor'], 20)
    assert not ({n['id'] for n in first['nodes']} & {n['id'] for n in second['nodes']})
    with pytest.raises(ValueError, match='changed'):
        env['page_report'](report, tasks + [{'id': 'new'}], first['nextCursor'], 20)


def test_query_measurement_failure_is_pending_not_zero_issues():
    env = definitions()
    async def read(*args): return [{'id': 'test-task'}]
    async def fail(*args): raise RuntimeError('renderer unavailable')
    env.update(read_project=read, evaluate_geometry=fail)
    result = asyncio.run(env['get_canvas_layout_handler']('test-user', '', project_id='test-project'))
    assert result['geometryStatus'] == 'pending' and not result['success']
    assert 'issues' not in result


def test_write_receipt_keeps_success_and_deleted_descendants(monkeypatch):
    import sys, types
    env = definitions()
    env['__package__'] = 'geometry_test'
    owned = types.ModuleType('geometry_test.tools')
    async def load(*args): return {'id': 'parent', 'project_id': 'test-project'}
    owned.load_owned_task = load
    monkeypatch.setitem(sys.modules, 'geometry_test.tools', owned)
    state = [{'id': 'parent'}, {'id': 'child'}]
    async def read(*args): return [dict(t) for t in state]
    async def measure(method, payload):
        return {'nodes': [{'id': t['id'], 'size': {'source': 'measured'}} for t in payload['tasks']],
                'issues': [], 'geometryStatus': 'measured'}
    async def delete(*args, **kwargs):
        state.clear()
        return {'success': True, 'project_id': 'test-project'}
    env.update(read_project=read, evaluate_geometry=measure)
    stale = asyncio.run(env['with_layout_impact'](delete)('test-user', '', task_id='parent', expected_layout_hashes={'test-project':'stale'}))
    assert stale['writePerformed'] is False and len(state) == 2
    result = asyncio.run(env['with_layout_impact'](delete)('test-user', '', task_id='parent'))
    report = result['layoutImpact']['projects'][0]
    assert report['removedIds'] == ['child', 'parent']
    assert {n['id'] for n in report['removedNodes']} == {'parent', 'child'}
    async def fail(*args): raise RuntimeError('measurement failed')
    env['evaluate_geometry'] = fail
    result = asyncio.run(env['with_layout_impact'](delete)('test-user', '', task_id='parent'))
    assert result['success'] is True
    assert result['layoutImpact']['geometryStatus'] == 'pending'
    assert result['layoutImpact']['issues'] is None


def test_stale_preview_does_not_run_renderer_or_write():
    env = definitions()
    async def read(*args): return [{'id': 'changed'}]
    async def forbidden(*args): raise AssertionError('must not run stale preview')
    env.update(read_project=read,evaluate_geometry=forbidden)
    result=asyncio.run(env['preview_canvas_changes_handler']('test-user','',project_id='test-project',baseHash='stale',operations=[]))
    assert not result['success'] and result['readOnly']
    assert 'Stale' in result['error']


def test_screenshot_authorization_stale_guard_and_vision_contract(monkeypatch):
    import base64, sys, types
    env=definitions()
    calls=[]
    upload=types.ModuleType('infra.flow_upload.cos_upload')
    def store(body, **kwargs):
        calls.append((body,kwargs))
        return 'https://example.test/synthetic-canvas.jpg'
    upload.bytes_to_cos_url=store
    monkeypatch.setitem(sys.modules,'infra.flow_upload.cos_upload',upload)
    async def read(*args):return [{'id':'synthetic'}]
    async def measure(method,payload):
        assert method=='prepareCanvasScreenshot'
        return {'imageDataUrl':'data:image/jpeg;base64,'+base64.b64encode(b'synthetic jpeg').decode(),
                'viewportStatus':'not-user-viewport','rendererVersion':{'coreCommit':'test-version'}}
    env.update(read_project=read,evaluate_geometry=measure)
    stale=asyncio.run(env['get_canvas_screenshot_handler']('test-user','',project_id='p',baseHash='old'))
    assert not stale['success'] and not calls
    image=asyncio.run(env['get_canvas_screenshot_handler']('test-user','',project_id='p'))
    assert image['kind']=='image' and image['readOnly'] and image['success']
    assert image['rendererVersion']['coreCommit']=='test-version' and 'imageDataUrl' not in image
    assert calls[0][1]['folder_name']=='CHAT_FILES/test-user/canvas-review'
    from typing import Dict, List, Optional
    path=Path(__file__).parents[1]/'agent/conversation_system/message_normalize.py'
    tree=ast.parse(path.read_text())
    names={'_extract_agent_vision_attachment_from_local_read_file_result','_extract_agent_vision_attachments_from_tool_result'}
    vision=dict(Any=Any,Dict=Dict,List=List,Optional=Optional,cast=cast)
    exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),str(path),'exec'),vision)
    attachments=vision['_extract_agent_vision_attachments_from_tool_result'](image)
    assert len(attachments)==1 and attachments[0]['url']==image['url']

    async def denied(*args):raise PermissionError('no access')
    env['read_project']=denied
    assert not asyncio.run(env['get_canvas_screenshot_handler']('other','',project_id='p'))['success']
    assert len(calls)==1


def test_cross_project_preview_requires_authorization_and_each_hash():
    env=definitions();calls=[]
    rows={'source':[{'id':'one'}],'target':[{'id':'two'}]}
    async def read(user_id,pid):
        calls.append(pid)
        if pid not in rows:raise PermissionError('no access')
        return rows[pid]
    async def render(method,payload):
        assert method=='previewProjectCanvasChanges'
        return {'projects':[{'projectId':pid,'candidateTasks':tasks} for pid,tasks in payload['projects'].items()]}
    env.update(read_project=read,evaluate_geometry=render)
    args=dict(project_id='source',baseHash=env['base_hash'](rows['source']),operations=[{'kind':'move_to_project','taskId':'one','targetProjectId':'target'}])
    missing=asyncio.run(env['preview_canvas_changes_handler']('user','',**args))
    assert not missing['success'] and 'projectHashes' in missing['error']
    good=asyncio.run(env['preview_canvas_changes_handler']('user','',**args,projectHashes={'target':env['base_hash'](rows['target'])}))
    assert good['success'] and good['readOnly']
    assert all('candidateTasks' not in p and p['baseHash'] for p in good['layoutImpact']['projects'])
    args['operations'][0]['targetProjectId']='forbidden'
    denied=asyncio.run(env['preview_canvas_changes_handler']('user','',**args))
    assert not denied['success'] and 'no access' in denied['error']
