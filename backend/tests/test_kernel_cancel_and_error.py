"""框架 drive 的两个口子：任务取消不丢终态；失败文案可由 Runner.describe_error 定制。

取消：产品层 ``run.task.cancel()``（关停 / 硬取消）时，框架必须仍 ``finish``（订阅者收到哨兵、
终态落 store），再把 CancelledError 原样上抛（不吞，否则关停挂住）；会话标记不清（recovery 要用）。
文案：``Error`` 事件的 message 走 ``describe_error``，默认异常原文；产品覆写成用户可读提示。
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import Query, Runner, Runtime, Session  # noqa: E402
from flops_agent.engine.execution import RunStatus  # noqa: E402
from flops_agent.entities import events as ev  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def chunk(**delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=None)], usage=None)


class SlowLLM:
    """每个 chunk 之间让出 50ms —— 给外部取消留出窗口。"""

    async def acompletion(self, **kw):
        async def gen():
            for i in range(50):
                await asyncio.sleep(0.05)
                yield chunk(content=f"片{i}")
        return gen()


class ExplodingLLM:
    async def acompletion(self, **kw):
        raise RuntimeError("provider says: quota exceeded (code 429)")


def test_task_cancel_still_finishes_run_and_reraises():
    async def go():
        runtime = Runtime(llm=SlowLLM())
        run = runtime.start(Session("s1"), Query.text("q"))
        drained = []

        async def subscriber():
            async for d in run.subscribe():
                drained.append(d)

        sub = asyncio.create_task(subscriber())
        await asyncio.sleep(0.12)                  # 流已开始
        assert run.task is not None
        run.task.cancel()
        results = await asyncio.gather(run.task, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError), "CancelledError 必须原样上抛"
        assert run.done, "取消后仍要 finish：否则订阅者永远等不到哨兵"
        assert run.status is RunStatus.STOPPED
        await asyncio.wait_for(sub, 1.0)          # 订阅者被唤醒、正常结束
        assert runtime.runs.find("s1") is None    # 从池里摘掉
    _run(go())
    print("test_task_cancel_still_finishes_run_and_reraises OK")


def test_describe_error_shapes_the_error_event():
    async def go():
        class FriendlyRunner(Runner):
            def describe_error(self, exc):
                return "模型额度用尽，请稍后再试" if "quota" in str(exc) else str(exc)

        run = Runtime(llm=ExplodingLLM(), runner=FriendlyRunner).start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        errors = [e for e in events if isinstance(e, ev.Error)]
        assert run.status is RunStatus.FAILED
        assert errors and errors[0].message == "模型额度用尽，请稍后再试", errors
    _run(go())
    print("test_describe_error_shapes_the_error_event OK")


def test_describe_error_default_is_the_exception_text():
    async def go():
        run = Runtime(llm=ExplodingLLM()).start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        errors = [e for e in events if isinstance(e, ev.Error)]
        assert errors and "quota exceeded" in errors[0].message
    _run(go())
    print("test_describe_error_default_is_the_exception_text OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} CANCEL/ERROR TESTS PASSED")


def test_hard_cancel_after_stop_emits_cancelled_and_runs_on_run_end():
    """产品层 stop() 后 task.cancel()：框架要经 on_cancelled 收尾、发 Cancelled，
    再在上抛前调 on_run_end；关停式取消（未 stop）则不发 Cancelled。"""
    async def go():
        calls = []

        class R(Runner):
            async def on_cancelled(self):
                calls.append("on_cancelled")

            async def on_run_end(self, status):
                calls.append(("on_run_end", status))

        runtime = Runtime(llm=SlowLLM(), runner=R)
        run = runtime.start(Session("s1"), Query.text("q"))
        got = []

        async def sub():
            async for d in run.subscribe():
                got.append(d.event)

        s = asyncio.create_task(sub())
        await asyncio.sleep(0.12)
        await run.stop()                 # 显式停止 …
        run.task.cancel()                # … 再硬取消，不等这一步跑完
        await asyncio.gather(run.task, return_exceptions=True)
        await asyncio.wait_for(s, 1.0)
        assert "on_cancelled" in calls
        assert ("on_run_end", RunStatus.STOPPED) in calls
        assert any(isinstance(e, ev.Cancelled) for e in got)
    _run(go())
    print("test_hard_cancel_after_stop_emits_cancelled_and_runs_on_run_end OK")


def test_on_run_end_runs_after_finish_on_normal_completion():
    async def go():
        seen = []

        class R(Runner):
            async def on_run_end(self, status):
                seen.append((status, self.run.done))

        run = Runtime(llm=ExplodingLLM(), runner=R).start(Session("s1"), Query.text("q"))
        async for _ in run:
            pass
        await asyncio.gather(run.task, return_exceptions=True)
        assert seen == [(RunStatus.FAILED, True)], seen   # finish 已落终态才调
    _run(go())
    print("test_on_run_end_runs_after_finish_on_normal_completion OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} CANCEL/ERROR TESTS PASSED")
