"""FlopsRunner 生命周期方法单测（原 _FlopsAgentHooks 测试）。

钩子类已整体退役（Run 统一第 9 步）：全部方法体住在可直接 import 的
conversation_system.flops_runner —— 不再需要历史上的 AST 抽取 + MagicMock
命名空间技巧。桩打在真模块属性上。

Run: ``python3 backend/tests/test_flops_agent_hooks.py`` (or via pytest).
"""
import asyncio
import json
import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(_HERE, "..")
sys.path.insert(0, _BACKEND)

from flops_agent.entities import events as _ev  # noqa: E402
from flops_agent.entities.contracts import TextStreamChunk  # noqa: E402
from flops_agent.engine.interaction import (  # noqa: E402
    Interaction, InteractionKind, StepPlan, ToolAction, ToolGate,
    TurnAction, TurnDecision, UNSET as _HOOKS_UNSET,
)




def _run(coro):
    return asyncio.run(coro)

def _reply(hooks, text, reasoning, tool_calls):
    """build_reply 是零参钩子：本步产出在 runner 的累积属性上。"""
    hooks.assistant_text, hooks.reasoning_text, hooks.tool_calls = text, reasoning, tool_calls
    return _run(hooks.build_reply())



_CUR_RUNNER = None  # 最近一次 _mk_runner 的产物；scratch 键已溶为实例属性（Phase B）

# 帧捕获：钩子现在经 self.emit(obj) 发帧（Commit 2 起，不再 ctx.emit 暂存）。裸 runner
# 的 emit 被替换为捕获到 _EMITTED；emitted() 读并清空（取代旧的 emitted()）。
import types as _types_cap  # noqa: E402
_EMITTED: list = []


async def _capture_emit(self, item):
    _EMITTED.append(item)


def emitted():
    out = list(_EMITTED)
    _EMITTED.clear()
    return out


def _ctx(**fields):
    """配置当前裸 runner 的一轮步态（身份 + 干净消息列表 + 传入字段），返回该 runner。
    钩子已是框架直接覆写（读 self），测试在同一 runner 实例上断言。

    ``conversation=X`` 测试词汇保留：conversation 别名已消灭（§5 第 4 步），
    实体是 ``session.meta`` —— 这里翻译成会话桩的 meta。"""
    from types import SimpleNamespace as _SN
    r = _CUR_RUNNER
    if r is not None:
        r._init_chat_state()
        r.user_id, r.conversation_id, r.request_id = "u1", "c1", "r1"
        r.step = 0
        r.chat_messages = []
        if not hasattr(r, "session") or isinstance(getattr(r, "session", None), type(None)):
            r.session = _SN(meta={}, messages=r.chat_messages, owner_id="u1",
                            session_id="c1", agent=None, external_id_field="_msg_id",
                            append=r.chat_messages.append)
        conv = fields.pop("conversation", None)
        if conv is not None:
            r.session.meta = conv
        for k, v in fields.items():
            setattr(r, k, v)
    return r


# ── 已迁入 FlopsRunner 的钩子体：直接测真模块（可 import，无需 AST 抽取）────
import agent.conversation_system.flops_runner as _frmod  # noqa: E402
from agent.conversation_system.flops_runner import FlopsRunner  # noqa: E402


def _mk_runner():
    """裸 FlopsRunner（绕过 __init__）：被测的框架钩子覆写只读 self，不触
    runtime/session/run。"""
    global _CUR_RUNNER
    r = FlopsRunner.__new__(FlopsRunner)
    r.scratch = {}
    r.request_id = "r1"
    r.step = 0
    r.reply_rescue = None            # 框架 Runner.__init__ 的静默救回状态（_mk_runner 绕过 __init__）
    r.reply_rescue_attempts = 0
    r.resuming = {}                  # 框架续派态（同上）
    r.stream_acc = None              # 框架活体 StreamAccumulator（同上）；各测试按需覆盖
    # 各测试按需覆盖。inbox 给一个空实现：框架默认 pending_input / pending_step_input
    # 会去 poll 它（产品那两个覆写已随 FlopsInbox 退役）。
    class _EmptyInbox:
        async def poll(self, session, boundary):
            return []
    r.runtime = _types_cap.SimpleNamespace(run_store=None, agent=None, inbox=_EmptyInbox())
    r.run = _types_cap.SimpleNamespace(id="run_test")
    r._init_chat_state()
    # emit → 捕获（不触 run/序列化）；每个 runner 一份干净捕获缓冲。
    r.emit = _types_cap.MethodType(_capture_emit, r)
    _EMITTED.clear()
    # drv_* 驱动层已消亡（钩子直调私有 helper）：触及重活 helper（_finish_run /
    # _persist_cancel_snapshot / pending_input…）的测试在实例上按需打桩，见各测试体。
    _CUR_RUNNER = r
    return r


