"""Run 单测 —— 执行与订阅分离的那套语义。

这是框架里最难写对的一块（锁、订阅者进出、游标缝合、收尾），也是我们区别于
「返回生成器」型 agent 库的地方。下面把契约里的每条主张都变成断言：

* 没人订阅时执行照样推进（客户端关掉标签页不影响后台任务）
* 多个订阅者各收各的
* 重连按游标不重不漏
* 补历史是合并段、追实时是原始事件，粒度不同是有意的
* 打断只置标志，由执行方正常收尾
"""
import asyncio
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.engine.execution import (  # noqa: E402
    Delivery,
    PassthroughCoalescer,
    Run,
    RunPool,
    RunStatus,
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class PairCoalescer:
    """每两个事件合成一个段 —— 用来制造「log 下标 ≠ 事件序号」的局面。"""

    def __init__(self):
        self.pending = []

    def feed(self, event):
        self.pending.append(event)
        if len(self.pending) == 2:
            merged = "+".join(self.pending)
            self.pending = []
            return [merged]
        return []

    def flush(self):
        if not self.pending:
            return []
        out = ["+".join(self.pending)]
        self.pending = []
        return out


# ── 执行与订阅分离 ───────────────────────────────────────────────────────────

def test_emits_without_any_subscriber():
    """没人订阅也照常推进 —— 客户端关掉标签页，后台任务不受影响。"""
    async def go():
        run = Run("r1", session_id="s1")
        await run.emit("a")
        await run.emit("b")
        assert run.cursor == 2
        assert run.subscriber_count == 0
        await run.finish()
        # 事后才来的订阅者仍能拿到全部历史
        got = [d.event async for d in run.subscribe(0)]
        assert got == ["a", "b"]
    _run(go())
    print("test_emits_without_any_subscriber OK")


def test_late_subscriber_gets_history_then_live():
    async def go():
        run = Run("r1")
        await run.emit("a")                    # 订阅前就发生了
        seen = []

        async def sub():
            async for d in run:
                seen.append((d.event, d.replayed))
                if len(seen) == 3:
                    return

        task = asyncio.create_task(sub())
        await asyncio.sleep(0)                 # 让订阅者挂上
        await run.emit("b")
        await run.emit("c")
        await asyncio.wait_for(task, 1)
        assert seen == [("a", True), ("b", False), ("c", False)]   # 先历史后实时
    _run(go())
    print("test_late_subscriber_gets_history_then_live OK")


def test_multiple_subscribers_each_get_everything():
    async def go():
        run = Run("r1")
        got = {"x": [], "y": []}

        async def sub(name):
            async for d in run:
                got[name].append(d.event)

        t1 = asyncio.create_task(sub("x"))
        t2 = asyncio.create_task(sub("y"))
        await asyncio.sleep(0)
        await run.emit("a")
        await run.emit("b")
        await run.finish()
        await asyncio.wait_for(asyncio.gather(t1, t2), 1)
        assert got["x"] == ["a", "b"] and got["y"] == ["a", "b"]
    _run(go())
    print("test_multiple_subscribers_each_get_everything OK")


# ── 游标：重连不重不漏 ───────────────────────────────────────────────────────

def test_reconnect_from_cursor_is_exact():
    async def go():
        run = Run("r1")
        for e in ["a", "b", "c"]:
            await run.emit(e)
        await run.finish()
        first = [d async for d in run.subscribe(0)]
        assert [d.event for d in first] == ["a", "b", "c"]
        # 「断线」在收到第二个之后：拿它的 cursor 回来续
        resumed = [d.event async for d in run.subscribe(first[1].cursor)]
        assert resumed == ["c"]                       # 不重不漏
    _run(go())
    print("test_reconnect_from_cursor_is_exact OK")


def test_subscribe_from_current_cursor_gets_only_new():
    async def go():
        run = Run("r1")
        await run.emit("old")
        start = run.cursor
        seen = []

        async def sub():
            async for d in run.subscribe(start):
                seen.append(d.event)

        task = asyncio.create_task(sub())
        await asyncio.sleep(0)
        await run.emit("new")
        await run.finish()
        await asyncio.wait_for(task, 1)
        assert seen == ["new"]                        # 不补旧的
    _run(go())
    print("test_subscribe_from_current_cursor_gets_only_new OK")


def test_cursor_is_not_event_count_when_coalescing():
    """核心警告的可执行版：合并后 log 下标 ≠ 事件序号，客户端数不出来。"""
    async def go():
        run = Run("r1", coalescer=PairCoalescer())
        for e in ["a", "b", "c", "d"]:
            await run.emit(e)
        assert run.cursor == 2                        # 4 个事件 → 2 个段
        await run.finish()
        got = [d.event async for d in run.subscribe(0)]
        assert got == ["a+b", "c+d"]                  # 历史是合并段，不是原始事件
    _run(go())
    print("test_cursor_is_not_event_count_when_coalescing OK")


def test_flush_on_finish_keeps_tail():
    """合并器有状态：不 flush 就会丢掉正攒着的那段。"""
    async def go():
        run = Run("r1", coalescer=PairCoalescer())
        await run.emit("a")
        await run.emit("b")
        await run.emit("c")                           # 落单，还攒在合并器里
        assert run.cursor == 1
        await run.finish()
        assert run.cursor == 2
        got = [d.event async for d in run.subscribe(0)]
        assert got == ["a+b", "c"]                    # 尾巴没丢
    _run(go())
    print("test_flush_on_finish_keeps_tail OK")


def test_passthrough_cursor_equals_event_index():
    async def go():
        run = Run("r1", coalescer=PassthroughCoalescer())
        await run.emit("a")
        await run.emit("b")
        assert run.cursor == 2                        # 不合并时游标就是事件序号
    _run(go())
    print("test_passthrough_cursor_equals_event_index OK")


# ── 终态与打断 ───────────────────────────────────────────────────────────────

def test_finish_wakes_subscribers_and_is_idempotent():
    async def go():
        run = Run("r1")
        done = asyncio.Event()

        async def sub():
            async for _ in run:
                pass
            done.set()

        asyncio.create_task(sub())
        await asyncio.sleep(0)
        await run.finish()
        await asyncio.wait_for(done.wait(), 1)        # 订阅者被唤醒并结束
        assert run.done and run.status is RunStatus.DONE
        await run.finish(RunStatus.FAILED)            # 幂等：不改终态
        assert run.status is RunStatus.DONE
    _run(go())
    print("test_finish_wakes_subscribers_and_is_idempotent OK")


def test_stop_only_sets_flag():
    """打断不强杀 —— 执行方在检查点看到标志后自己正常收尾。"""
    async def go():
        run = Run("r1")
        assert run.stop_requested is False
        await run.stop()
        assert run.stop_requested is True
        assert run.done is False                      # 还没结束，等执行方收尾
        await run.emit("still-emitting")              # 标志不阻断写入
        await run.finish(RunStatus.STOPPED)
        assert run.status is RunStatus.STOPPED
    _run(go())
    print("test_stop_only_sets_flag OK")


def test_wait_returns_final_status():
    async def go():
        run = Run("r1")
        asyncio.create_task(run.finish(RunStatus.SUSPENDED))
        assert await asyncio.wait_for(run.wait(), 1) is RunStatus.SUSPENDED
    _run(go())
    print("test_wait_returns_final_status OK")


def test_failed_run_carries_error():
    async def go():
        run = Run("r1")
        err = ValueError("boom")
        await run.finish(RunStatus.FAILED, error=err)
        assert run.status is RunStatus.FAILED and run.error is err
    _run(go())
    print("test_failed_run_carries_error OK")


# ── RunPool ──────────────────────────────────────────────────────────────────

def test_pool_finds_by_session_and_id():
    run = Run("r1", session_id="s1")
    pool = RunPool()
    pool.add(run)
    assert pool.find("s1") is run
    assert pool.get("r1") is run
    assert pool.find("nope") is None and len(pool) == 1
    pool.discard(run)
    assert pool.find("s1") is None and len(pool) == 0
    print("test_pool_finds_by_session_and_id OK")


def test_pool_one_run_per_session():
    """同一场对话同时只允许一轮在跑 —— 后来的顶掉前一个索引。"""
    pool = RunPool()
    old, new = Run("r1", session_id="s1"), Run("r2", session_id="s1")
    pool.add(old)
    pool.add(new)
    assert pool.find("s1") is new
    assert pool.get("r1") is old              # 按 id 仍可取到旧的（重连用）
    print("test_pool_one_run_per_session OK")


def test_pool_discard_does_not_evict_newer_run():
    pool = RunPool()
    old, new = Run("r1", session_id="s1"), Run("r2", session_id="s1")
    pool.add(old)
    pool.add(new)
    pool.discard(old)                          # 旧的收尾时不该带走新的索引
    assert pool.find("s1") is new
    print("test_pool_discard_does_not_evict_newer_run OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} RUN TESTS PASSED")
