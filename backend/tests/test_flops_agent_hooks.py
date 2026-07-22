"""Unit tests for server.py ``_FlopsAgentHooks`` lifecycle methods.

server.py can't be imported standalone (it reads key files at module load), so
we extract the ``_FlopsAgentHooks`` class *source* and exec it in a controlled
namespace: real kernel types (flops_agent.hooks / events / context), and every
server-helper free name auto-stubbed as a MagicMock.  That exercises the actual
method source without importing the whole product.

Run: ``python3 backend/tests/test_flops_agent_hooks.py`` (or via pytest).
"""
import ast
import asyncio
import builtins
import json
import os
import sys
from datetime import datetime
from unittest.mock import MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(_HERE, "..")
_SERVER = os.path.join(_BACKEND, "..", "server.py")
sys.path.insert(0, _BACKEND)

from flops_agent import events as _ev  # noqa: E402
from flops_agent.context import AgentContext  # noqa: E402
from flops_agent.hooks import (  # noqa: E402
    NoOpHooks, ToolGate, ToolAction, StepPlan, StepAction, TurnDecision, TurnAction,
    InteractionAction, InteractionPlan, _UNSET as _HOOKS_UNSET,
)


def _load_flops_hooks_class():
    """Extract `_FlopsAgentHooks` from server.py and exec it with stubs."""
    src = open(_SERVER, encoding="utf-8").read()
    tree = ast.parse(src)
    cls = next(n for n in tree.body
               if isinstance(n, ast.ClassDef) and n.name == "_FlopsAgentHooks")
    class_src = ast.get_source_segment(src, cls)

    # names bound inside the class (defs) + kernel/base names we provide for real
    provided = {
        "NoOpHooks": NoOpHooks, "ToolGate": ToolGate, "ToolAction": ToolAction,
        "StepPlan": StepPlan, "StepAction": StepAction,
        "TurnDecision": TurnDecision, "TurnAction": TurnAction,
        "_ev": _ev, "AgentContext": AgentContext,
        "json": json, "datetime": datetime, "asyncio": asyncio,  # real stdlib
        "InteractionAction": InteractionAction, "InteractionPlan": InteractionPlan,
        "_INTERACT_UNSET": _HOOKS_UNSET,
    }
    ns: dict = dict(provided)
    ns["__name__"] = "flops_hooks_under_test"

    # auto-stub every remaining free global the class references
    class _Load(ast.NodeVisitor):
        def __init__(self): self.names = set()
        def visit_Name(self, n):
            if isinstance(n.ctx, ast.Load):
                self.names.add(n.id)
    lv = _Load(); lv.visit(cls)
    for name in lv.names:
        if name in ns or name in dir(builtins):
            continue
        ns[name] = MagicMock(name=name)

    exec(compile(class_src, "<_FlopsAgentHooks>", "exec"), ns)
    return ns["_FlopsAgentHooks"], ns


_FlopsAgentHooks, _NS = _load_flops_hooks_class()


def _run(coro):
    return asyncio.run(coro)


def _ctx(**scratch):
    c = AgentContext(user_id="u1", conversation_id="c1", request_id="r1",
                     messages=[], llm_messages=[])
    c.scratch.update(scratch)
    return c


# ── 已迁入 FlopsRunner 的钩子体：直接测真模块（可 import，无需 AST 抽取）────
import conversation_system.flops_runner as _frmod  # noqa: E402
from conversation_system.flops_runner import FlopsRunner  # noqa: E402


def _mk_runner():
    """裸 FlopsRunner（绕过 __init__）：被测的 _h_* 帧发射方法只用 ctx，不触
    runtime/session/run。"""
    r = FlopsRunner.__new__(FlopsRunner)
    r.hooks = None
    r.scratch = {}
    r.request_id = "r1"
    return r


# ─────────────────────────────────────────────────────────────────────────────
#  finalize
# ─────────────────────────────────────────────────────────────────────────────

