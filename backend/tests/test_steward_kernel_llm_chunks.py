"""记忆管家的 llm seam：整响应 completion → 四型 StreamChunk。

``CompletionAsKernelLLM`` 以前把整条 assistant message 折成一个 litellm 鸭子 chunk，
靠框架累积器的兼容分支消化。这里锁住迁四型后的产出形状与装配结果。
行为是否不变由 ``steward_golden_harness.py --check`` 逐字节对拍。
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.engine.stream import StreamAccumulator  # noqa: E402
from flops_agent.entities.contracts import (  # noqa: E402
    FinishStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)

from agent.memory_system.kernel_runner import CompletionAsKernelLLM  # noqa: E402


def _resp(content=None, tool_calls=None):
    return SN(choices=[SN(message=SN(role="assistant", content=content, tool_calls=tool_calls))])


def _tc(tid, name, args):
    return SN(id=tid, type="function", function=SN(name=name, arguments=args))


def _drain(resp):
    async def go():
        llm = CompletionAsKernelLLM(lambda messages, tools: resp)
        return [c async for c in await llm.acompletion(messages=[], tools=None)]

    return asyncio.new_event_loop().run_until_complete(go())


def test_text_only_response():
    assert _drain(_resp(content="记忆已整理")) == [
        TextStreamChunk("记忆已整理"), FinishStreamChunk(reason="stop"),
    ]
    print("test_text_only_response OK")


def test_tool_calls_assemble_with_name_and_arguments_in_one_chunk():
    """整响应没有增量：name 与 arguments 同帧到达，ToolCallStarted 仍只发一次。"""
    chunks = _drain(_resp(content=None, tool_calls=[
        _tc("c1", "memory_edit", '{"path":"/a"}'),
        _tc("c2", "memory_steward_done", "{}"),
    ]))
    assert chunks[0] == ToolCallStreamChunk(index=0, id="c1", name="memory_edit",
                                           arguments_delta='{"path":"/a"}')
    assert chunks[1] == ToolCallStreamChunk(index=1, id="c2", name="memory_steward_done",
                                           arguments_delta="{}")
    assert chunks[2] == FinishStreamChunk(reason="stop")

    acc = StreamAccumulator()
    events = []
    for c in chunks:
        events += [type(e).__name__ for e in acc.feed(c)]
    assert events == ["ToolCallStarted", "ToolCallArgsDelta", "ToolCallStarted", "ToolCallArgsDelta"]
    calls = acc.tool_calls()
    assert [c.id for c in calls] == ["c1", "c2"]
    assert calls[0].function.name == "memory_edit"
    assert calls[0].function.arguments == '{"path":"/a"}'
    print("test_tool_calls_assemble_with_name_and_arguments_in_one_chunk OK")


def test_empty_and_no_choices_responses():
    # 空正文不发 Text（与兼容分支的 ``if content:`` 同判据）
    assert _drain(_resp(content="")) == [FinishStreamChunk(reason="stop")]
    # 没有 choices：空流（steward 靠 llm.no_choices 识别这一类）
    async def go():
        llm = CompletionAsKernelLLM(lambda messages, tools: SN(choices=None))
        out = [c async for c in await llm.acompletion(messages=[], tools=None)]
        return llm.no_choices, out

    no_choices, out = asyncio.new_event_loop().run_until_complete(go())
    assert no_choices is True and out == []
    print("test_empty_and_no_choices_responses OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} STEWARD-SEAM TESTS PASSED")
