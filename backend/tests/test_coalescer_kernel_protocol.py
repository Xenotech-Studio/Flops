"""ChatV2StreamCoalescer × 框架 Coalescer 协议（Run 统一第 4 步）。

ARCHITECTURE.md §5（执行与投递分离）的警告在此钉死：框架游标是**合并后**日志的下标，
ChatV2StreamCoalescer 必须直接作为框架 ``Run`` 的合并器使用（一次合并），
而不是在它之外再合一层 —— 合两次游标就对不上，表现为重连后重复或丢帧。

测试三件事：
1. 协议一致：结构上是 ``flops_agent.engine.execution.Coalescer``，且能以类为工厂注入 Runtime。
2. 合并语义挂进框架 Run 后成立：log 存合并段、实时订阅收原始粒度、finish 冲尾巴。
3. 游标语义：重连按合并日志下标重放，段边界处不重不漏。
"""
import asyncio
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.engine.execution import Coalescer, Run, RunStatus  # noqa: E402
from flops_agent.engine.runtime import Runtime  # noqa: E402
from agent.llm_system.stream_coalescer_impl import ChatV2StreamCoalescer  # noqa: E402


def sse(d):
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


def parse(chunk):
    return json.loads(chunk.strip()[len("data:"):])


# ── 1. 协议一致 ──────────────────────────────────────────────────────────────

def test_structural_conformance():
    assert isinstance(ChatV2StreamCoalescer(), Coalescer), \
        "ChatV2StreamCoalescer 不再满足框架 Coalescer 协议（feed/flush）"
    print("test_structural_conformance OK")


def test_runtime_accepts_class_as_factory():
    rt = Runtime(coalescer=ChatV2StreamCoalescer)
    a, b = rt._new_coalescer(), rt._new_coalescer()
    assert isinstance(a, ChatV2StreamCoalescer) and isinstance(b, ChatV2StreamCoalescer)
    assert a is not b, "合并器有状态，每个 Run 必须新建一个"
    print("test_runtime_accepts_class_as_factory OK")


# ── 2. 挂进框架 Run 的合并语义 ───────────────────────────────────────────────

async def _drive_run(chunks, *, coalescer=None):
    """把 chunks 依次 emit 进一个 Run，返回 (run, 实时订阅收到的事件列表)。"""
    run = Run("r1", session_id="s1", coalescer=coalescer)
    live = []

    async def _subscriber():
        async for delivery in run:
            live.append(delivery)

    task = asyncio.create_task(_subscriber())
    await asyncio.sleep(0)          # 让订阅者先挂上
    for c in chunks:
        await run.emit(c)
    await run.finish(RunStatus.DONE)
    await task
    return run, live


def test_log_holds_merged_segments_live_stays_raw():
    chunks = [
        sse({"content": "c1"}),
        sse({"content": "c2"}),
        sse({"content": "c3"}),
        sse({"type": "tool_call", "name": "t"}),      # 非合并类：冲段
        sse({"content": "c4"}),
        sse({"content": "c5", "done": True}),
    ]
    run, live = asyncio.run(_drive_run(chunks, coalescer=ChatV2StreamCoalescer()))
    # 实时侧：原始粒度，一条不少
    assert [d.event for d in live] == chunks
    assert all(not d.replayed for d in live)
    # log 侧：内容段合并、typed 帧独立、finish 冲出尾段
    log = [parse(c) for c in asyncio.run(_collect_replay(run, 0))]
    assert log[0] == {"content": "c1c2c3", "done": False}
    assert log[1] == {"type": "tool_call", "name": "t"}
    assert log[2] == {"content": "c4c5", "done": True}
    assert len(log) == 3
    print("test_log_holds_merged_segments_live_stays_raw OK")


async def _collect_replay(run, from_cursor):
    return [d.event async for d in run.subscribe(from_cursor=from_cursor)]


def test_tool_call_delta_merges_by_index():
    chunks = [
        sse({"type": "tool_call_delta", "index": 0, "arguments_delta": '{"a"'}),
        sse({"type": "tool_call_delta", "index": 0, "arguments_delta": ': 1}'}),
        sse({"type": "tool_result", "index": 0, "result": "ok"}),
    ]
    run, _ = asyncio.run(_drive_run(chunks, coalescer=ChatV2StreamCoalescer()))
    log = [parse(c) for c in asyncio.run(_collect_replay(run, 0))]
    assert log[0] == {"type": "tool_call_delta", "index": 0, "arguments_delta": '{"a": 1}'}
    assert log[1]["type"] == "tool_result"
    print("test_tool_call_delta_merges_by_index OK")


# ── 3. 游标：按合并日志计，段边界重放不重不漏 ───────────────────────────────

def test_cursor_replay_at_segment_boundaries():
    chunks = [
        sse({"content": "c1"}),
        sse({"content": "c2"}),
        sse({"type": "tool_call", "name": "t"}),
        sse({"content": "c3", "done": True}),
    ]
    run, _ = asyncio.run(_drive_run(chunks, coalescer=ChatV2StreamCoalescer()))
    full = asyncio.run(_collect_replay(run, 0))     # 三段：c1c2 / tool_call / c3
    assert len(full) == 3
    # 从每个段边界重连：正好接上剩余段，无重复无缺失
    for k in range(len(full) + 1):
        tail = asyncio.run(_collect_replay(run, k))
        assert tail == full[k:], f"from_cursor={k} 重放错位"
    # 重放 Delivery 的游标值本身可再次用作重连点（游标自洽）
    async def _cursor_chain():
        deliveries = [d async for d in run.subscribe(from_cursor=0)]
        for d in deliveries:
            rest = [x.event async for x in run.subscribe(from_cursor=d.cursor)]
            idx = deliveries.index(d)
            assert rest == [x.event for x in deliveries[idx + 1:]]
    asyncio.run(_cursor_chain())
    print("test_cursor_replay_at_segment_boundaries OK")


if __name__ == "__main__":
    test_structural_conformance()
    test_runtime_accepts_class_as_factory()
    test_log_holds_merged_segments_live_stays_raw()
    test_tool_call_delta_merges_by_index()
    test_cursor_replay_at_segment_boundaries()
    print("ALL OK")
