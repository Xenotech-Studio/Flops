"""KernelChatV2Run（内核 Run 承载 chat_v2，Run 统一第 6 步）对拍测试。

golden 只对比 ``_sse_serialize`` 产出的事件帧；订阅侧的机械（buffer/store 落盘、
实时游标注入、finish 尾帧、重连回放）在切换中整个换了实现 —— 这里拿**同一 chunk
序列**分别喂历史 ``ChatV2Run`` 与新 ``KernelChatV2Run``，要求以下四路输出逐字节
一致：

1. store 落盘序列（append_chunks 的每一批）
2. 合并后 buffer（旧 buffer vs 内核 log）
3. 在线订阅者收到的实时流（含 ``_replay_from`` 注入值与 ``v2_buffer_cursor`` 尾帧）
4. 任意游标重连的回放段
"""
import asyncio
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from conversation_system import chatv2_run as cr  # noqa: E402
from conversation_system.chatv2_run import ChatV2Run  # noqa: E402
from conversation_system.kernel_chatv2 import KernelChatV2Run  # noqa: E402
from llm_system.stream_coalescer_impl import ChatV2StreamCoalescer  # noqa: E402
from flops_agent.execution import RunStatus  # noqa: E402
from llm_system.stream_coalescer_impl import sse_inject_replay_cursor  # noqa: E402


def sse(d):
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


CHUNKS = [
    sse({"content": "你"}),
    sse({"content": "好"}),
    sse({"type": "tool_call", "name": "t"}),
    sse({"type": "tool_call_delta", "index": 0, "arguments_delta": '{"a"'}),
    sse({"type": "tool_call_delta", "index": 0, "arguments_delta": ": 1}"}),
    sse({"type": "tool_result", "index": 0, "result": "ok"}),
    sse({"content": "尾段未冲"}),   # finish 时仍 pending → 走 flush + v2_buffer_cursor
]


class FakeMeta:
    def __init__(self, user_id, conversation_id, status, created_at=1.0, finished_at=None):
        self.user_id = user_id
        self.conversation_id = conversation_id
        self.status = status
        self.created_at = created_at
        self.finished_at = finished_at


class FakeStore:
    def __init__(self):
        self.appended = []          # append_chunks 的每一批（list of list）
        self.marks = []             # ("done"/"interrupted", run_id)
        self.metas = {}             # run_id -> FakeMeta

    def create_run(self, run_id, user_id, conversation_id):
        self.metas[run_id] = FakeMeta(user_id, conversation_id, "running")

    def append_chunks(self, run_id, parts):
        self.appended.append((run_id, list(parts)))

    def mark_finished(self, run_id, status="done"):
        self.marks.append(("done", run_id))
        if run_id in self.metas:
            self.metas[run_id].status = "done"
            self.metas[run_id].finished_at = 2.0

    def mark_interrupted(self, run_id):
        self.marks.append(("interrupted", run_id))
        if run_id in self.metas:
            self.metas[run_id].status = "interrupted_by_reload"
            self.metas[run_id].finished_at = 2.0

    def get_meta(self, run_id):
        return self.metas.get(run_id)

    def buffer_range(self, run_id, start):
        out = []
        for rid, parts in self.appended:
            if rid == run_id:
                out.extend(parts)
        return out[start:]


def with_store(store):
    cr.set_run_store(store)


async def _drive_legacy(chunks, *, interrupted=False):
    """老路径：ChatV2Run.append 逐条 + finish；带一个在线订阅者。"""
    run = ChatV2Run(user_id="u", conversation_id="c", run_id="r_old")
    q: asyncio.Queue = asyncio.Queue()
    await run.add_subscriber(q)
    for c in chunks:
        await run.append(c)
    run.interrupted = interrupted
    await run.finish()
    live = []
    while True:
        item = q.get_nowait()
        if item is None:
            break
        live.append(item)
    return run, live


async def _drive_kernel(chunks, *, interrupted=False, store=None):
    """新路径：KernelChatV2Run.emit 逐条 + finish；落盘走内核 RunStore 机制。"""
    store = store if store is not None else cr.get_run_store()
    run = KernelChatV2Run(
        "r_new", session_id="c", owner_id="u",
        coalescer=ChatV2StreamCoalescer(), store=store,
    )
    run.user_id, run.conversation_id = "u", "c"
    live = []

    async def _sub():
        async for d in run.subscribe(from_cursor=0):
            live.append(sse_inject_replay_cursor(d.event, d.cursor) if not d.replayed else d.event)

    task = asyncio.create_task(_sub())
    await asyncio.sleep(0)
    for c in chunks:
        await run.emit(c)
    run.interrupted = interrupted
    await run.finish()
    await task
    return run, live