def test_finalize_delegates_to_run_hooks():
    hooks = _FlopsAgentHooks()
    run_hooks = MagicMock()
    conv = {"id": "c1"}
    msgs = [{"role": "user", "content": "hi"}]
    ctx = _ctx(
        run_hooks=run_hooks,
        final_conversation=conv,
        final_messages=msgs,
        bound_agent="agent_x",
        model_for_user="gpt-x",
        chat_run_id="run_9",
    )
    _run(hooks.finalize(ctx, "stop"))

    run_hooks.schedule_memory_steward_post_loop.assert_called_once()
    kw = run_hooks.schedule_memory_steward_post_loop.call_args.kwargs
    assert kw["final_conversation"] is conv
    assert kw["final_messages"] is msgs
    assert kw["bound_agent"] == "agent_x"
    assert kw["model_for_user"] == "gpt-x"
    assert kw["chat_run_id"] == "run_9"
    assert "_extract_text_from_message_content" in kw
    print("test_finalize_delegates_to_run_hooks OK")


def test_finalize_noop_without_run_hooks():
    hooks = _FlopsAgentHooks()
    # missing run_hooks → no crash, nothing scheduled
    _run(hooks.finalize(_ctx(final_conversation={}, final_messages=[]), "stop"))
    # missing final state → no crash
    _run(hooks.finalize(_ctx(run_hooks=MagicMock()), "stop"))
    print("test_finalize_noop_without_run_hooks OK")


# ─────────────────────────────────────────────────────────────────────────────
#  build_request
# ─────────────────────────────────────────────────────────────────────────────

def _stub(**kw):
    """Override auto-stubbed server helpers in the exec namespace."""
    _NS.update(kw)


_BR_STUBS = dict(
    _maybe_apply_dashscope_context_cache=lambda msgs, m: msgs,
    wire_assistant_messages_for_model=lambda m, msgs: msgs,
    _strip_image_url_parts_for_nonvision_model=lambda msgs, m: msgs,
    _balance_tool_calls_for_wire=lambda msgs: msgs,
    _write_llm_request_log=lambda **k: None,
    stream_extra_kwargs_for_usage=lambda m: {},
    _get_model_vision_capabilities=lambda m: {},
    thinking_kwargs_smart=lambda m, **k: {},
    default_thinking_strength_for_model=lambda m, measured=None: "off",
    get_time_offset=lambda t: "0.0s",
)


def test_build_request_builds_completion_kw():
    _stub(**_BR_STUBS,
          _vision_multimodal_step0_should_omit_tools=lambda step, msgs: False,
          _get_litellm_model_and_kwargs=lambda m: (m, {"temperature": 0.5}))
    hooks = _FlopsAgentHooks()
    marks = []
    tools = [{"type": "function", "function": {"name": "t"}}]
    ctx = _ctx(
        model_for_user="gpt-x",
        available_tools=tools,
        msgs_before_context_cache=[{"role": "user", "content": "hi"}],
        request_start_time=0.0,
        mark_timing=marks.append,
    )
    ctx.step = 0
    kw = _run(hooks.build_request(ctx))
    assert kw["model"] == "gpt-x"
    assert kw["stream"] is True
    assert kw["messages"] == [{"role": "user", "content": "hi"}]
    assert kw["temperature"] == 0.5
    assert kw["tools"] is tools
    assert ctx.scratch["omit_tools_for_vision"] is False
    assert ctx.scratch["call_messages"] == [{"role": "user", "content": "hi"}]
    assert ctx.scratch["request_params"]["model"] == "gpt-x"
    assert marks == ["completion_kw_built"]  # timing marker fired once
    print("test_build_request_builds_completion_kw OK")


def test_build_request_omits_tools_for_vision_step0():
    _stub(**_BR_STUBS,
          _vision_multimodal_step0_should_omit_tools=lambda step, msgs: True,
          _get_litellm_model_and_kwargs=lambda m: (m, {}))
    hooks = _FlopsAgentHooks()
    ctx = _ctx(model_for_user="gpt-v", available_tools=[{"x": 1}],
               msgs_before_context_cache=[{"role": "user", "content": "img"}],
               request_start_time=0.0)
    ctx.step = 0
    kw = _run(hooks.build_request(ctx))
    assert "tools" not in kw  # vision step-0 omits tools
    assert ctx.scratch["omit_tools_for_vision"] is True
    print("test_build_request_omits_tools_for_vision_step0 OK")


