"""FlopsRunner 委托层单测 —— 迁移第一步只该做一件事：换驱动方式，不改行为。

所以这里测的不是业务逻辑（那还在钩子里），而是**接线对不对**：每个覆写点是否转给了
同名钩子、参数顺序有没有错位、钩子缺席时是否退回基类。

接错线的后果很隐蔽：比如 ``after_execute`` 的 ``result`` 与 ``index`` 调转，工具照跑、
帧照发，只是产品拿到的下标全错 —— 要到某个多工具并发的场景才炸。
"""
import asyncio
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from conversation_system.flops_runner import FlopsRunner, _to_step_plan  # noqa: E402
from flops_agent import Interaction, Runner, StepPlan  # noqa: E402
from flops_agent.hooks import StepAction  # noqa: E402
from flops_agent.hooks import StepPlan as LegacyStepPlan  # noqa: E402


class RecordingHooks:
    """记录每次调用的钩子替身。"""

    def __init__(self):
        self.calls = []

    def _record(self, name, *args):
        self.calls.append((name, args))

    async def before_step(self, ctx):
        self._record("before_step", ctx)
        return LegacyStepPlan.proceed()

    async def build_request(self, ctx):
        self._record("build_request", ctx)
        return {"messages": [], "from": "hooks"}

    async def on_chunk(self, chunk, ctx):
        self._record("on_chunk", chunk)

    async def on_stream_end(self, ctx):
        self._record("on_stream_end")

    async def prepare_dispatch(self, tool_calls, ctx):
        self._record("prepare_dispatch", tool_calls)
        return ["rewritten"]

    async def before_tool(self, call, ctx):
        self._record("before_tool", call)
        return False, {"blocked": True}

    async def build_tool_message(self, call, result, ctx):
        self._record("build_tool_message", call, result)
        return {"role": "tool"}

    async def after_execute(self, call, result, idx, ctx):
        self._record("after_execute", call, result, idx)
        return Interaction.proceed()

    async def after_tool(self, call, result, ctx):
        self._record("after_tool", call, result)
        return "adjusted"

    async def on_tool_result(self, call, result, idx, ctx):
        self._record("on_tool_result", call, result, idx)

    async def on_step_end(self, ctx):
        self._record("on_step_end")

    async def on_cancelled(self, ctx):
        self._record("on_cancelled")

    async def on_loop_end(self, ctx):
        self._record("on_loop_end")


class FakeRuntime:
    database = None
    model = None
    completion_kwargs = None
    max_steps = -1
    tools = None
    executor = None
    llm = None
    agent = None
    coalescer = None

    def __init__(self, hooks=None):
        self.product_hooks = hooks
        self.product_scratch = {"seed": 1}
        self.request_id = "req-1"


class FakeSession:
    session_id = "s1"
    owner_id = ""
    messages: list = []
    meta: dict = {}
    agent = None


def make(hooks=None):
    return FlopsRunner(
        runtime=FakeRuntime(hooks), session=FakeSession(), query=None, run=None
    )


def run(coro):
    return asyncio.run(coro)


# ── 接线 ─────────────────────────────────────────────────────────────────────

def test_every_override_point_reaches_its_hook():
    h = RecordingHooks()
    r = make(h)
    run(r.plan_step())
    run(r.build_request())
    run(r.on_chunk("c"))
    run(r.on_stream_end())
    run(r.prepare_dispatch(["t"]))
    run(r.before_tool("call"))
    run(r.build_tool_message("call", "res"))
    run(r.after_execute("call", "res", 3))
    run(r.after_tool("call", "res"))
    run(r.on_tool_result("call", "res", 3))
    run(r.on_step_end())
    run(r.on_cancelled())
    names = [c[0] for c in h.calls]
    assert names == [
        "before_step", "build_request", "on_chunk", "on_stream_end", "prepare_dispatch",
        "before_tool", "build_tool_message", "after_execute", "after_tool",
        "on_tool_result", "on_step_end", "on_cancelled",
    ], names
    print("test_every_override_point_reaches_its_hook OK")


