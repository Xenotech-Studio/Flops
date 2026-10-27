"""The product circuit breaker survives recovery and lands a normal final reply."""
import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.conversation_system.tool_repeat_guard import repeated_tail_tool
from agent.conversation_system.flops_runner import FlopsRunner
from agent.conversation_system import flops_runner as module
from flops_agent import RunStatus
from flops_agent.entities.events import TextDelta

RUN = 'test-repeat-run'


def step(arguments='{"a":1,"b":2}', *, name='poll', text=None, run_id=RUN):
    return [
        {'role': 'assistant', 'run_id': run_id, 'content': text,
         'tool_calls': [{'id': 'test-call', 'function': {'name': name, 'arguments': arguments}}]},
        {'role': 'tool', 'run_id': run_id, 'tool_call_id': 'test-call', 'content': 'ok'},
    ]


def runner(messages):
    r = FlopsRunner.__new__(FlopsRunner)
    r._init_chat_state()
    r.chat_messages = messages
    r.chat_run_id = RUN
    r.had_tools = True
    r.emit = AsyncMock()
    return r


def test_nine_continue_ten_stop():
    r = runner(step() * 9)
    assert asyncio.run(r.should_continue()) is True
    r.emit.assert_not_called()
    r.chat_messages.extend(step())
    assert asyncio.run(r.should_continue()) is False
    assert r.assistant_text == '工具 poll 已连续调用 10 次无进展，已自动暂停，回复可继续'
    assert isinstance(r.emit.call_args.args[0], TextDelta)


def test_argument_order_normalizes_but_changed_value_resets():
    assert repeated_tail_tool(step() * 9 + step('{"b":2, "a":1}'), RUN) == 'poll'
    assert repeated_tail_tool(step() * 9 + step('{"a":1,"b":3}'), RUN) is None
    assert repeated_tail_tool(step() * 9 + step('{"a":1,"b":3}') * 10, RUN) == 'poll'
    assert repeated_tail_tool(step('{"a":"x"}') * 9 + step('{"a":"x "}'), RUN) is None


def test_reconstructed_runner_counts_persisted_tail():
    original = runner(step() * 9)
    assert asyncio.run(original.should_continue()) is True
    restored = runner(json.loads(json.dumps(original.chat_messages)))
    restored.chat_messages.extend(step())
    assert asyncio.run(restored.should_continue()) is False


def test_visible_text_breaks_polling_sequence():
    # Literal uninterrupted tail: explanatory text between polls resets it.
    assert repeated_tail_tool(step(text='still waiting') * 20, RUN) is None
    assert repeated_tail_tool(step() * 9 + [
        {'role': 'assistant', 'run_id': RUN, 'content': 'progress'}
    ] + step(), RUN) is None
    # Text precedes the tool calls in its own message: this one + nine = ten.
    assert repeated_tail_tool(step(text='start') + step() * 9, RUN) == 'poll'


@pytest.mark.parametrize('boundary', [
    {'role': 'user', 'run_id': RUN, 'content': 'continue'},
    {'role': 'user', 'run_id': RUN, 'isMeta': True, 'content': 'event'},
    {'role': 'assistant', 'run_id': 'other-run', 'tool_calls': []},
])
def test_message_and_run_boundaries(boundary):
    assert repeated_tail_tool(step() * 9 + [boundary] + step(), RUN) is None
    assert repeated_tail_tool(step(run_id='other-run') * 9 + step(), RUN) is None
    assert repeated_tail_tool(step() * 10, '') is None


def test_alternating_tools_or_arguments_do_not_trip():
    assert repeated_tail_tool((step(name='list') + step(name='close')) * 20, RUN) is None
    assert repeated_tail_tool((step('{"op":"list"}') + step('{"op":"close"}')) * 20, RUN) is None


def test_parallel_calls_count_in_call_order():
    messages = step()
    messages[0]['tool_calls'] *= 10
    assert repeated_tail_tool(messages, RUN) == 'poll'
    messages[0]['tool_calls'][-1] = {'function': {'name': 'different', 'arguments': '{}'}}
    assert repeated_tail_tool(messages, RUN) is None


def test_malformed_arguments_do_not_crash():
    assert repeated_tail_tool(step('not json') * 10, RUN) is None


def test_normal_ending_persists_one_visible_assistant(monkeypatch):
    # Real framework ending -> real product on_loop_end/_finish_run; only I/O
    # and auxiliary model work are replaced. Root conftest isolates databases.
    history = step() * 10
    r = runner(copy.deepcopy(history))
    r.suspend_marker = None
    r.stopped_reason = ''
    r.reply_rescue = None
    r.user_id = 'test-repeat-user'
    r.conversation_id = 'test-repeat-conversation'
    r.request_id = 'test-repeat-request'
    r.keys = None
    r.session = SimpleNamespace(meta={}, messages=r.chat_messages)
    r.runtime = SimpleNamespace(database=MagicMock())
    r.runtime.database.load_meta.return_value = {}
    writes = []
    monkeypatch.setattr(module, '_kernel_sync_session', lambda *a, **k: writes.append(copy.deepcopy(r.session.messages)))
    monkeypatch.setattr(module, 'should_run_title_agent', lambda *a: False)
    monkeypatch.setattr(module, 'refresh_conversation_summary_after_turn', AsyncMock())
    monkeypatch.setattr(module, 'patch_conversation_root_meta', lambda *a, **k: None)
    r.last_call_meta = {'model': 'test-model'}
    r.reasoning_text = 'previous tool reasoning'
    assert asyncio.run(r.ending_after_step(True)) is RunStatus.DONE
    assert len(r.chat_messages) == len(history) + 1
    assert r.chat_messages[:-1] == history
    notice = r.chat_messages[-1]
    assert notice == {'role': 'assistant', 'run_id': RUN, 'content': r.assistant_text}
    assert writes[-1][-1] == notice
    assert sum(isinstance(call.args[0], TextDelta) for call in r.emit.call_args_list) == 1
    assert r.final_messages[-1] == notice
