"""Runner 扩展点单测 —— 五个缺口是否真的补上了。

这五处是「拿 33 个现有钩子逐个认领」时归不进去的东西（见
conversation_system/flops_runner.py 的认领表）。补完之后必须证明：
产品能用它们表达出原来的行为，而不是绕路硬塞。

1. 一步不调 LLM（恢复 / 桥接）
2. 流结束、消息成型之前（用量记账）
3. 派发前改写整个调用列表（静默插入前置工具）
4. 执行后停下等人拍板（挂起 / 原地等待）
5. 生命周期时刻发产品自定义帧
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import Query, RunStatus, Runner, Runtime, Session  # noqa: E402
from flops_agent.entities import events as ev  # noqa: E402
from flops_agent.engine.interaction import UNSET, Interaction, StepPlan  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def chunk(**delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=None)], usage=None)


def tool_chunk(name, args="{}", index=0, cid="c1"):
    return chunk(tool_calls=[SN(index=index, id=cid, type="function",
                                function=SN(name=name, arguments=args))])


def call_obj(name, args="{}", cid="c1"):
    return SN(id=cid, type="function", function=SN(name=name, arguments=args))


class FakeLLM:
    def __init__(self, *steps):
        self.steps, self.calls, self.last_request = list(steps), 0, None

    async def acompletion(self, **kw):
        self.last_request = kw
        step = self.steps[self.calls] if self.calls < len(self.steps) else []
        self.calls += 1

        async def gen():
            for c in step:
                yield c
        return gen()


def ping():
    """一个工具。"""
    return {"ok": True}


def opener():
    """前置工具。"""
    return {"opened": True}


# ── 缺口 1：一步不调 LLM ─────────────────────────────────────────────────────

def test_plan_step_can_dispatch_without_llm():
    """恢复 / 桥接：上一轮已发出的调用要接着派发，不能再问一次模型。"""
    class ResumeRunner(Runner):
        async def plan_step(self):
            if self.step == 0:
                return StepPlan.dispatch([call_obj("ping")])
            return StepPlan.call_llm()

    async def go():
        llm = FakeLLM([chunk(content="收到")])
        runtime = Runtime(llm=llm, tools=[ping], runner=ResumeRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        results = [e for e in events if isinstance(e, ev.ToolResult)]
        assert results and results[0].result == {"ok": True}
        assert llm.calls == 1              # 第 0 步没调 LLM，只有第 1 步调了
    _run(go())
    print("test_plan_step_can_dispatch_without_llm OK")


def test_plan_step_can_finish_immediately():
    async def go():
        class StopRunner(Runner):
            async def plan_step(self):
                return StepPlan.finish("nothing_to_do")

        llm = FakeLLM([chunk(content="never")])
        run = Runtime(llm=llm, runner=StopRunner).start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        assert llm.calls == 0
        finished = [e for e in events if isinstance(e, ev.LoopFinished)]
        assert finished and finished[0].reason == "nothing_to_do"
    _run(go())
    print("test_plan_step_can_finish_immediately OK")


# ── 缺口 2：流结束、消息成型之前 ─────────────────────────────────────────────

def test_on_stream_end_runs_before_reply_is_built():
    """用量记账依赖流里累积的东西，又必须早于消息成型。"""
    order = []

    class AccountingRunner(Runner):
        async def on_stream_end(self):
            order.append(("stream_end", self.assistant_text))

        async def build_reply(self):
            order.append(("build_reply", self.assistant_text))
            return await super().build_reply()

    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="hi")]), runner=AccountingRunner)
        await Runtime.start(runtime, Session("s1"), Query.text("q")).wait()
        assert order == [("stream_end", "hi"), ("build_reply", "hi")]
    _run(go())
    print("test_on_stream_end_runs_before_reply_is_built OK")


# ── 缺口 3：派发前改写整个列表 ───────────────────────────────────────────────

def test_prepare_dispatch_can_insert_prerequisite_call():
    """模型请求了未开包的工具 → 先替它插一次「打开工具包」。"""
    class InjectingRunner(Runner):
        async def prepare_dispatch(self, tool_calls):
            # 真实形态：只在缺前置条件时插一次，而不是每步无条件注入
            if any(c.function.name == "opener" for c in tool_calls):
                return None
            return [call_obj("opener", cid="auto")] + list(tool_calls)

    async def go():
        runtime = Runtime(
            llm=FakeLLM([tool_chunk("ping")], [chunk(content="done")]),
            tools=[ping, opener], runner=InjectingRunner,
        )
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        names = [e.name for e in events if isinstance(e, ev.ToolResult)]
        assert names == ["opener", "ping"]        # 前置工具被插到了前面
    _run(go())
    print("test_prepare_dispatch_can_insert_prerequisite_call OK")


def test_prepare_dispatch_skipped_when_no_tool_calls():
    """模型没要求工具时不调用它 —— 「凭空注入」是 plan_step 的活。

    否则一个无条件注入的实现会让 should_continue 永远为真，死循环。
    """
    called = []

    class Watcher(Runner):
        async def prepare_dispatch(self, tool_calls):
            called.append(len(tool_calls))
            return None

    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="纯文本")]), runner=Watcher)
        await runtime.start(Session("s1"), Query.text("q")).wait()
        assert called == []
    _run(go())
    print("test_prepare_dispatch_skipped_when_no_tool_calls OK")


def test_prepare_dispatch_none_keeps_original():
    async def go():
        runtime = Runtime(llm=FakeLLM([tool_chunk("ping")], [chunk(content="x")]),
                          tools=[ping])
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        assert [e.name for e in events if isinstance(e, ev.ToolResult)] == ["ping"]
    _run(go())
    print("test_prepare_dispatch_none_keeps_original OK")


# ── 缺口 4：执行后停下等人拍板 ───────────────────────────────────────────────

def test_after_execute_can_suspend_the_run():
    """危险命令 / 选择题：本轮到此为止，等用户在另一次请求里回应。"""
    class SuspendingRunner(Runner):
        async def after_execute(self, call, result, index):
            return Interaction.suspend(kind="confirm", tool=call.function.name)

    async def go():
        runtime = Runtime(llm=FakeLLM([tool_chunk("ping")], [chunk(content="never")]),
                          tools=[ping], runner=SuspendingRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        assert await run.wait() is RunStatus.SUSPENDED
        suspended = [e for e in events if isinstance(e, ev.Suspended)]
        assert suspended and suspended[0].marker["kind"] == "confirm"
        assert not any(isinstance(e, ev.ToolResult) for e in events)   # 结果未落定
    _run(go())
    print("test_after_execute_can_suspend_the_run OK")


def test_after_execute_can_wait_in_place():
    """秒级决策：连接不断，心跳帧照发，答完接着跑。"""
    class WaitingRunner(Runner):
        async def after_execute(self, call, result, index):
            async def waiter():
                yield ev.ProductEvent("keepalive", {"type": "keepalive"}), UNSET
                yield None, {"answered": True}
            return Interaction.wait_for(waiter())

    async def go():
        runtime = Runtime(llm=FakeLLM([tool_chunk("ping")], [chunk(content="好")]),
                          tools=[ping], runner=WaitingRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        assert any(isinstance(e, ev.ProductEvent) and e.kind == "keepalive" for e in events)
        result = [e for e in events if isinstance(e, ev.ToolResult)][0]
        assert result.result == {"answered": True}      # 用户回应替换了工具结果
        assert await run.wait() is RunStatus.DONE
    _run(go())
    print("test_after_execute_can_wait_in_place OK")


def test_after_execute_can_replace_result():
    class ReplacingRunner(Runner):
        async def after_execute(self, call, result, index):
            return Interaction.proceed(result={"replaced": True})

    async def go():
        runtime = Runtime(llm=FakeLLM([tool_chunk("ping")], [chunk(content="x")]),
                          tools=[ping], runner=ReplacingRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        assert [e for e in events if isinstance(e, ev.ToolResult)][0].result == {"replaced": True}
    _run(go())
    print("test_after_execute_can_replace_result OK")


def test_suspend_stops_remaining_tool_calls():
    """挂起要拦住同一步里后面的调用 —— 否则用户还没拍板就继续动手了。"""
    executed = []

    class SuspendFirstRunner(Runner):
        async def execute_tool(self, call, *, stream_sink = None):
            executed.append(call.function.name)
            return await super().execute_tool(call)

        async def after_execute(self, call, result, index):
            return Interaction.suspend(at=index) if index == 0 else Interaction.proceed()

    async def go():
        two = chunk(tool_calls=[
            SN(index=0, id="c1", type="function", function=SN(name="ping", arguments="{}")),
            SN(index=1, id="c2", type="function", function=SN(name="opener", arguments="{}")),
        ])
        runtime = Runtime(llm=FakeLLM([two], [chunk(content="x")]),
                          tools=[ping, opener], runner=SuspendFirstRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        await run.wait()
        assert executed == ["ping"]                  # 第二个没跑
    _run(go())
    print("test_suspend_stops_remaining_tool_calls OK")


# ── 缺口 5：生命周期时刻发产品帧 ─────────────────────────────────────────────

def test_lifecycle_points_fire_in_order():
    seen = []

    class TracingRunner(Runner):
        async def on_loop_start(self):
            seen.append("loop_start")

        async def on_tool_executing(self, call, index):
            seen.append("tool_executing")

        async def on_tool_result(self, call, result, index):
            seen.append("tool_result")

        async def on_step_end(self):
            seen.append("step_end")

    async def go():
        runtime = Runtime(llm=FakeLLM([tool_chunk("ping")], [chunk(content="done")]),
                          tools=[ping], runner=TracingRunner)
        await runtime.start(Session("s1"), Query.text("q")).wait()
        # step_end 每步都触发（纯文本的收尾步同样要落库与通知），
        # 故两步共两次；工具相关的两个点只在第一步出现。
        assert seen == ["loop_start", "tool_executing", "tool_result",
                        "step_end", "step_end"]
    _run(go())
    print("test_lifecycle_points_fire_in_order OK")


def test_on_cancelled_runs_before_terminal_event():
    """打断收尾（补标记、落库）必须早于终止事件发出。"""
    order = []

    class CancelAwareRunner(Runner):
        async def on_cancelled(self):
            order.append("cancelled_hook")

        async def on_event(self, event):
            if isinstance(event, ev.Cancelled):
                order.append("cancelled_event")
            return event

    async def go():
        gate, entered = asyncio.Event(), asyncio.Event()

        class Blocking:
            async def acompletion(self, **kw):
                async def gen():
                    entered.set()
                    await gate.wait()
                    yield chunk(content="late")
                return gen()

        runtime = Runtime(llm=Blocking(), runner=CancelAwareRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        await asyncio.wait_for(entered.wait(), 1)
        await run.stop()
        gate.set()
        await asyncio.wait_for(run.wait(), 1)
        assert order and order[0] == "cancelled_hook"
    _run(go())
    print("test_on_cancelled_runs_before_terminal_event OK")


def test_product_events_reach_subscribers():
    class FramingRunner(Runner):
        async def on_loop_start(self):
            await self.emit(ev.ProductEvent("entry", {"type": "entry", "n": 1}))

    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="x")]), runner=FramingRunner)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        entry = [e for e in events if isinstance(e, ev.ProductEvent)]
        assert entry and entry[0].payload["n"] == 1
    _run(go())
    print("test_product_events_reach_subscribers OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXTENSION-POINT TESTS PASSED")
