"""LLM 流式中途失败自动重试的契约单测（Issue #6）。

用可脚本化的假 LLM（第 N 次调用产出部分 chunk 后在流中途抛异常）逐条验证：

1. 可重试异常 → 退避后整步重发 → run DONE，事件流含 ``LLMStreamRetrying``，
   正文完整、assistant 消息只落库一份；
2. 不可重试异常（如 400）→ 立即 FAILED，LLM 只调一次；
3. 连续失败耗尽 ``max_attempts`` → FAILED，LLM 恰好调 max_attempts 次；
4. 未配置策略（默认）→ 维持旧行为：失败即终止。

不碰网络与数据库。
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import (  # noqa: E402
    Query,
    RunStatus,
    Runtime,
    Session,
)
from flops_agent.engine.runtime import LLMStreamRetryPolicy  # noqa: E402
from flops_agent.entities import events as ev  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def chunk(**delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=None)], usage=None)


class _StreamBroken(Exception):
    """模拟流中途断开；status_code 供重试分类器识别。"""

    def __init__(self, status_code: int = 503):
        super().__init__(f"stream broken ({status_code})")
        self.status_code = status_code


class ScriptedLLM:
    """第 i 次调用回放 scripts[i] = (chunk 列表, 流末尾抛出的异常或 None)。

    脚本耗尽后的调用回放 ``([], None)``（空流，正常收束）—— 防止测试意外多调。
    """

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = 0

    async def acompletion(self, **kw):
        script = self.scripts[self.calls] if self.calls < len(self.scripts) else ([], None)
        self.calls += 1

        async def gen():
            for c in script[0]:
                yield c
            if script[1] is not None:
                raise script[1]
        return gen()


def _drive(runtime, text="hi"):
    """跑完一轮，返回 (run, events, session)。"""

    async def go():
        session = Session("s1")
        run = runtime.start(session, Query.text(text))
        events = []
        async for delivery in run:
            events.append(delivery.event)
        return run, events, session

    return asyncio.new_event_loop().run_until_complete(go())


def _policy(**kw):
    kw.setdefault("backoffs", (0, 0))          # 测试不睡
    return LLMStreamRetryPolicy(**kw)


def test_midstream_retry_completes():
    """503 类中途断开 → 整步重发 → DONE；半截内容被丢弃重产，不重复落库。"""
    llm = ScriptedLLM(
        ([chunk(content="你")], _StreamBroken(503)),
        ([chunk(content="你好"), chunk(content="世界")], None),
    )
    runtime = Runtime(llm=llm, llm_stream_retry=_policy(max_attempts=3))
    run, events, session = _drive(runtime)

    assert run.status is RunStatus.DONE
    assert llm.calls == 2
    retries = [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert len(retries) == 1
    assert retries[0].attempt == 1
    assert retries[0].max_attempts == 3
    assert retries[0].partial_len == 1         # 失败前已投递「你」一个字
    assert retries[0].exc_type == "_StreamBroken"
    # 半截先投递、复位后整步重产 —— 客户端视角的流就是这么长的
    text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    assert text == "你你好世界"
    # assistant 消息只落库一份，内容是重发后的完整版
    assistants = [m for m in session.messages if m.get("role") == "assistant"]
    assert len(assistants) == 1
    assert assistants[0]["content"] == "你好世界"


def test_non_retriable_fails_fast():
    """400 类中途断开 → 不可重试 → 立即 FAILED，LLM 只调一次。"""
    llm = ScriptedLLM(([chunk(content="x")], _StreamBroken(400)))
    runtime = Runtime(llm=llm, llm_stream_retry=_policy(max_attempts=3))
    run, events, _ = _drive(runtime)

    assert run.status is RunStatus.FAILED
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, ev.LLMStreamRetrying)]


def test_attempts_exhausted_fails():
    """连续中途断开 → 耗尽 max_attempts → FAILED，恰好调 max_attempts 次。"""
    broken = ([chunk(content="x")], _StreamBroken(503))
    llm = ScriptedLLM(broken, broken, broken)
    runtime = Runtime(llm=llm, llm_stream_retry=_policy(max_attempts=3))
    run, events, _ = _drive(runtime)

    assert run.status is RunStatus.FAILED
    assert llm.calls == 3
    retries = [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert [r.attempt for r in retries] == [1, 2]


def test_no_policy_keeps_old_behavior():
    """未配置策略（默认）→ 维持旧行为：中途失败即终止，不重试。"""
    llm = ScriptedLLM(([chunk(content="你")], _StreamBroken(503)))
    runtime = Runtime(llm=llm)
    run, events, _ = _drive(runtime)

    assert run.status is RunStatus.FAILED
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, ev.LLMStreamRetrying)]


def test_cancelled_error_never_retried():
    """CancelledError 不重试（kernel 契约：原样上抛，取消收尾归调用侧 orchestration）。

    不在 run 迭代层断言「上抛」—— drive 被 CancelledError 打穿时 run 不落终态、
    订阅端会挂住，那正是 orchestration 要接管的形态；这里直接锁死分类器口径。
    """
    policy = _policy(max_attempts=3)
    assert policy.retriable(asyncio.CancelledError()) is False
