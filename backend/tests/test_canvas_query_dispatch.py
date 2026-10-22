"""Exercise production registration/adapters through the real kernel dispatcher.

Extract server declarations rather than booting its HTTP app, secrets and services.
Only project storage and screenshot rendering/upload are replaced with fixtures.
"""
import ast
import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace, ModuleType
from typing import Any, Dict
import sys

import pytest
from flops_agent.tools import ToolContext, dispatch_tool
from flops_agent.tools.registry import ToolRegistry

from test_flowtask_layout import definitions
from test_flowtask_layout_model import model, t

ROOT = Path(__file__).resolve().parents[2]
NAMES = ('get_canvas_layout', 'preview_canvas_changes', 'get_canvas_screenshot')


def query_registry(token='trusted-token'):
    registry = ToolRegistry()
    env = definitions()
    init = ast.parse((ROOT / 'backend/agent/tools/__init__.py').read_text())
    # Execute the real raw registration statements (not copies of their mapping).
    raw_calls = [node for node in ast.walk(init) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == 'register_tool'
                 and len(node.args) >= 4 and isinstance(node.args[1], ast.Constant)
                 and node.args[1].value in NAMES]
    for call in raw_calls:
        name = call.args[1].value
        registry.register_tool('/tools/planning', name,
                               {'type': 'function', 'function': {'name': name}},
                               env[call.args[3].id])
    server = ast.parse((ROOT / 'server.py').read_text())
    adapter = next(n for n in server.body if isinstance(n, ast.AsyncFunctionDef)
                   and n.name == '_u_canvas_query')
    scope = dict(Dict=Dict, Any=Any, ToolContext=ToolContext,
                 get_user_access_token=lambda user: token if user == 'trusted-user' else None,
                 get_tool_handler=registry.tool_handler)
    exec(compile(ast.Module(body=[adapter], type_ignores=[]), 'server.py', 'exec'), scope)
    for node in server.body:
        if isinstance(node, ast.For) and isinstance(node.iter, ast.List):
            for row in node.iter.elts:
                if isinstance(row, ast.Tuple) and len(row.elts) == 3:
                    domain, name, handler = row.elts
                    if isinstance(name, ast.Constant) and name.value in NAMES:
                        registry.register_unified_handler(domain.value, name.value, scope[handler.id])
    assert all(registry.unified_handler('/tools/planning', n) for n in NAMES)
    return registry, env


def invoke(registry, name, arguments):
    ctx = ToolContext(user_id='trusted-user', session_id='isolated-session',
                      function_name=name, tool_domains=['/tools/planning'], registry=registry)
    call = SimpleNamespace(id='isolated-call', function=SimpleNamespace(name=name, arguments=arguments))
    return asyncio.run(dispatch_tool(call, arguments, ctx))


@pytest.mark.parametrize('name', NAMES)
def test_missing_adapter_reproduces_original_binding_failure(name):
    registry, _ = query_registry()
    registry.tools['/tools/planning'][name].pop('_uhandler')
    args = {'project_id': 'flowtask'}
    if name == 'preview_canvas_changes':
        args.update(baseHash='unused', operations=[])
    result = invoke(registry, name, args)
    assert not result['success']
    assert "'user_id' and 'access_token'" in result['error']


@pytest.mark.parametrize('name', NAMES)
def test_dispatch_injects_trusted_identity_and_preserves_arguments(name):
    registry, env = query_registry()
    seen = []

    async def capture(user_id, access_token, **kwargs):
        seen.append((user_id, access_token, kwargs))
        return {'success': True}

    # Replace only the business handler; the production adapter/dispatcher stay real.
    adapter = registry.unified_handler('/tools/planning', name)
    registry.register_tool('/tools/planning', name,
                           {'function': {'name': name}}, capture)
    registry.register_unified_handler('/tools/planning', name, adapter)
    args = {'project_id': 'flowtask', 'user_id': 'spoofed', 'access_token': 'spoofed'}
    assert invoke(registry, name, args)['success']
    assert seen == [('trusted-user', 'trusted-token', {'project_id': 'flowtask'})]
    assert args['user_id'] == 'spoofed'  # caller arguments weren't mutated


@pytest.mark.parametrize('name', NAMES)
def test_missing_token_fails_before_project_access(name):
    registry, env = query_registry(token=None)

    async def forbidden(*args):
        raise AssertionError('project must not be read without credentials')

    env['read_project'] = forbidden
    result = invoke(registry, name, {'project_id': 'flowtask'})
    assert not result['success'] and '访问令牌' in result['error']


def test_all_queries_through_dispatch_with_real_geometry(monkeypatch):
    registry, env = query_registry()
    tasks = [t('parent', '中文项目任务'), t('child', parent='parent', y=100)]
    tasks[0]['childrenId'] = ['child']
    accesses = []

    async def read(user_id, project_id):
        accesses.append((user_id, project_id))
        return tasks

    async def measure(method, payload):
        if method == 'prepareCanvasScreenshot':
            return {'imageDataUrl': 'data:image/jpeg;base64,' + base64.b64encode(b'fixture').decode()}
        return model.evaluate(method, payload)

    upload = ModuleType('infra.flow_upload.cos_upload')
    upload.bytes_to_cos_url = lambda *args, **kwargs: 'https://example.test/canvas.jpg'
    monkeypatch.setitem(sys.modules, upload.__name__, upload)
    env.update(read_project=read, evaluate_geometry=measure)
    layout = invoke(registry, 'get_canvas_layout', {'project_id': 'flowtask'})
    assert layout['success']
    report = layout['layoutImpact']
    assert report['checkedNodeCount'] == 2
    assert all(n['size']['height'] > 0 and 'worldPosition' in n for n in report['nodes'])
    preview = invoke(registry, 'preview_canvas_changes', {
        'project_id': 'flowtask', 'baseHash': report['baseHash'],
        'operations': [{'kind': 'create', 'task': t('new'), 'parentId': 'parent'}]})
    assert preview['success'] and preview['readOnly']
    screenshot = invoke(registry, 'get_canvas_screenshot', {
        'project_id': 'flowtask', 'baseHash': report['baseHash']})
    assert screenshot['success'] and screenshot['kind'] == 'image'
    assert accesses == [('trusted-user', 'flowtask')] * 3