def test_hard_compaction_drain_failure_is_not_swallowed(monkeypatch):
    """硬闸排空失败必须把最终 wire 标为需要 emergency guard。"""
    hooks = _mk_runner()
    hooks.user_id, hooks.conversation_id, hooks.conv_key = "u1", "c1", "conversation:u1:c1"
    hooks.primary_cc = hooks.tools_cc = 0
    hooks.primary_tok = hooks.tools_tok = 0

    async def _cannot_drain(**_kwargs):
        return False

    monkeypatch.setattr(_frmod, "await_context_compaction_if_past_hard_limit", _cannot_drain)
    _run(hooks._await_compaction_pre_loop({"messages": []}, "compshare-coding/deepseek-v4.1-flash"))
    assert hooks._context_hard_drain_failed is True


# ─────────────────────────────────────────────────────────────────────────────
#  finalize
# ─────────────────────────────────────────────────────────────────────────────

def test_finalize_remembers_on_done_with_final_state():
    """框架 drive() 调 finalize(status)：正常收束（DONE + on_loop_end 已落 final_*）
    → Agent.schedule_remember(session)；挂起/取消/半截轮不蒸馏。"""
    from flops_agent.engine.execution import RunStatus as _RS

    hooks = _mk_runner()
    hooks.final_conversation = {"id": "c1"}          # on_loop_end→finish_run 落的最终态
    hooks.final_messages = [{"role": "user", "content": "hi"}]
    agent = MagicMock()
    hooks.session = MagicMock(agent=None)
    hooks.runtime = MagicMock(agent=agent)
    hooks.chat_run_id = "run_9"
    _run(hooks.finalize(_RS.DONE))
    agent.schedule_remember.assert_called_once_with(hooks.session)
    assert hooks.session.last_run_id == "run_9"

    # 非 DONE（挂起/失败）不蒸馏
    agent.reset_mock()
    _run(hooks.finalize(_RS.SUSPENDED))
    agent.schedule_remember.assert_not_called()
    print("test_finalize_remembers_on_done_with_final_state OK")


def test_finalize_noop_without_final_state_or_agent():
    from flops_agent.engine.execution import RunStatus as _RS

    # 半截轮（final_* 为空，on_loop_end 未跑）→ 即便 DONE 也不蒸馏
    hooks = _mk_runner()   # _init_chat_state 置 final_conversation/final_messages = None
    hooks.runtime = MagicMock(agent=MagicMock())
    hooks.session = MagicMock(agent=None)
    _run(hooks.finalize(_RS.DONE))
    hooks.runtime.agent.schedule_remember.assert_not_called()
    # final state 齐但无 agent → 不炸
    hooks2 = _mk_runner()
    hooks2.final_conversation = {}
    hooks2.final_messages = []
    hooks2.session = MagicMock(agent=None)
    hooks2.runtime = MagicMock(agent=None)
    _run(hooks2.finalize(_RS.DONE))
    print("test_finalize_noop_without_final_state_or_agent OK")


# ─────────────────────────────────────────────────────────────────────────────
#  build_request
# ─────────────────────────────────────────────────────────────────────────────

def _br_stub_module(**over):
    """build_request 已迁 flops_runner._build_completion_kw：桩打在真模块属性上。"""
    stubs = dict(
        maybe_apply_dashscope_context_cache=lambda msgs, m: msgs,
        wire_assistant_messages_for_model=lambda m, msgs, **_kwargs: msgs,
        strip_image_url_parts_for_nonvision_model=lambda msgs, m: msgs,
        balance_tool_calls_for_wire=lambda msgs: msgs,
        write_llm_request_log=lambda **k: None,
        stream_extra_kwargs_for_usage=lambda m: {},
        get_model_vision_capabilities=lambda m: {},
        thinking_kwargs_smart=lambda m, **k: {},
        default_thinking_strength_for_model=lambda m, measured=None: "off",
        get_litellm_model_and_kwargs=lambda m: (m, {}),
    )
    stubs.update(over)
    for k, v in stubs.items():
        setattr(_frmod, k, v)


