"""Metadata projection must never fall back to transcript transfer or bypass ownership."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from test_subagent_models import functions


def service(caps, owned=True):
    redis = Mock()
    redis.exists.side_effect = lambda key: owned if key.startswith('conversation:') else True
    redis.get.return_value = json.dumps({'capabilities': caps})
    dispatch = AsyncMock(return_value={'ok': True, 'session_id': 'session', 'title': 'Native title', 'title_status': 'available', 'blocks': ['DO NOT TRANSFER']})
    module = functions('server.py', ['get_executor_subagent_view', 'get_executor_subagent_metadata'], {
        'app': SimpleNamespace(post=lambda *a, **kw: lambda f: f),
        'Depends': lambda f: None, 'get_current_user_id': lambda: 'test-user',
        'HTTPException': HTTPException, 'redis_client_user': redis,
        '_resolve_executor_id': lambda *a: {'ok': True, 'device_id': 'test-device'},
        '_executor_online_state': lambda data: {'online': True},
        'SUBAGENT_TYPES': {'codex': {'capability': 'executor.codex'}},
        '_subagent_translate_to_executor': lambda tool, args: ('local_codex_agent_get_session', args),
        '_send_run_tool_and_wait_stream': dispatch,
    })
    return module, dispatch


def query(module):
    return asyncio.run(module.get_executor_subagent_metadata('test-parent', {'session_id':'session', 'agent_type':'codex', 'device_id':'test-device'}, 'test-user'))


def test_metadata_projection_only_dispatches_metadata_and_strips_blocks():
    module, dispatch = service(['executor.codex', 'executor.subagent.metadata.v1'])
    result = query(module)
    assert result['title'] == 'Native title'
    assert 'blocks' not in result and 'agent_blocks' not in result
    assert dispatch.call_args.kwargs['arguments']['mode'] == 'metadata'


def test_old_executor_never_receives_full_query():
    module, dispatch = service(['executor.codex'])
    assert query(module)['title_status'] == 'executor_upgrade_required'
    dispatch.assert_not_called()


def test_metadata_requires_parent_ownership():
    module, dispatch = service(['executor.codex', 'executor.subagent.metadata.v1'], owned=False)
    with pytest.raises(HTTPException) as error:
        query(module)
    assert error.value.status_code == 404
    dispatch.assert_not_called()


def test_existing_view_still_returns_blocks():
    module, dispatch = service(['executor.codex'])
    result = asyncio.run(module.get_executor_subagent_view('test-parent', {'session_id':'session', 'agent_type':'codex', 'device_id':'test-device'}, 'test-user'))
    assert result['agent_blocks'] == ['DO NOT TRANSFER']
    assert dispatch.call_args.kwargs['arguments']['mode'] == 'full'
