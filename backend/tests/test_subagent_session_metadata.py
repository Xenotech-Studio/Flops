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
        '_executor_record_key': lambda user, device: f'local_executor:{user}:{device}',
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


def test_agy_metadata_projects_model_and_falls_back_to_session_record_without_blocks():
    redis = Mock()
    redis.exists.return_value = True
    redis.get.return_value = json.dumps({'capabilities': ['executor.agy.agent', 'executor.subagent.metadata.v1']})
    dispatch = AsyncMock(return_value={
        'ok': True, 'session_id': '50faaee9-257e-4648-af42-7bb29e0f328c',
        'title': 'AGY标题', 'title_status': 'available', 'title_source': 'flops.explicit_title',
        'model': 'gemini-4-carbon-medium', 'model_source': 'agy.transcript.model',
        'blocks': ['DO NOT TRANSFER'],
    })
    module = functions('server.py', ['get_executor_subagent_view', 'get_executor_subagent_metadata'], {
        'app': SimpleNamespace(post=lambda *a, **kw: lambda f: f),
        'Depends': lambda f: None, 'get_current_user_id': lambda: 'test-user',
        'HTTPException': HTTPException, 'redis_client_user': redis,
        '_resolve_executor_id': lambda *a: {'ok': True, 'device_id': 'test-device'},
        '_executor_online_state': lambda data: {'online': True},
        '_executor_record_key': lambda user, device: f'local_executor:{user}:{device}',
        'SUBAGENT_TYPES': {'agy': {'capability': 'executor.agy.agent'}},
        '_subagent_translate_to_executor': lambda tool, args: ('local_agy_agent_get_session', args),
        '_send_run_tool_and_wait_stream': dispatch,
        'get_subagent_session': lambda *a: {'model': 'fallback-model'},
    })
    result = asyncio.run(module.get_executor_subagent_metadata(
        'test-parent',
        {'session_id': '50faaee9-257e-4648-af42-7bb29e0f328c', 'agent_type': 'agy', 'device_id': 'test-device'},
        'test-user',
    ))
    assert result['model'] == 'gemini-4-carbon-medium'
    assert result['model_source'] == 'agy.transcript.model'
    assert 'blocks' not in result and 'agent_blocks' not in result
    dispatch.return_value = {'ok': True, 'session_id': '50faaee9-257e-4648-af42-7bb29e0f328c', 'title_status': 'not_found'}
    fallback = asyncio.run(module.get_executor_subagent_metadata(
        'test-parent',
        {'session_id': '50faaee9-257e-4648-af42-7bb29e0f328c', 'agent_type': 'agy', 'device_id': 'test-device'},
        'test-user',
    ))
    assert fallback['model'] == 'fallback-model'
    assert fallback['model_source'] == 'flops.subagent_session.model'


def test_agy_executor_subagent_view_returns_normalized_agent_blocks_and_metadata():
    redis = Mock()
    redis.exists.return_value = True
    redis.get.return_value = json.dumps({'capabilities': ['executor.agy.agent', 'executor.subagent.metadata.v1']})
    dispatch = AsyncMock(return_value={
        'ok': True, 'running': True, 'session_id': '50faaee9-257e-4648-af42-7bb29e0f328c',
        'model': 'gemini-4-neon-high', 'prompt_preview': 'AGY prompt',
        'content_source': 'agy.acp.live',
        'blocks': [
            {'type': 'thinking', 'content': 'Checking files'},
            {'type': 'tool', 'tool_name': 'read_file', 'status': 'completed', 'arguments': '{"Path":"/a"}', 'result': {'stdout': 'ok', 'success': True}},
            {'type': 'text', 'content': 'All done'},
        ],
    })
    module = functions('server.py', ['get_executor_subagent_view', 'get_executor_subagent_metadata'], {
        'app': SimpleNamespace(post=lambda *a, **kw: lambda f: f),
        'Depends': lambda f: None, 'get_current_user_id': lambda: 'test-user',
        'HTTPException': HTTPException, 'redis_client_user': redis,
        '_resolve_executor_id': lambda *a: {'ok': True, 'device_id': 'test-device'},
        '_executor_online_state': lambda data: {'online': True},
        '_executor_record_key': lambda user, device: f'local_executor:{user}:{device}',
        'SUBAGENT_TYPES': {'agy': {'capability': 'executor.agy.agent'}},
        '_subagent_translate_to_executor': lambda tool, args: ('local_agy_agent_get_session', args),
        '_send_run_tool_and_wait_stream': dispatch,
    })
    result = asyncio.run(module.get_executor_subagent_view(
        'test-parent',
        {'session_id': '50faaee9-257e-4648-af42-7bb29e0f328c', 'agent_type': 'agy', 'device_id': 'test-device'},
        'test-user',
    ))
    assert result['ok'] is True
    assert result['agent_type'] == 'agy'
    assert result['running'] is True
    assert result['content_source'] == 'agy.acp.live'
    assert len(result['agent_blocks']) == 3
    assert dispatch.call_args.kwargs['tool_name'] == 'local_agy_agent_get_session'
    assert dispatch.call_args.kwargs['arguments']['mode'] == 'full'
