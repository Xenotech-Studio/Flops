"""Capability-gated Git queries never dispatch caller-supplied shell text."""
import asyncio
from fastapi import HTTPException
from starlette.requests import Request
import pytest
import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, cast

# Compile the real endpoint without importing unrelated server startup secrets/services.
_tree = ast.parse((Path(__file__).parents[2] / 'server.py').read_text())
_route = next(node for node in _tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'cocoder_git_query')
_route.decorator_list = []
_route.args.defaults = []
_namespace = {'Dict': Dict, 'Any': Any, 'List': List, 'cast': cast, 'Request': Request, 'HTTPException': HTTPException}
exec(compile(ast.Module(body=[_route], type_ignores=[]), 'server.py', 'exec'), _namespace)
server = SimpleNamespace(**_namespace)

_defs = ast.parse((Path(__file__).parents[1] / 'agent/tools/tool_defs.py').read_text())
LOCAL_TOOL_CAPABILITY_REQUIREMENTS = ast.literal_eval(next(
    node.value for node in _defs.body if isinstance(node, ast.Assign)
    and any(isinstance(target, ast.Name) and target.id == 'LOCAL_TOOL_CAPABILITY_REQUIREMENTS' for target in node.targets)
))


def test_query_route_limits_fields_and_forwards_disconnect_cancellation(monkeypatch):
    calls = []
    monkeypatch.setitem(_namespace, '_cocoder_require_online_executor', lambda user, device, tool: 'resolved-device')
    async def run(user, device, tool, arguments, **kwargs):
        calls.append((user, device, tool, arguments, kwargs))
        return {'ok': True, 'results': []}
    monkeypatch.setitem(_namespace, '_cocoder_run_local_tool', run)
    request = Request({'type': 'http', 'method': 'POST', 'path': '/'})
    result = asyncio.run(server.cocoder_git_query({
        'device_id': 'device', 'repo_path': '/repo', 'cmds': [{'args': ['status']}],
        'command': 'arbitrary shell', '__double_check_approved': True, 'supersede_key': 'view-1',
    }, request, 'git-query-test-user'))
    assert result['ok']
    user, device, tool, args, kwargs = calls[0]
    assert tool == 'local_git_query'
    assert device == 'resolved-device'
    assert 'command' not in args and '__double_check_approved' not in args
    assert args['supersede_key'] == user + ':view-1'
    assert kwargs['cancel_on_disconnect'] is request
    assert LOCAL_TOOL_CAPABILITY_REQUIREMENTS[tool] == ['executor.git.query.v1']


def test_old_executor_rejected_before_dispatch(monkeypatch):
    def unsupported(*_args):
        raise HTTPException(400, 'missing capabilities: executor.git.query.v1')
    monkeypatch.setitem(_namespace, '_cocoder_require_online_executor', unsupported)
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.cocoder_git_query({'device_id': 'old', 'cmds': [{'args': ['status']}]},
                                             Request({'type': 'http'}), 'git-query-test-user'))
    assert error.value.status_code == 400