# ─────────────────────────────────────────────────────────────────────────────
#  build_assistant_message
# ─────────────────────────────────────────────────────────────────────────────

from types import SimpleNamespace as _SN


def test_build_assistant_message_text_only():
    hooks = _FlopsAgentHooks()
    ctx = _ctx(chat_run_id="run1", reasoning_started_ts=1.0, reasoning_ended_ts=2.5,
               last_call_meta={"model": "x"})
    d = _run(hooks.build_assistant_message("hello", "thinking", [], ctx))
    assert d == {
        "role": "assistant", "content": "hello", "run_id": "run1",
        "reasoning_content": "thinking", "reasoning_seconds": 1.5,
        "metadata": {"llm": {"model": "x"}},
    }
    assert list(d) == ["role", "content", "run_id", "reasoning_content",
                       "reasoning_seconds", "metadata"]  # key order
    print("test_build_assistant_message_text_only OK")


def test_build_assistant_message_empty_text_is_empty_string():
    hooks = _FlopsAgentHooks()
    d = _run(hooks.build_assistant_message("", "", [], _ctx(chat_run_id="r")))
    assert d == {"role": "assistant", "content": "", "run_id": "r"}  # "" not None
    print("test_build_assistant_message_empty_text_is_empty_string OK")


def test_build_assistant_message_tool_calls():
    hooks = _FlopsAgentHooks()
    tc = _SN(id="c1", type="function", function=_SN(name="add", arguments='{"a":1}'))
    d = _run(hooks.build_assistant_message("", "", [tc], _ctx(chat_run_id="run1")))
    assert d == {
        "role": "assistant", "content": None,  # None (not "") on the tool_calls path
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "add", "arguments": '{"a":1}'}}],
        "run_id": "run1",
    }
    assert list(d) == ["role", "content", "tool_calls", "run_id"]  # key order
    print("test_build_assistant_message_tool_calls OK")


def test_build_assistant_message_tool_calls_keep_text():
    hooks = _FlopsAgentHooks()
    tc = _SN(id="c1", type="function", function=_SN(name="t", arguments="{}"))
    d = _run(hooks.build_assistant_message("some text", "", [tc], _ctx(chat_run_id="r")))
    assert d["content"] == "some text"
    assert d["tool_calls"][0]["function"]["name"] == "t"
    print("test_build_assistant_message_tool_calls_keep_text OK")


# ─────────────────────────────────────────────────────────────────────────────
#  on_turn_end
# ─────────────────────────────────────────────────────────────────────────────

def test_on_turn_end_drain_continues_and_emits():
    # 契约变更（kernel flip）：SSE builder 经 scratch 注入（task_event_sse），
    # 不再引用模块级闭包名（那是 generate_response 内的闭包，模块级并不存在）。
    hooks = _FlopsAgentHooks()
    run_hooks = MagicMock()
    run_hooks.try_drain_at_turn_end.return_value = ["e1", "e2"]
    ctx = _ctx(run_hooks=run_hooks, conversation={}, assistant_message="hi",
               reasoning_message_content="",
               task_event_sse=lambda te: f"data: te:{te}\n\n")
    dec = _run(hooks.on_turn_end(ctx))
    assert dec.action is TurnAction.CONTINUE
    assert ctx.drain_events() == ["data: te:e1\n\n", "data: te:e2\n\n"]
    print("test_on_turn_end_drain_continues_and_emits OK")


def test_on_turn_end_send_queue_continues():
    hooks = _FlopsAgentHooks()
    run_hooks = MagicMock()
    run_hooks.try_drain_at_turn_end.return_value = []   # nothing drained
    ctx = _ctx(run_hooks=run_hooks, conversation={}, assistant_message="hi",
               try_continue_with_send_queue=lambda a, r: {"trigger": 1},
               send_queue_trigger_sse=lambda t: f"data: sq:{t}\n\n")
    dec = _run(hooks.on_turn_end(ctx))
    assert dec.action is TurnAction.CONTINUE
    assert ctx.drain_events() == ["data: sq:{'trigger': 1}\n\n"]
    print("test_on_turn_end_send_queue_continues OK")