def test_store_buffer_live_parity():
    old_store, new_store = FakeStore(), FakeStore()
    with_store(old_store)
    old_run, old_live = asyncio.run(_drive_legacy(CHUNKS))
    with_store(new_store)
    new_run, new_live = asyncio.run(_drive_kernel(CHUNKS))

    # 1. store 落盘批次逐一致（去掉 run_id 维度）
    assert [p for _, p in old_store.appended] == [p for _, p in new_store.appended], (
        f"\nold={old_store.appended}\nnew={new_store.appended}"
    )
    # 2. 合并后 buffer == 内核 log
    assert old_run.buffer == new_run._log
    # 3. 在线实时流逐字节一致（含 _replay_from 注入值与 v2_buffer_cursor 尾帧）
    assert old_live == new_live, f"\nold={old_live}\nnew={new_live}"
    # 4. store 终态标记一致
    assert [m for m, _ in old_store.marks] == [m for m, _ in new_store.marks] == ["done"]
    print("test_store_buffer_live_parity OK")


def test_replay_parity_at_every_cursor():
    old_store, new_store = FakeStore(), FakeStore()
    with_store(old_store)
    old_run, _ = asyncio.run(_drive_legacy(CHUNKS))
    with_store(new_store)
    new_run, _ = asyncio.run(_drive_kernel(CHUNKS))

    async def _replay(run, k):
        return [d.event async for d in run.subscribe(from_cursor=k)]

    for k in range(len(old_run.buffer) + 1):
        old_tail = old_run.buffer[k:]                     # 老 snapshot(replay_from=k) 语义
        new_tail = asyncio.run(_replay(new_run, k))
        assert old_tail == new_tail, f"from_cursor={k} 回放错位"
    print("test_replay_parity_at_every_cursor OK")


def test_interrupted_mark_parity():
    old_store, new_store = FakeStore(), FakeStore()
    with_store(old_store)
    asyncio.run(_drive_legacy(CHUNKS, interrupted=True))
    with_store(new_store)
    asyncio.run(_drive_kernel(CHUNKS, interrupted=True))
    assert [m for m, _ in old_store.marks] == [m for m, _ in new_store.marks] == ["interrupted"]
    print("test_interrupted_mark_parity OK")


def test_from_redis_readonly_replay():
    store = FakeStore()
    with_store(store)
    _run, _ = asyncio.run(_drive_kernel(CHUNKS))
    inst = asyncio.run(KernelChatV2Run.from_redis("r_new", expect_user_id="u",
                                                  expect_conversation_id="c"))
    assert inst is not None
    assert inst.done and not asyncio.run(inst.is_active())

    async def _consume():
        return [d.event async for d in inst.subscribe(from_cursor=0)]

    replay = asyncio.run(_consume())
    assert replay == store.buffer_range("r_new", 0)
    assert replay, "重建实例回放不应为空"
    # 越权预期拿不到
    assert asyncio.run(KernelChatV2Run.from_redis("r_new", expect_user_id="other")) is None
    print("test_from_redis_readonly_replay OK")


def test_is_active_semantics():
    async def _t():
        run = KernelChatV2Run("r_a", session_id="c", coalescer=None)
        assert await run.is_active(), "构造窗口（task 未挂）应视为活跃"
        run.task = asyncio.create_task(asyncio.sleep(30))
        assert await run.is_active()
        run.task.cancel()
        try:
            await run.task
        except asyncio.CancelledError:
            pass
        assert not await run.is_active(), "驱动任务已死应视为不活跃（半死 run 不占 409 锁）"
        await run.finish()
        assert run.done and not await run.is_active()
    with_store(FakeStore())
    asyncio.run(_t())
    print("test_is_active_semantics OK")


def test_runtime_shutdown_sweeps_shared_pool():
    """内核监护：派生 runtime 共享基座 RunPool；shutdown 标 interrupted + store 落标
    + 唤醒订阅者，**不置终态**（任务由进程生命周期收走，恢复流程靠 store 标记找回）。"""
    from flops_agent.runtime import Runtime
    from flops_agent.runner import Runner
    from flops_agent.session import Session

    class _Idle(Runner):
        async def loop(self):
            while not self.run.interrupted:
                await asyncio.sleep(0.005)
            return RunStatus.STOPPED

    async def _t():
        store = FakeStore()
        base = Runtime(run_class=KernelChatV2Run, run_store=store)
        derived = base.with_overrides(runner=_Idle)
        assert derived.runs is base.runs, "派生 runtime 必须共享基座 RunPool"
        run = derived.start(Session("c1", owner_id="u"), None, run_id="r_sd")
        got = []

        async def _sub():
            async for d in run.subscribe(from_cursor=0):
                got.append(d)

        sub = asyncio.create_task(_sub())
        await asyncio.sleep(0.02)
        swept = await base.shutdown()
        assert swept == 1
        assert run.interrupted and not run.done, "shutdown 只打断不终结"
        assert ("interrupted", "r_sd") in store.marks
        await asyncio.wait_for(sub, timeout=1.0)   # 订阅者被哨兵唤醒关流
        await asyncio.wait_for(run.wait(), timeout=1.0)  # 驱动任务随后自行收尾
    asyncio.run(_t())
    print("test_runtime_shutdown_sweeps_shared_pool OK")


if __name__ == "__main__":
    test_store_buffer_live_parity()
    test_replay_parity_at_every_cursor()
    test_interrupted_mark_parity()
    test_from_redis_readonly_replay()
    test_is_active_semantics()
    test_runtime_shutdown_sweeps_shared_pool()
    print("ALL OK")
