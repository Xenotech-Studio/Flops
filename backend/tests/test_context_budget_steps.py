"""Request rebuilding checks budgets without replaying the previous tool step."""
from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.conversation_system import flops_runner
from test_llm_request_log_switch import capture


def test_summary_pointer_and_records_refresh_together(capture):
    make_runner, _build, _writes = capture
    runner = make_runner('context_refresh_test', {
        'active_context_summary_id': 'old', 'context_summaries': [{'id': 'old'}],
    })
    messages = [{'role': 'user', 'content': 'in-memory arrival'}]
    runner.session.meta['messages'] = messages
    runner.runtime.database = SimpleNamespace(load_meta=lambda *a, **kw: {
        'active_context_summary_id': 'new', 'context_summaries': [{'id': 'new'}],
        'messages': [{'role': 'user', 'content': 'outdated snapshot'}],
    })
    runner._refresh_meta_from_database()
    assert runner.session.meta['active_context_summary_id'] == 'new'
    assert runner.session.meta['context_summaries'] == [{'id': 'new'}]
    assert runner.session.meta['messages'] is messages


def test_incomplete_summary_refresh_keeps_previous_valid_pair(capture):
    make_runner, _build, _writes = capture
    runner = make_runner('context_torn_refresh_test', {
        'active_context_summary_id': 'old', 'context_summaries': [{'id': 'old'}],
    })
    runner.runtime.database = SimpleNamespace(load_meta=lambda *a, **kw: {
        'active_context_summary_id': 'new', 'context_summaries': [{'id': 'old'}],
        'opened_tool_packages': ['/tools/example'],
    })
    runner._refresh_meta_from_database()
    assert runner.session.meta['active_context_summary_id'] == 'old'
    assert runner.session.meta['context_summaries'] == [{'id': 'old'}]
    assert runner.session.meta['opened_tool_packages'] == ['/tools/example']


def test_context_check_runs_again_after_a_tool_result(capture, monkeypatch):
    make_runner, build, _writes = capture
    runner = make_runner('context_each_step_test', {})
    from agent.conversation_system.data.conversation import save_conversation
    save_conversation({'id': runner.conversation_id, 'user_id': runner.user_id})
    runner.main_model_for_compress = runner.model_for_user
    runner.chat_messages = [{'role': 'user', 'content': 'start'}]
    checked = []
    async def drain(meta, model, **kw):
        checked.append(deepcopy(meta['messages']))
    runner._await_compaction_pre_loop = drain
    runner._schedule_compaction_pre_loop = AsyncMock()
    monkeypatch.setattr(flops_runner, 'repair_stale_context_summary', lambda *a, **kw: False)
    build(runner)
    runner.chat_messages += [
        {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'done-call', 'type': 'function',
            'function': {'name': 'subagent_continue', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'done-call', 'content': 'already started'},
    ]
    runner.step += 1
    build(runner)
    assert [len(history) for history in checked] == [1, 3]
    assert checked[-1][-1]['content'] == 'already started'


def test_final_wire_retries_without_optional_backfill(capture, monkeypatch):
    make_runner, build, _writes = capture
    runner = make_runner('context_backfill_budget_test', {})
    attempts = []
    completed_tool = {'role': 'tool', 'tool_call_id': 'done-call', 'content': 'already started'}
    async def project():
        attempts.append(runner._context_backfill)
        runner._context_projection_tokens = 100
        return [{'role': 'system', 'content': 'summary'},
                {'role': 'user', 'content': 'older text ' * 2000 if runner._context_backfill else 'recent'},
                dict(completed_tool)]
    runner.project_messages = project
    monkeypatch.setattr(flops_runner, 'context_wire_safe_tokens', lambda _: 500)
    result = build(runner)
    assert attempts == [True, False]
    assert sum(msg == completed_tool for msg in result['messages']) == 1
    assert runner._last_context_token_estimate['estimate_total'] <= 500


def test_unresolved_overflow_is_bounded_and_does_not_send(capture, monkeypatch):
    make_runner, build, _writes = capture
    runner = make_runner('context_overflow_test', {})
    runner.main_model_for_compress = runner.model_for_user
    runner._prepare_context_for_request = AsyncMock()
    runner._await_compaction_pre_loop = AsyncMock()
    attempts = []
    async def project():
        attempts.append(runner._context_backfill)
        runner._context_projection_tokens = 100
        return [{'role': 'user', 'content': 'oversize ' * 20000}]
    runner.project_messages = project
    monkeypatch.setattr(flops_runner, 'context_wire_safe_tokens', lambda _: 500)
    with pytest.raises(flops_runner.PreflightError, match='超出安全预算'):
        build(runner)
    assert attempts == [True, False, False]
    runner._await_compaction_pre_loop.assert_awaited_once()


def test_failure_while_recovering_known_overflow_cannot_fail_open(capture, monkeypatch):
    make_runner, build, _writes = capture
    runner = make_runner('context_retry_failure_test', {})
    async def project():
        if not runner._context_backfill:
            raise ValueError('projection unavailable')
        return [{'role': 'user', 'content': 'oversize ' * 20000}]
    runner.project_messages = project
    monkeypatch.setattr(flops_runner, 'context_wire_safe_tokens', lambda _: 500)
    with pytest.raises(flops_runner.PreflightError, match='无法验证最终请求预算'):
        build(runner)