def test_on_turn_end_no_work_is_auto():
    hooks = _FlopsAgentHooks()
    run_hooks = MagicMock()
    run_hooks.try_drain_at_turn_end.return_value = None
    ctx = _ctx(run_hooks=run_hooks, conversation={}, assistant_message="hi",
               try_continue_with_send_queue=lambda a, r: None)
    dec = _run(hooks.on_turn_end(ctx))
    assert dec.action is TurnAction.AUTO
    assert dec.should_continue(had_tools=True) is True    # tools dispatched → continue
    assert dec.should_continue(had_tools=False) is False  # no tools → finish
    assert ctx.drain_events() == []
    print("test_on_turn_end_no_work_is_auto OK")


# ─────────────────────────────────────────────────────────────────────────────
#  on_cancelled
# ─────────────────────────────────────────────────────────────────────────────

def test_on_cancelled_appends_mark_and_persists():
    r = _mk_runner()
    run_hooks = MagicMock()
    conv = {"id": "c1"}
    ctx = _ctx(run_hooks=run_hooks, conversation=conv)
    _run(r._h_on_cancelled(ctx))
    assert ctx.messages == [{"role": "assistant", "content": "[用户手动打断回复]"}]
    assert ctx.llm_messages == [{"role": "assistant", "content": "[用户手动打断回复]"}]
    run_hooks.persist_after_interrupt.assert_called_once_with(conv, ctx.messages)
    print("test_on_cancelled_appends_mark_and_persists OK")


def test_on_cancelled_noop_persist_without_run_hooks():
    r = _mk_runner()
    ctx = _ctx()  # no run_hooks
    _run(r._h_on_cancelled(ctx))  # marks appended, no persist, no crash
    assert len(ctx.messages) == 1 and len(ctx.llm_messages) == 1
    print("test_on_cancelled_noop_persist_without_run_hooks OK")


def test_on_cancelled_prefers_cancel_snapshot_when_mid_stream():
    """流中被打断（有已累积正文）→ 走 persist_cancel_snapshot，不补打断尾注。"""
    r = _mk_runner()
    called = {"n": 0}
    ctx = _ctx(persist_cancel_snapshot=lambda: called.__setitem__("n", called["n"] + 1),
               assistant_message="半截")
    _run(r._h_on_cancelled(ctx))
    assert called["n"] == 1 and ctx.messages == []
    print("test_on_cancelled_prefers_cancel_snapshot_when_mid_stream OK")


# ─────────────────────────────────────────────────────────────────────────────
#  before_step
# ─────────────────────────────────────────────────────────────────────────────

import json as _json
import types as _types

_FIXED_UUID = _types.SimpleNamespace(uuid4=lambda: _types.SimpleNamespace(hex="0123456789abcdef"))


def test_before_step_proceeds_when_nothing_staged():
    hooks = _FlopsAgentHooks()
    dec = _run(hooks.before_step(_ctx(is_chat_v2=False)))
    assert dec.action is StepAction.PROCEED
    print("test_before_step_proceeds_when_nothing_staged OK")


def test_before_step_ask_bridge_skips_llm():
    _stub(uuid=_FIXED_UUID)
    hooks = _FlopsAgentHooks()
    qs = [{"question": "pick one", "options": ["a", "b"]}]
    ctx = _ctx(auto_ask_pending_questions=qs, is_chat_v2=False, chat_run_id="")
    dec = _run(hooks.before_step(ctx))
    assert dec.action is StepAction.SKIP_LLM
    assert len(dec.tool_calls) == 1
    tc = dec.tool_calls[0]
    assert tc["id"] == "call_0123456789ab_flops_auto_ask"
    assert tc["function"]["name"] == "ask_user_question"
    assert _json.loads(tc["function"]["arguments"]) == {"questions": qs}
    # synthetic assistant appended to both message lists; scratch consumed
    assert ctx.messages[-1]["tool_calls"] == [tc]
    assert ctx.llm_messages[-1] is ctx.messages[-1]
    assert ctx.scratch["auto_ask_pending_questions"] is None
    assert ctx.scratch["resume_dispatch_only_this_step"] is True
    print("test_before_step_ask_bridge_skips_llm OK")