def test_build_request_builds_completion_kw():
    from agent.conversation_system.reply_recommendations import TOOL_SCHEMA

    _br_stub_module(get_litellm_model_and_kwargs=lambda m: (m, {"temperature": 0.5}))
    hooks = _mk_runner()
    marks = []
    tools = [{"type": "function", "function": {"name": "t"}}]
    ctx = _ctx(
        model_for_user="gpt-x",
        available_tools=tools,
        _step_system_content="sys",
        request_start_time=0.0,
        mark_timing=marks.append,
    )
    ctx.step = 0
    ctx.chat_messages.append({"role": "user", "content": "hi"})
    kw = _run(hooks._build_completion_kw())
    assert kw["model"] == "gpt-x"
    assert kw["stream"] is True
    # 本步 wire = 步顶 system + 现算投影（不再是步顶拍的快照）
    assert kw["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    assert kw["temperature"] == 0.5
    assert kw["tools"] == [*tools, TOOL_SCHEMA]
    assert hooks.available_tools is tools
    assert hooks.call_messages == kw["messages"]
    assert hooks.request_params["model"] == "gpt-x"
    assert marks == ["completion_kw_built"]  # timing marker fired once
    print("test_build_request_builds_completion_kw OK")


def test_prefill_rescue_retains_tool_capable_recommendation_prefix(monkeypatch):
    from agent.conversation_system import protected_reply, reply_recommendations

    _br_stub_module(get_litellm_model_and_kwargs=lambda m: (m, {}))
    runner = _mk_runner()
    _ctx(model_for_user="deepseek/fixture", _step_system_content="sys")
    runner.chat_messages.append({"role": "user", "content": "hi"})
    monkeypatch.setattr(protected_reply, "binding", lambda *_: None)
    initial = _run(runner._build_completion_kw())
    observe = initial.pop(reply_recommendations.WIRE_OBSERVER_KWARG)
    observe(initial)

    runner.reply_rescue = {
        "mode": "content_prefill", "prefix_text": "Answer: ", "flag": {"prefix": True},
        "drop_tools": True, "overrides": {"api_base": "https://test.invalid/beta"},
    }
    rescue = _run(runner._build_completion_kw())
    assert rescue["messages"][-1]["prefix"] is True
    assert "tools" not in rescue
    assert reply_recommendations.WIRE_OBSERVER_KWARG not in rescue

    answer = {"role": "assistant", "content": "Answer: OK"}
    closing = reply_recommendations.build_request(runner._recommendation_request, answer, "deepseek/fixture", 1)
    assert closing["messages"][:-2] == initial["messages"]
    assert closing["messages"][-2] == answer
    assert closing["tools"] == initial["tools"] == [reply_recommendations.TOOL_SCHEMA]
    assert closing.get("api_base") == initial.get("api_base")


# ─────────────────────────────────────────────────────────────────────────────
#  build_assistant_message
# ─────────────────────────────────────────────────────────────────────────────

from types import SimpleNamespace as _SN


def test_build_assistant_message_text_only():
    hooks = _mk_runner()
    ctx = _ctx(chat_run_id="run1", reasoning_started_ts=1.0, reasoning_ended_ts=2.5,
               last_call_meta={"model": "x"})
    d = _reply(hooks, "hello", "thinking", [])
    assert d == {
        "role": "assistant", "content": "hello", "run_id": "run1",
        "reasoning_content": "thinking", "reasoning_seconds": 1.5,
        "metadata": {"llm": {"model": "x"}},
    }
    assert list(d) == ["role", "content", "run_id", "reasoning_content",
                       "reasoning_seconds", "metadata"]  # key order
    print("test_build_assistant_message_text_only OK")


def test_build_assistant_message_empty_text_is_empty_string():
    hooks = _mk_runner()
    _ctx(chat_run_id="r")
    d = _reply(hooks, "", "", [])
    assert d == {"role": "assistant", "content": "", "run_id": "r"}  # "" not None
    print("test_build_assistant_message_empty_text_is_empty_string OK")


def test_build_assistant_message_tool_calls():
    hooks = _mk_runner()
    tc = _SN(id="c1", type="function", function=_SN(name="add", arguments='{"a":1}'))
    _ctx(chat_run_id="run1")
    d = _reply(hooks, "", "", [tc])
    assert d == {
        "role": "assistant", "content": None,  # None (not "") on the tool_calls path
        "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "add", "arguments": '{"a":1}'}}],
        "run_id": "run1",
    }
    assert list(d) == ["role", "content", "tool_calls", "run_id"]  # key order
    print("test_build_assistant_message_tool_calls OK")


def test_build_assistant_message_tool_calls_keep_text():
    hooks = _mk_runner()
    tc = _SN(id="c1", type="function", function=_SN(name="t", arguments="{}"))
    _ctx(chat_run_id="r")
    d = _reply(hooks, "some text", "", [tc])
    assert d["content"] == "some text"
    assert d["tool_calls"][0]["function"]["name"] == "t"
    print("test_build_assistant_message_tool_calls_keep_text OK")


# ─────────────────────────────────────────────────────────────────────────────
#  on_turn_end
# ─────────────────────────────────────────────────────────────────────────────

def test_on_turn_end_drain_continues_and_emits():
    # 契约变更（kernel flip）：SSE builder 经 scratch 注入（task_event_sse），
    # 不再引用模块级闭包名（那是 generate_response 内的闭包，模块级并不存在）。
    hooks = _mk_runner()
    hooks._drain_task_events_at_turn_end = AsyncMock(return_value=[{"id": "e1"}, {"id": "e2", "wake": False}])
    _orig_te = _frmod.task_event_injection_sse
    _frmod.task_event_injection_sse = lambda te: f"data: te:{te['id']}\n\n"
    try:
        ctx = _ctx(conversation={})
        dec = _run(hooks._turn_end())
    finally:
        _frmod.task_event_injection_sse = _orig_te
    assert dec.action is TurnAction.CONTINUE
    hooks._drain_task_events_at_turn_end = AsyncMock(return_value=[{"id": "quiet", "wake": False}])
    _frmod.task_event_injection_sse = lambda te: f"data: te:{te['id']}\n\n"
    try:
        assert _run(hooks._turn_end()).action is TurnAction.AUTO
    finally:
        _frmod.task_event_injection_sse = _orig_te
    assert emitted() == ["data: te:e1\n\n", "data: te:e2\n\n", "data: te:quiet\n\n"]
    print("test_on_turn_end_drain_continues_and_emits OK")


def test_on_turn_end_injection_continues():
    """收束点消费**穿插队列**（框架 pending_input 钩子）：原样 append + 续跑，
    绝不补造 assistant 轮（zombie bug 回归守卫）。

    这是「穿插消息在 agent 结束后丢失、下一轮才冒出来」的回归守卫：穿插原本只有
    工具步的间隔点会 drain，纯文本收尾步无人消费。待发队列**不**在此消费 ——
    它起新一轮（撤标后复查 spawn），故本处不再发 send_queue_trigger 帧。"""
    hooks = _mk_runner()
    hooks._drain_task_events_at_turn_end = AsyncMock(return_value=[])

    async def _fake_pending(self):
        return [{"role": "user", "content": "inject!", "arrival": "injection"}]

    hooks.pending_input = _types_cap.MethodType(_fake_pending, hooks)
    _orig_store = _frmod._conversation_store
    _frmod._conversation_store = MagicMock()
    try:
        ctx = _ctx(conversation={}, request_start_time=0.0)
        dec = _run(hooks._turn_end())
    finally:
        _frmod._conversation_store = _orig_store
    assert dec.action is TurnAction.CONTINUE
    assert hooks.chat_messages[-1]["content"] == "inject!"   # 原样 append（投影每次现算，无平行列表）
    # zombie 回归：投递不得补造任何 assistant 轮（历史上工具步末补空 assistant 落库）
    assert all(m.get("role") != "assistant" for m in hooks.chat_messages)
    # 帧形态与工具步间隔点投递一致：user_injection（内联进工作块），不是 send_queue_trigger
    frames = emitted()
    assert len(frames) == 1, frames
    assert isinstance(frames[0], _ev.ProductEvent)
    assert frames[0].payload["type"] == "user_injection"
    assert frames[0].payload["content"] == "inject!"
    assert frames[0].payload["arrival"] == "injection"
    print("test_on_turn_end_injection_continues OK")


def test_on_turn_end_injection_precedes_task_events():
    """优先级：穿插（用户显式「现在就要」）排在后台任务事件之前。"""
    hooks = _mk_runner()
    hooks._drain_task_events_at_turn_end = AsyncMock(return_value=[{"id": "e1"}])

    async def _fake_pending(self):
        return [{"role": "user", "content": "inject!", "arrival": "injection"}]

    hooks.pending_input = _types_cap.MethodType(_fake_pending, hooks)
    _orig_store = _frmod._conversation_store
    _frmod._conversation_store = MagicMock()
    try:
        ctx = _ctx(conversation={}, request_start_time=0.0)
        dec = _run(hooks._turn_end())
    finally:
        _frmod._conversation_store = _orig_store
    assert dec.action is TurnAction.CONTINUE
    # 穿插先落 —— 本轮不碰任务事件（它们留给下一个收束点）
    assert hooks.chat_messages[-1]["content"] == "inject!"
    hooks._drain_task_events_at_turn_end.assert_not_called()
    print("test_on_turn_end_injection_precedes_task_events OK")


def test_on_turn_end_no_work_is_auto():
    hooks = _mk_runner()
    hooks._drain_task_events_at_turn_end = AsyncMock(return_value=None)

    async def _fake_pending(self):
        return []

    hooks.pending_input = _types_cap.MethodType(_fake_pending, hooks)
    ctx = _ctx(conversation={})
    dec = _run(hooks._turn_end())
    assert dec.action is TurnAction.AUTO
    assert dec.should_continue(had_tools=True) is True    # tools dispatched → continue
    assert dec.should_continue(had_tools=False) is False  # no tools → finish
    assert emitted() == []
    print("test_on_turn_end_no_work_is_auto OK")


def test_should_continue_tool_step_skips_turn_end():
    """工具步末不进 _turn_end：turn 级队列（待发/turn-end task drain）只在真收束点
    消费 —— 该门禁是 zombie bug（工具步末消费待发队列 + 补空 assistant）的根除点。"""
    hooks = _mk_runner()
    ctx = _ctx()
    hooks.had_tools = True
    called = []

    async def _fake_turn_end(self):
        called.append(1)
        return TurnDecision.auto()

    hooks._turn_end = _types_cap.MethodType(_fake_turn_end, hooks)
    assert _run(hooks.should_continue()) is True
    assert not called                     # 工具步：直通续步，不触 turn 级投递
    hooks.had_tools = False
    assert _run(hooks.should_continue()) is False   # 收束点 + 无投递 → 结束
    assert called == [1]
    print("test_should_continue_tool_step_skips_turn_end OK")


# ─────────────────────────────────────────────────────────────────────────────
#  on_cancelled
# ─────────────────────────────────────────────────────────────────────────────

def test_on_cancelled_appends_mark_and_persists():
    r = _mk_runner()
    r._persist_after_interrupt = AsyncMock()
    conv = {"id": "c1"}
    ctx = _ctx(conversation=conv)
    _run(r.on_cancelled())
    assert ctx.chat_messages == [{"role": "assistant", "content": "[用户手动打断回复]"}]
    r._persist_after_interrupt.assert_called_once_with()
    print("test_on_cancelled_appends_mark_and_persists OK")


def test_on_cancelled_noop_persist_without_store():
    r = _mk_runner()
    ctx = _ctx()  # 未注入 conversation store：落库失败只记日志
    _run(r.on_cancelled())  # marks appended, no crash
    assert len(ctx.chat_messages) == 1
    print("test_on_cancelled_noop_persist_without_store OK")


def test_on_cancelled_prefers_cancel_snapshot_when_mid_stream():
    """流中被打断（有已累积正文，即框架活体 stream_acc 非空）→ 走 persist_cancel_snapshot，
    不补打断尾注。"""
    from flops_agent.engine.stream import StreamAccumulator

    r = _mk_runner()
    called = {"n": 0}

    async def _fake_persist_cancel_snapshot() -> None:
        called["n"] += 1

    r._persist_cancel_snapshot = _fake_persist_cancel_snapshot
    acc = StreamAccumulator()
    acc.text = "半截"
    ctx = _ctx(stream_acc=acc)
    _run(r.on_cancelled())
    assert called["n"] == 1 and ctx.chat_messages == []
    print("test_on_cancelled_prefers_cancel_snapshot_when_mid_stream OK")


# ─────────────────────────────────────────────────────────────────────────────
#  before_step
# ─────────────────────────────────────────────────────────────────────────────

import json as _json
import types as _types

_FIXED_UUID = _types.SimpleNamespace(uuid4=lambda: _types.SimpleNamespace(hex="0123456789abcdef"))


def test_before_step_proceeds_when_nothing_staged():
    hooks = _mk_runner()
    _ctx()
    dec = _run(hooks._plan_step_bridges())
    assert not dec.stop and not dec.skip_llm
    print("test_before_step_proceeds_when_nothing_staged OK")


def test_before_step_ask_bridge_skips_llm():
    _frmod.uuid = _FIXED_UUID
    hooks = _mk_runner()
    qs = [{"question": "pick one", "options": ["a", "b"]}]
    ctx = _ctx(auto_ask_pending_questions=qs, chat_run_id="")
    dec = _run(hooks._plan_step_bridges())
    assert dec.skip_llm
    assert len(dec.tool_calls) == 1
    tc = dec.tool_calls[0]
    assert tc["id"] == "call_0123456789ab_flops_auto_ask"
    assert tc["function"]["name"] == "ask_user_question"
    assert _json.loads(tc["function"]["arguments"]) == {"questions": qs}
    # 合成 assistant 落进历史；scratch 已消费
    assert ctx.chat_messages[-1]["tool_calls"] == [tc]
    assert hooks.auto_ask_pending_questions is None
    assert hooks.resume_dispatch_only_this_step is True
    print("test_before_step_ask_bridge_skips_llm OK")


def test_before_step_subagent_continue_bridge():
    _frmod.uuid = _FIXED_UUID
    _frmod._format_ask_answers_for_subagent = lambda ans: f"answer:{ans}"
    hooks = _mk_runner()
    ctx = _ctx(auto_continue_subagent={"agent_type": "cursor", "session_id": "sess_9",
                                       "answers": ["a"]})
    dec = _run(hooks._plan_step_bridges())
    assert dec.skip_llm
    tc = dec.tool_calls[0]
    assert tc["function"]["name"] == "subagent_continue"
    args = _json.loads(tc["function"]["arguments"])
    assert args == {"agent_type": "cursor", "session_id": "sess_9", "prompt": "answer:['a']"}
    assert hooks.auto_continue_subagent is None
    print("test_before_step_subagent_continue_bridge OK")


def test_before_step_reload_resume_via_kernel_dispatch_records():
    """重启续派：框架判定（尾条 assistant.tool_calls + RunStore 派发登记）→ 产品只认领尾条、标记本步不调 LLM。"""
    import types as _t2
    from flops_agent import InMemoryRunStore
    store = InMemoryRunStore()
    store.record_dispatch("run1", "tc1", {"tool_name": "local_exec_command", "task_id": "task-9", "device_id": "dev-a"})
    hooks = _mk_runner()
    hooks.runtime = _t2.SimpleNamespace(run_store=store, agent=None)
    hooks.run = _t2.SimpleNamespace(id="run1")
    tail = {"role": "assistant", "content": "",
            "tool_calls": [{"id": "tc1", "type": "function",
                            "function": {"name": "local_exec_command", "arguments": "{}"}}]}
    ctx = _ctx(chat_run_id="run1")
    ctx.chat_messages.append(tail)
    ctx.step = 0
    dec = _run(hooks._plan_step_bridges())
    assert dec.skip_llm
    assert [(c.id, c.function.name) for c in dec.tool_calls] == [("tc1", "local_exec_command")]
    assert hooks.resume_dispatch_only_this_step is True
    assert hooks.assistant_msg["role"] == "assistant"
    assert hooks.resuming["tc1"]["task_id"] == "task-9"            # 执行端路由经 ctx.resume_of 拿到旧 task_id
    # 登记不在 → 不是续派：正常调 LLM
    store.clear_dispatches("run1")
    hooks2 = _mk_runner()
    hooks2.runtime = _t2.SimpleNamespace(run_store=store, agent=None)
    hooks2.run = _t2.SimpleNamespace(id="run1")
    ctx2 = _ctx(chat_run_id="run1")
    ctx2.chat_messages.append(dict(tail))
    ctx2.step = 0
    dec2 = _run(hooks2._plan_step_bridges())
    assert not dec2.skip_llm and not dec2.stop
    print("test_before_step_reload_resume_via_kernel_dispatch_records OK")


# ─────────────────────────────────────────────────────────────────────────────
#  on_tool_executing / on_tool_result (dispatch lifecycle frames)
# ─────────────────────────────────────────────────────────────────────────────

def test_on_tool_executing_emits_tool_start_and_stream_open():
    r = _mk_runner()
    call = _SN(id="c1", function=_SN(name="local_exec_command", arguments='{"command":"ls"}'))
    ctx = _ctx(tool_args_text='{"command":"ls"}')
    _run(r.on_tool_executing(call, 2))
    evs = emitted()
    assert len(evs) == 2
    assert evs[0].kind == "tool_start"
    assert evs[0].payload == {"type": "tool_start", "tool_name": "local_exec_command",
                              "arguments": '{"command":"ls"}', "index": 2}
    assert type(evs[1]).__name__ == "ToolResultDelta"
    assert evs[1].index == 2 and evs[1].delta == {"set": {}}
    print("test_on_tool_executing_emits_tool_start_and_stream_open OK")


def test_on_tool_result_emits_tool_call_done():
    _frmod.apply_cowriter_layout_after_flowdoc_tool = lambda *a, **k: None
    _frmod.apply_coplanner_layout_after_flowtask_tool = lambda *a, **k: None
    r = _mk_runner()
    call = _SN(id="c1", function=_SN(name="t", arguments="{}"))
    ctx = _ctx()
    _run(r.on_tool_result(call, {"ok": True}, 2))
    ev = emitted()[0]
    assert ev.kind == "tool_call_done"
    assert ev.payload == {"type": "tool_call_done", "index": 2, "success": True}
    ctx2 = _ctx()
    _run(r.on_tool_result(call, {"error": "boom"}, 3))  # error → success False
    assert emitted()[0].payload == {"type": "tool_call_done", "index": 3, "success": False}
    print("test_on_tool_result_emits_tool_call_done OK")


# ─────────────────────────────────────────────────────────────────────────────
#  telemetry & layout (on_loop_start / on_step_end / on_loop_end / on_tool_result
#  layout / build_request step_timings / on_event streaming timing)
# ─────────────────────────────────────────────────────────────────────────────

def test_on_loop_end_emits_usage():
    r = _mk_runner()

    async def _noop_finish_run():   # 重活 helper（落库/标题 agent）桩掉，只测 usage 帧
        return None

    r._finish_run = _noop_finish_run
    ctx = _ctx(final_conversation={"usage_stats": {"tokens": 10}, "usage_runs": [{"r": 1}]})
    _run(r.on_loop_end())
    ev = emitted()[0]
    assert ev.kind == "usage"
    assert ev.payload == {"type": "usage", "usage_stats": {"tokens": 10},
                          "usage_run": {"r": 1}, "conversation_id": "c1"}
    ctx2 = _ctx(final_conversation={})  # no usage_stats → no frame
    _run(r.on_loop_end())
    assert emitted() == []
    print("test_on_loop_end_emits_usage OK")


# （test_on_step_end_history_revision_and_vision 已删：基类 on_step_end 是死代码
#   —— _FlopsRunHooks.on_step_end 从不调 super、vision_inject_message 无生产写入点，
#   随方法一并移除。生产路径的步收尾语义由 FlopsRunner.on_step_end 承担，
#   经 finish_tool_step 闭包驱动，由 golden 端到端覆盖。）


def test_on_tool_result_emits_layout_frames():
    _frmod.apply_cowriter_layout_after_flowdoc_tool = lambda *a, **k: {"type": "cowriter_layout", "cw": 1}
    _frmod.apply_coplanner_layout_after_flowtask_tool = lambda *a, **k: None
    r = _mk_runner()
    call = _SN(id="c1", function=_SN(name="doc_read", arguments="{}"))
    ctx = _ctx(conversation={}, parsed_tool_args={})
    _run(r.on_tool_result(call, {"ok": True}, 0))
    evs = emitted()
    assert [e.kind for e in evs] == ["tool_call_done", "cowriter_layout"]  # coplanner None → skipped
    assert evs[1].payload == {"type": "cowriter_layout", "cw": 1}
    print("test_on_tool_result_emits_layout_frames OK")


def test_build_request_emits_step_timings():
    _br_stub_module()
    hooks = _mk_runner()
    ctx = _ctx(model_for_user="gpt-x", available_tools=[],
               _step_system_content="sys",
               request_start_time=0.0, step_timings={"t": 1}, chat_run_id="run1")
    ctx.step = 0
    _run(hooks._build_completion_kw())
    ev = emitted()[0]
    assert ev.kind == "step_timings"
    assert ev.payload == {"type": "step_timings", "conversation_id": "c1",
                          "run_id": "run1", "timings": {"t": 1}}
    print("test_build_request_emits_step_timings OK")


def test_on_event_emits_streaming_timing():
    runner = _mk_runner()
    ctx = _ctx(chat_run_id="run1", timings_stream={"s": 1}, timings_final={"f": 2})
    r = _run(runner.on_event(_ev.ReasoningDelta("x")))
    assert type(r).__name__ == "ReasoningDelta"  # passthrough
    assert [e.kind for e in emitted()] == ["step_timings_stream"]
    _run(runner.on_event(_ev.TextDelta("hi")))  # first text → final
    assert [e.kind for e in emitted()] == ["step_timings_final"]
    print("test_on_event_emits_streaming_timing OK")


def test_prefill_progress_cycles_and_stops_at_first_model_output():
    """首 token 前服务端持续发四态信号；一有正文则立即停，不能留后台 task 串进真实内容。"""
    runner = _mk_runner()
    runner._prefill_progress_interval_seconds = 0.001

    async def wait_for_count(n):
        for _ in range(100):
            if sum(p.kind == "prefill_progress" for p in _EMITTED) >= n:
                return
            await asyncio.sleep(0.001)
        raise AssertionError(f"prefill pulse did not reach {n} frames: {_EMITTED!r}")

    async def scenario():
        await runner.before_llm_call()
        await wait_for_count(5)
        assert _EMITTED[0].kind == "llm_call_start"
        pulses = [p for p in _EMITTED if p.kind == "prefill_progress"]
        assert [(p.payload["phase"], p.payload["text"]) for p in pulses[:5]] == [
            (0, "Thinking"), (1, "Thinking ."), (2, "Thinking .."),
            (3, "Thinking ..."), (0, "Thinking"),
        ]
        assert all(p.kind == "prefill_progress" for p in pulses)

        # 真实正文到达前后分别取快照：首 token 先停止 task，随后即使让出事件循环也不能再多发。
        await runner.on_chunk(TextStreamChunk("hello"))
        count_after_token = len(_EMITTED)
        await asyncio.sleep(0.01)
        assert runner._prefill_progress_task is None
        assert len(_EMITTED) == count_after_token

    _run(scenario())
    emitted()
    print("test_prefill_progress_cycles_and_stops_at_first_model_output OK")


# ─────────────────────────────────────────────────────────────────────────────
#  after_execute / _block_wait (block-wait interaction)
#  （ask 分支两测试已删：基类死分支随方法删除；live 挂起/阻塞路径由 golden
#    ask_suspend 场景端到端覆盖。）
# ─────────────────────────────────────────────────────────────────────────────

from flops_agent.engine.interaction import InteractionKind as _IKind, UNSET as _IUNSET  # noqa: E402




def test_after_execute_continue_for_normal_result():
    hooks = _mk_runner()
    call = _SN(id="c1", function=_SN(name="get_weather", arguments="{}"))
    _ctx()
    plan = _run(hooks.after_execute(call, {"temp": 21}, 0))
    assert plan.kind is _IKind.CONTINUE
    print("test_after_execute_continue_for_normal_result OK")


def test_block_wait_keepalive_then_resolve():
    hooks = _mk_runner()
    n = {"c": 0}

    async def _poll():
        n["c"] += 1
        return {"status": "answered"} if n["c"] >= 3 else None

    ctx = _ctx(ask_poll=_poll, ask_keepalive=":ka\n\n", ask_poll_interval=0.0,
               ask_keepalive_every=0.0, ask_timeout=10.0)

    async def _drive():
        return [(ev, res) async for ev, res in hooks._block_wait("ask")]

    out = _run(_drive())
    assert out[-1] == (None, {"status": "answered"})          # resolved
    assert any(ev == ":ka\n\n" and res is _IUNSET for ev, res in out)  # keepalive frames
    print("test_block_wait_keepalive_then_resolve OK")


def test_block_wait_timeout():
    hooks = _mk_runner()

    async def _poll():
        return None  # never resolves

    ctx = _ctx(ask_poll=_poll, ask_poll_interval=0.0, ask_keepalive_every=100.0,
               ask_timeout=0.0, ask_timeout_result={"status": "timeout"})

    async def _drive():
        return [(ev, res) async for ev, res in hooks._block_wait("ask")]

    out = _run(_drive())
    assert out[-1] == (None, {"status": "timeout"})
    print("test_block_wait_timeout OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
