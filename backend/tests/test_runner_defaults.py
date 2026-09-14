"""基类自带的默认行为 —— 产品不写一行代码就该拥有的东西。

这些不是「可选特性」，是服务型 agent 的正确性底线：
跑到一半崩了不丢进度、客户端能知道历史变了、干活期间来的新输入不被晾着。
第三方自己实现这三件事，写错了就是丢数据、界面错乱、消息被忽略。

同时验证 Database 协议的粒度是对的：常态（追加几条）只写那几条 ——
不必整段重写，也不必让调用方告诉后端「我这次只动了后面」。
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import Query, Runner, Runtime, Session  # noqa: E402
from flops_agent.entities import events as ev  # noqa: E402
from flops_agent.seams.database import InMemoryDatabase, sync_session  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def chunk(**delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=None)], usage=None)


def tool_chunk(name, args="{}"):
    return chunk(tool_calls=[SN(index=0, id="c1", type="function",
                                function=SN(name=name, arguments=args))])


class FakeLLM:
    def __init__(self, *steps):
        self.steps, self.calls = list(steps), 0

    async def acompletion(self, **kw):
        step = self.steps[self.calls] if self.calls < len(self.steps) else []
        self.calls += 1

        async def gen():
            for c in step:
                yield c
        return gen()


def ping():
    """工具。"""
    return {"ok": True}


class RecordingDatabase(InMemoryDatabase):
    """记下每次写操作，用来验证「只写差异」。"""

    def __init__(self):
        super().__init__()
        self.writes = []

    def append_messages(self, session_id, messages, **kw):
        self.writes.append(("append", len(messages)))
        super().append_messages(session_id, messages, **kw)

    def truncate_messages(self, session_id, *, keep, **kw):
        self.writes.append(("truncate", keep))
        super().truncate_messages(session_id, keep=keep, **kw)


# ── 落库是默认行为 ───────────────────────────────────────────────────────────

def test_persists_without_product_writing_any_code():
    async def go():
        db = InMemoryDatabase()
        db.create_session("s1")
        runtime = Runtime(llm=FakeLLM([chunk(content="答案")]), database=db)
        await runtime.start(Session("s1"), Query.text("问题")).wait()
        stored = db.load_messages("s1")
        assert [m["content"] for m in stored] == ["问题", "答案"]
    _run(go())
    print("test_persists_without_product_writing_any_code OK")


def test_persists_after_each_step_not_only_at_end():
    """一轮跑多步，第 N 步崩了不该丢前面几步。"""
    seen_counts = []

    class CrashAfterSecondStep(Runner):
        async def persist(self):
            await super().persist()
            seen_counts.append(self.runtime.database.count_messages("s1"))

    async def go():
        db = InMemoryDatabase()
        db.create_session("s1")
        runtime = Runtime(
            llm=FakeLLM([tool_chunk("ping")], [tool_chunk("ping")], [chunk(content="done")]),
            tools=[ping], database=db, runner=CrashAfterSecondStep,
        )
        await runtime.start(Session("s1"), Query.text("q")).wait()
        # 中途就落过库，而不是只在最后写一次
        assert len(seen_counts) >= 3 and seen_counts[0] < seen_counts[-1]
    _run(go())
    print("test_persists_after_each_step_not_only_at_end OK")


def test_persists_even_when_stopped():
    async def go():
        db = InMemoryDatabase()
        db.create_session("s1")
        gate, entered = asyncio.Event(), asyncio.Event()

        class Blocking:
            async def acompletion(self, **kw):
                async def gen():
                    entered.set()
                    await gate.wait()
                    yield chunk(content="late")
                return gen()

        runtime = Runtime(llm=Blocking(), database=db)
        run = runtime.start(Session("s1"), Query.text("问题"))
        await asyncio.wait_for(entered.wait(), 1)
        await run.stop()
        gate.set()
        await asyncio.wait_for(run.wait(), 1)
        assert [m["content"] for m in db.load_messages("s1")] == ["问题"]   # 用户那条没丢
    _run(go())
    print("test_persists_even_when_stopped OK")


def test_no_database_is_fine():
    """不配 database 也能跑 —— 最小路径不该被迫先搭存储。"""
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="hi")]))
        await runtime.start(Session("s1"), Query.text("q")).wait()
    _run(go())
    print("test_no_database_is_fine OK")


# ── 只写差异（协议粒度的检验）────────────────────────────────────────────────

def test_only_the_delta_is_written():
    """常态是追加几条 —— 不该整段重写，也不需要「我只动了后面」这类提示。"""
    async def go():
        db = RecordingDatabase()
        db.create_session("s1")
        session = Session("s1")
        runtime = Runtime(llm=FakeLLM([chunk(content="A")], [chunk(content="B")]),
                          database=db)
        await runtime.start(session, Query.text("一")).wait()
        await runtime.start(session, Query.text("二")).wait()
        assert all(kind == "append" for kind, _ in db.writes)
        assert all(n <= 2 for _, n in db.writes)      # 每次只写新增的那一两条
    _run(go())
    print("test_only_the_delta_is_written OK")


def test_truncation_syncs_as_truncate():
    """重新生成后历史变短 —— 同步成一次截断，而非全量重写。"""
    db = RecordingDatabase()
    db.create_session("s1")
    session = Session("s1", messages=[
        {"external_id": "u1", "role": "user", "content": "q"},
        {"external_id": "a1", "role": "assistant", "content": "旧"},
    ])
    sync_session(db, session)
    db.writes.clear()
    session.truncate_after("u1")
    assert sync_session(db, session) == -1
    assert db.writes == [("truncate", 1)]
    print("test_truncation_syncs_as_truncate OK")


# ── 历史变更通知 ─────────────────────────────────────────────────────────────

def test_history_changed_is_emitted_with_revision():
    async def go():
        db = InMemoryDatabase()
        db.create_session("s1")
        runtime = Runtime(llm=FakeLLM([tool_chunk("ping")], [chunk(content="done")]),
                          tools=[ping], database=db)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        changes = [e for e in events if isinstance(e, ev.HistoryChanged)]
        assert changes, "应当通知客户端历史已变更"
        assert changes[0].revision == 1
        assert changes[-1].message_count == 4          # user + assistant + tool + assistant
    _run(go())
    print("test_history_changed_is_emitted_with_revision OK")


# ── 回合边界的新输入 ─────────────────────────────────────────────────────────

def test_pending_input_continues_the_turn():
    """用户在 agent 干活时又发了一条 —— 不该晾着等他重发。"""
    class QueuedRunner(Runner):
        delivered = False

        async def pending_input(self):
            if QueuedRunner.delivered:
                return []
            QueuedRunner.delivered = True
            return [{"role": "user", "content": "补充一句"}]

    async def go():
        QueuedRunner.delivered = False
        llm = FakeLLM([chunk(content="第一答")], [chunk(content="第二答")])
        runtime = Runtime(llm=llm, runner=QueuedRunner)
        session = Session("s1")
        await runtime.start(session, Query.text("问题")).wait()
        assert llm.calls == 2                          # 没结束，接着跑了一步
        assert [m["content"] for m in session.messages] == [
            "问题", "第一答", "补充一句", "第二答",
        ]
    _run(go())
    print("test_pending_input_continues_the_turn OK")


def test_no_pending_input_ends_the_turn():
    async def go():
        llm = FakeLLM([chunk(content="答")], [chunk(content="不该发生")])
        await Runtime(llm=llm).start(Session("s1"), Query.text("q")).wait()
        assert llm.calls == 1
    _run(go())
    print("test_no_pending_input_ends_the_turn OK")


# ── 覆写时的取舍 ─────────────────────────────────────────────────────────────

def test_override_smaller_method_keeps_persistence():
    """只想换通知方式的产品，覆写 notify_history_changed 即可，落库照旧。"""
    class CustomNotify(Runner):
        async def notify_history_changed(self):
            await self.emit(ev.ProductEvent("my_sync", {"n": len(self.session)}))

    async def go():
        db = InMemoryDatabase()
        db.create_session("s1")
        runtime = Runtime(llm=FakeLLM([chunk(content="a")]), database=db,
                          runner=CustomNotify)
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        assert db.count_messages("s1") == 2                       # 落库没丢
        assert any(isinstance(e, ev.ProductEvent) for e in events)
        assert not any(isinstance(e, ev.HistoryChanged) for e in events)
    _run(go())
    print("test_override_smaller_method_keeps_persistence OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} DEFAULT-BEHAVIOR TESTS PASSED")