def test_before_step_subagent_continue_bridge():
    _stub(uuid=_FIXED_UUID, _format_ask_answers_for_subagent=lambda ans: f"answer:{ans}")
    hooks = _FlopsAgentHooks()
    ctx = _ctx(auto_continue_subagent={"agent_type": "cursor", "session_id": "sess_9",
                                       "answers": ["a"]}, is_chat_v2=False)
    dec = _run(hooks.before_step(ctx))
    assert dec.action is StepAction.SKIP_LLM
    tc = dec.tool_calls[0]
    assert tc["function"]["name"] == "subagent_continue"
    args = _json.loads(tc["function"]["arguments"])
    assert args == {"agent_type": "cursor", "session_id": "sess_9", "prompt": "answer:['a']"}
    assert ctx.scratch["auto_continue_subagent"] is None
    print("test_before_step_subagent_continue_bridge OK")


def test_before_step_phase5c_resume():
    _stub(redis_client_user=MagicMock(exists=lambda k: True, hgetall=lambda k: {}),
          _pending_tool_calls_key=lambda rid: f"pending:{rid}")
    hooks = _FlopsAgentHooks()
    tail = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "tc1", "type": "function",
                            "function": {"name": "local_exec_command", "arguments": "{}"}}]}
    ctx = _ctx(is_chat_v2=True, chat_run_id="run1")
    ctx.messages.append(tail)
    ctx.step = 0
    dec = _run(hooks.before_step(ctx))
    assert dec.action is StepAction.SKIP_LLM
    assert dec.tool_calls == tail["tool_calls"]  # dispatch the existing tail tool_calls
    assert ctx.scratch["resume_dispatch_only_this_step"] is True
    assert ctx.scratch["assistant_msg"]["role"] == "assistant"
    print("test_before_step_phase5c_resume OK")


# ─────────────────────────────────────────────────────────────────────────────
#  on_tool_executing / on_tool_result (dispatch lifecycle frames)
# ─────────────────────────────────────────────────────────────────────────────

def test_on_tool_executing_emits_tool_start_and_stream_open():
    r = _mk_runner()
    call = _SN(id="c1", function=_SN(name="local_exec_command", arguments='{"command":"ls"}'))
    ctx = _ctx(tool_args_text='{"command":"ls"}')
    _run(r._h_on_tool_executing(call, 2, ctx))
    evs = ctx.drain_events()
    assert len(evs) == 2
    assert evs[0].kind == "tool_start"
    assert evs[0].payload == {"type": "tool_start", "tool_name": "local_exec_command",
                              "arguments": '{"command":"ls"}', "index": 2}
    assert type(evs[1]).__name__ == "ToolResultDelta"
    assert evs[1].index == 2 and evs[1].delta == {"set": {}}
    print("test_on_tool_executing_emits_tool_start_and_stream_open OK")


def test_on_tool_result_emits_tool_call_done():
    _frmod.apply_cowriter_layout_after_flowdoc_tool = lambda *a: None
    _frmod.apply_coplanner_layout_after_flowtask_tool = lambda *a: None
    r = _mk_runner()
    call = _SN(id="c1", function=_SN(name="t", arguments="{}"))
    ctx = _ctx()
    _run(r._h_on_tool_result(call, {"ok": True}, 2, ctx))
    ev = ctx.drain_events()[0]
    assert ev.kind == "tool_call_done"
    assert ev.payload == {"type": "tool_call_done", "index": 2, "success": True}
    ctx2 = _ctx()
    _run(r._h_on_tool_result(call, {"error": "boom"}, 3, ctx2))  # error → success False
    assert ctx2.drain_events()[0].payload == {"type": "tool_call_done", "index": 3, "success": False}
    print("test_on_tool_result_emits_tool_call_done OK")