def test_argument_order_is_preserved():
    """result 与 index 调转的话工具照跑、帧照发，只是下标全错 —— 要到多工具并发才炸。"""
    h = RecordingHooks()
    r = make(h)
    run(r.after_execute("CALL", "RESULT", 7))
    run(r.on_tool_result("CALL", "RESULT", 7))
    run(r.build_tool_message("CALL", "RESULT"))
    assert ("after_execute", ("CALL", "RESULT", 7)) in h.calls
    assert ("on_tool_result", ("CALL", "RESULT", 7)) in h.calls
    assert ("build_tool_message", ("CALL", "RESULT")) in h.calls
    print("test_argument_order_is_preserved OK")


def test_return_values_are_passed_back_not_swallowed():
    h = RecordingHooks()
    r = make(h)
    assert run(r.build_request())["from"] == "hooks"
    assert run(r.prepare_dispatch([])) == ["rewritten"]
    assert run(r.before_tool("c")) == (False, {"blocked": True})
    assert run(r.after_tool("c", "res")) == "adjusted"
    assert run(r.build_tool_message("c", "r")) == {"role": "tool"}
    print("test_return_values_are_passed_back_not_swallowed OK")


def test_no_hooks_falls_back_to_the_base_class():
    """产品没装钩子时必须退回基类默认，而不是静默什么都不做。"""
    r = make(None)
    assert isinstance(run(r.plan_step()), StepPlan)
    assert run(r.before_tool("c")) == (True, None)
    assert run(r.prepare_dispatch(["a"])) in (None, ["a"])
    run(r.on_chunk("c")), run(r.on_step_end()), run(r.on_cancelled())
    print("test_no_hooks_falls_back_to_the_base_class OK")


# ── ctx 桥接 ─────────────────────────────────────────────────────────────────

def test_hooks_see_the_four_context_fields_they_use():
    """钩子只用 emit / request_id / scratch / step —— 少给一个就 AttributeError。"""
    h = RecordingHooks()
    r = make(h)
    run(r.plan_step())
    ctx = h.calls[0][1][0]
    assert ctx.scratch == {"seed": 1}
    assert ctx.request_id == "req-1"
    assert isinstance(ctx.step, int)
    assert callable(ctx.emit)
    print("test_hooks_see_the_four_context_fields_they_use OK")


def test_scratch_is_shared_not_copied():
    """钩子之间靠 scratch 传状态 —— 复制一份的话它们就互相看不见了。"""
    h = RecordingHooks()
    r = make(h)
    run(r.plan_step())
    ctx = h.calls[0][1][0]
    ctx.scratch["written_by_hook"] = True
    assert r.scratch["written_by_hook"] is True
    print("test_scratch_is_shared_not_copied OK")


# ── 两种 StepPlan 的翻译 ─────────────────────────────────────────────────────

def test_legacy_step_plan_translates_to_the_entity_form():
    """旧 hooks.StepPlan 与实体 StepPlan 同名不同 API —— 正是内核契约里撞到的那次覆盖。

    翻译收在一处，钩子退役时连同它一起删，不留两套语义并存的余地。
    """
    assert _to_step_plan(LegacyStepPlan.proceed()).__class__ is StepPlan

    skipped = _to_step_plan(LegacyStepPlan.skip_llm(["a", "b"]))
    assert skipped.skip_llm and list(skipped.tool_calls) == ["a", "b"]

    stopped = _to_step_plan(LegacyStepPlan.stop("done"))
    assert stopped.stop and stopped.reason == "done"
    print("test_legacy_step_plan_translates_to_the_entity_form OK")


def test_unknown_legacy_plan_defaults_to_calling_the_llm():
    """认不出的形态按「正常跑这一步」处理 —— 默认成 stop 会让对话凭空断掉。"""
    plan = _to_step_plan(object())
    assert not plan.stop and not plan.skip_llm
    print("test_unknown_legacy_plan_defaults_to_calling_the_llm OK")


def test_proceed_maps_to_call_llm_not_dispatch():
    plan = _to_step_plan(LegacyStepPlan(action=StepAction.PROCEED))
    assert not plan.skip_llm and not plan.stop
    print("test_proceed_maps_to_call_llm_not_dispatch OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} FLOPS-RUNNER TESTS PASSED")