# ─────────────────────────────────────────────────────────────────────────────
#  telemetry & layout (on_loop_start / on_step_end / on_loop_end / on_tool_result
#  layout / build_request step_timings / on_event streaming timing)
# ─────────────────────────────────────────────────────────────────────────────

def test_on_loop_start_emits_context_projection():
    r = _mk_runner()
    ctx = _ctx(context_projection_l1={"a": 1})
    _run(r._h_on_loop_start(ctx))
    ev = ctx.drain_events()[0]
    assert ev.kind == "context_projection_l1"
    assert ev.payload == {"type": "context_projection_l1", "conversation_id": "c1",
                          "context_projection_l1": {"a": 1}}
    ctx2 = _ctx()  # nothing staged → no frame
    _run(r._h_on_loop_start(ctx2))
    assert ctx2.drain_events() == []
    print("test_on_loop_start_emits_context_projection OK")


def test_on_loop_end_emits_usage():
    r = _mk_runner()
    ctx = _ctx(final_conversation={"usage_stats": {"tokens": 10}, "usage_runs": [{"r": 1}]})
    _run(r._h_on_loop_end(ctx))
    ev = ctx.drain_events()[0]
    assert ev.kind == "usage"
    assert ev.payload == {"type": "usage", "usage_stats": {"tokens": 10},
                          "usage_run": {"r": 1}, "conversation_id": "c1"}
    ctx2 = _ctx(final_conversation={})  # no usage_stats → no frame
    _run(r._h_on_loop_end(ctx2))
    assert ctx2.drain_events() == []
    print("test_on_loop_end_emits_usage OK")


# （test_on_step_end_history_revision_and_vision 已删：基类 on_step_end 是死代码
#   —— _FlopsRunHooks.on_step_end 从不调 super、vision_inject_message 无生产写入点，
#   随方法一并移除。生产路径的步收尾语义由 FlopsRunner._h_on_step_end 承担，
#   经 finish_tool_step 闭包驱动，由 golden 端到端覆盖。）


def test_on_tool_result_emits_layout_frames():
    _frmod.apply_cowriter_layout_after_flowdoc_tool = lambda *a: {"type": "cowriter_layout", "cw": 1}
    _frmod.apply_coplanner_layout_after_flowtask_tool = lambda *a: None
    r = _mk_runner()
    call = _SN(id="c1", function=_SN(name="doc_read", arguments="{}"))
    ctx = _ctx(conversation={}, parsed_tool_args={})
    _run(r._h_on_tool_result(call, {"ok": True}, 0, ctx))
    evs = ctx.drain_events()
    assert [e.kind for e in evs] == ["tool_call_done", "cowriter_layout"]  # coplanner None → skipped
    assert evs[1].payload == {"type": "cowriter_layout", "cw": 1}
    print("test_on_tool_result_emits_layout_frames OK")


def test_build_request_emits_step_timings():
    _stub(**_BR_STUBS, _vision_multimodal_step0_should_omit_tools=lambda s, m: False,
          _get_litellm_model_and_kwargs=lambda m: (m, {}))
    hooks = _FlopsAgentHooks()
    ctx = _ctx(model_for_user="gpt-x", available_tools=[],
               msgs_before_context_cache=[{"role": "user", "content": "hi"}],
               request_start_time=0.0, step_timings={"t": 1}, chat_run_id="run1")
    ctx.step = 0
    _run(hooks.build_request(ctx))
    ev = ctx.drain_events()[0]
    assert ev.kind == "step_timings"
    assert ev.payload == {"type": "step_timings", "conversation_id": "c1",
                          "run_id": "run1", "timings": {"t": 1}}
    print("test_build_request_emits_step_timings OK")


def test_on_event_emits_streaming_timing():
    runner = _mk_runner()
    ctx = _ctx(chat_run_id="run1", timings_stream={"s": 1}, timings_final={"f": 2})
    r = _run(runner._h_on_event(_ev.ReasoningDelta("x"), ctx))
    assert type(r).__name__ == "ReasoningDelta"  # passthrough
    assert [e.kind for e in ctx.drain_events()] == ["step_timings_stream"]
    _run(runner._h_on_event(_ev.TextDelta("hi"), ctx))  # first text → final
    assert [e.kind for e in ctx.drain_events()] == ["step_timings_final"]
    print("test_on_event_emits_streaming_timing OK")


# ─────────────────────────────────────────────────────────────────────────────
#  after_execute / _block_wait (block-wait interaction)
# ─────────────────────────────────────────────────────────────────────────────

from flops_agent.hooks import InteractionAction, _UNSET as _IUNSET  # noqa: E402


def test_after_execute_ask_wait_when_not_suspend_mode():
    _stub(SUSPEND_RESUME_USER_INPUT=False)
    hooks = _FlopsAgentHooks()
    call = _SN(id="c1", function=_SN(name="ask_user_question", arguments="{}"))
    ctx = _ctx()
    plan = _run(hooks.after_execute(call, {"status": "presented", "questions": [{"q": 1}]}, 0, ctx))
    ev = ctx.drain_events()[0]
    assert ev.kind == "ask_user_question_required"
    assert ev.payload == {"type": "ask_user_question_required", "tool_name": "ask_user_question",
                          "index": 0, "questions": [{"q": 1}]}
    assert plan.action is InteractionAction.WAIT
    print("test_after_execute_ask_wait_when_not_suspend_mode OK")


def test_after_execute_ask_suspend_when_suspend_mode():
    _stub(SUSPEND_RESUME_USER_INPUT=True)
    hooks = _FlopsAgentHooks()
    call = _SN(id="c1", function=_SN(name="ask_user_question", arguments="{}"))
    ctx = _ctx()  # no bridge_subagent_ctx
    plan = _run(hooks.after_execute(call, {"status": "presented", "questions": [{"q": 1}]}, 0, ctx))
    assert plan.action is InteractionAction.SUSPEND
    assert plan.marker == {"kind": "ask_user_question", "tool_name": "ask_user_question",
                           "index": 0, "done": True}
    print("test_after_execute_ask_suspend_when_suspend_mode OK")


def test_after_execute_continue_for_normal_result():
    hooks = _FlopsAgentHooks()
    call = _SN(id="c1", function=_SN(name="get_weather", arguments="{}"))
    plan = _run(hooks.after_execute(call, {"temp": 21}, 0, _ctx()))
    assert plan.action is InteractionAction.CONTINUE
    print("test_after_execute_continue_for_normal_result OK")


def test_block_wait_keepalive_then_resolve():
    _stub(ASK_USER_QUESTION_WAIT_SECONDS=1800)
    hooks = _FlopsAgentHooks()
    n = {"c": 0}

    async def _poll():
        n["c"] += 1
        return {"status": "answered"} if n["c"] >= 3 else None

    ctx = _ctx(ask_poll=_poll, ask_keepalive=":ka\n\n", ask_poll_interval=0.0,
               ask_keepalive_every=0.0, ask_timeout=10.0)

    async def _drive():
        return [(ev, res) async for ev, res in hooks._block_wait(ctx, "ask")]

    out = _run(_drive())
    assert out[-1] == (None, {"status": "answered"})          # resolved
    assert any(ev == ":ka\n\n" and res is _IUNSET for ev, res in out)  # keepalive frames
    print("test_block_wait_keepalive_then_resolve OK")


def test_block_wait_timeout():
    _stub(ASK_USER_QUESTION_WAIT_SECONDS=1800)
    hooks = _FlopsAgentHooks()

    async def _poll():
        return None  # never resolves

    ctx = _ctx(ask_poll=_poll, ask_poll_interval=0.0, ask_keepalive_every=100.0,
               ask_timeout=0.0, ask_timeout_result={"status": "timeout"})

    async def _drive():
        return [(ev, res) async for ev, res in hooks._block_wait(ctx, "ask")]

    out = _run(_drive())
    assert out[-1] == (None, {"status": "timeout"})
    print("test_block_wait_timeout OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
