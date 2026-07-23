"""Runtime 端到端单测 —— 契约第一次真的跑起来。

这组测试是**契约的可执行检验**：白皮书里写的「最小路径三行」「多轮」「工具调用」
「打断」「重连」，在这里逐条真的跑一遍。跑不通就说明设计有洞，而不是文档写错。

用假 LLM（回放固定 chunk）+ 普通 Python 函数当工具，不碰网络与数据库。
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import (  # noqa: E402
    Query,
    Run,
    RunStatus,
    Runner,
    Runtime,
    Session,
)
from flops_agent.entities import events as ev  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def chunk(**delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=None)], usage=None)


def tool_chunk(index=0, cid="c1", name=None, args=None):
    return chunk(tool_calls=[SN(index=index, id=cid, type="function",
                                function=SN(name=name, arguments=args))])


class FakeLLM:
    """按步回放固定 chunk 列表。"""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = 0
        self.last_request = None

    async def acompletion(self, **kw):
        self.last_request = kw
        step = self.steps[self.calls] if self.calls < len(self.steps) else []
        self.calls += 1

        async def gen():
            for c in step:
                yield c
        return gen()


def get_weather(city):
    """查天气。"""
    return {"city": city, "temp_c": 21}


# ── 最小路径：白皮书第一段示例 ───────────────────────────────────────────────

def test_minimal_path_three_lines():
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="你好"), chunk(content="世界")]))
        got = [e async for e in runtime.ask("在吗")]
        texts = [e.text for e in got if isinstance(e, ev.TextDelta)]
        assert texts == ["你好", "世界"]
        assert any(isinstance(e, ev.LoopFinished) for e in got)
    _run(go())
    print("test_minimal_path_three_lines OK")


def test_ask_yields_events_not_deliveries():
    """一次性问答不涉及重连，游标是多余负担 —— 直接给事件。"""
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="hi")]))
        first = None
        async for e in runtime.ask("x"):
            first = e
            break
        assert isinstance(first, ev.TextDelta)
    _run(go())
    print("test_ask_yields_events_not_deliveries OK")


# ── Session：多轮、历史累积 ──────────────────────────────────────────────────

def test_multi_turn_accumulates_history():
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="A")], [chunk(content="B")]))
        session = Session("s1")
        for text in ("第一问", "第二问"):
            run = runtime.start(session, Query.text(text))
            await run.wait()
        roles = [m["role"] for m in session.messages]
        assert roles == ["user", "assistant", "user", "assistant"]
        assert session.messages[-1]["content"] == "B"
        # 第二次请求带上了完整历史
        assert len(runtime.llm.last_request["messages"]) == 4
    _run(go())
    print("test_multi_turn_accumulates_history OK")


def test_empty_query_continues_from_state():
    """无 Query = 从现状接着跑。尾条是半截回复 → 就地续写而非新增。"""
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content=" 后半截")]))
        session = Session("s1", messages=[
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "前半截"},
        ])
        run = runtime.start(session)                  # 不给 query
        await run.wait()
        assert len(session.messages) == 2             # 没新增消息
        assert session.messages[-1]["content"] == "前半截 后半截"
    _run(go())
    print("test_empty_query_continues_from_state OK")


def test_regenerate_is_truncate_plus_run():
    """重新生成不是一种 Query —— 是「截断历史」+「无输入地跑」两步。"""
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="新答案")]))
        session = Session("s1", messages=[
            {"_msg_id": "u1", "role": "user", "content": "q"},
            {"_msg_id": "a1", "role": "assistant", "content": "旧答案"},
        ])
        session.truncate_after("u1")                  # 第一步：丢掉旧答案
        run = runtime.start(session)                  # 第二步：无输入地跑
        await run.wait()
        assert [m["content"] for m in session.messages] == ["q", "新答案"]
    _run(go())
    print("test_regenerate_is_truncate_plus_run OK")


# ── 工具调用 ─────────────────────────────────────────────────────────────────

def test_tool_call_round_trip():
    async def go():
        runtime = Runtime(
            llm=FakeLLM(
                [tool_chunk(name="get_weather", args='{"city": "Paris"}')],
                [chunk(content="巴黎 21 度")],
            ),
            tools=[get_weather],
        )
        session = Session("s1")
        run = runtime.start(session, Query.text("巴黎天气"))
        events = [d.event async for d in run]
        results = [e for e in events if isinstance(e, ev.ToolResult)]
        assert results and results[0].result == {"city": "Paris", "temp_c": 21}
        roles = [m["role"] for m in session.messages]
        assert roles == ["user", "assistant", "tool", "assistant"]
    _run(go())
    print("test_tool_call_round_trip OK")


def test_tool_schema_derived_from_callable():
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="ok")]), tools=[get_weather])
        run = runtime.start(Session("s1"), Query.text("x"))
        await run.wait()
        schemas = runtime.llm.last_request["tools"]
        assert schemas[0]["function"]["name"] == "get_weather"
        assert "city" in schemas[0]["function"]["parameters"]["properties"]
    _run(go())
    print("test_tool_schema_derived_from_callable OK")


# ── Runner 继承：产品扩展点 ──────────────────────────────────────────────────

def test_subclass_overrides_a_step():
    """产品继承 Runner 覆写步骤 —— 这是「钩子 + scratch」的替代品。"""
    class MyRunner(Runner):
        async def build_request(self):
            request = await super().build_request()
            request["messages"] = [{"role": "system", "content": "你是助手"}] + request["messages"]
            return request

    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="ok")]), runner=MyRunner)
        run = runtime.start(Session("s1"), Query.text("hi"))
        await run.wait()
        assert runtime.llm.last_request["messages"][0]["role"] == "system"
    _run(go())
    print("test_subclass_overrides_a_step OK")


def test_subclass_state_lives_on_self():
    """一轮的中间状态挂在实例上 —— 不再需要共享字典。"""
    class CountingRunner(Runner):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.chunks_seen = 0          # 这就是原来的 scratch 键

        async def on_chunk(self, chunk):
            await super().on_chunk(chunk)
            self.chunks_seen += 1

        async def finalize(self, status):
            self.run.chunks_seen = self.chunks_seen   # 借 run 把结果带出来
            await super().finalize(status)

    async def go():
        runtime = Runtime(
            llm=FakeLLM([chunk(content="a"), chunk(content="b"), chunk(content="c")]),
            runner=CountingRunner,
        )
        run = runtime.start(Session("s1"), Query.text("x"))
        await run.wait()
        assert run.chunks_seen == 3
    _run(go())
    print("test_subclass_state_lives_on_self OK")


def test_before_tool_can_deny():
    class GatedRunner(Runner):
        async def before_tool(self, call):
            return False, {"error": "被安全策略拒绝"}

    async def go():
        runtime = Runtime(
            llm=FakeLLM([tool_chunk(name="get_weather", args='{"city":"X"}')],
                        [chunk(content="好的")]),
            tools=[get_weather], runner=GatedRunner,
        )
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        result = [e for e in events if isinstance(e, ev.ToolResult)][0]
        assert result.result == {"error": "被安全策略拒绝"}
        assert not any(isinstance(e, ev.ToolExecuting) for e in events)   # 没执行
    _run(go())
    print("test_before_tool_can_deny OK")


# ── 打断与重连 ───────────────────────────────────────────────────────────────

class BlockingLLM:
    """卡在第一个 chunk 上，直到被放行 —— 用来造出「正在跑」的真实状态。

    假 LLM 若从不 await，整轮会在调用方的第一个 sleep(0) 里跑完，
    根本来不及打断（那是测试假象，不是产品行为）。
    """

    def __init__(self):
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    async def acompletion(self, **kw):
        async def gen():
            self.entered.set()
            await self.gate.wait()          # 真的挂在这
            yield chunk(content="late")
        return gen()


def test_stop_ends_run_as_stopped():
    async def go():
        llm = BlockingLLM()
        runtime = Runtime(llm=llm)
        run = runtime.start(Session("s1"), Query.text("q"))
        await asyncio.wait_for(llm.entered.wait(), 1)   # 确认真的在跑
        assert runtime.runs.find("s1") is run
        assert await runtime.stop("s1") is True          # 按会话找到并打断
        llm.gate.set()                                   # 放行，让它走到检查点
        assert await asyncio.wait_for(run.wait(), 1) is RunStatus.STOPPED
    _run(go())
    print("test_stop_ends_run_as_stopped OK")


def test_stop_unknown_session_returns_false():
    async def go():
        assert await Runtime(llm=FakeLLM()).stop("nope") is False
    _run(go())
    print("test_stop_unknown_session_returns_false OK")


def test_second_client_reconnects_by_cursor():
    """跑完之后另一个客户端仍能补历史 —— 执行与订阅分离的实证。"""
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="a"), chunk(content="b")]))
        run = runtime.start(Session("s1"), Query.text("q"))
        first = [d async for d in run]                  # 第一个客户端全收
        assert len(first) >= 2
        again = [d.event async for d in run.subscribe(first[0].cursor)]
        assert len(again) == len(first) - 1             # 从游标续，不重不漏
    _run(go())
    print("test_second_client_reconnects_by_cursor OK")


def test_run_leaves_pool_when_finished():
    async def go():
        runtime = Runtime(llm=FakeLLM([chunk(content="x")]))
        run = runtime.start(Session("s1"), Query.text("q"))
        await run.wait()
        await asyncio.sleep(0)
        assert runtime.runs.find("s1") is None          # 跑完即离池
    _run(go())
    print("test_run_leaves_pool_when_finished OK")


# ── 失败与边界 ───────────────────────────────────────────────────────────────

def test_llm_failure_marks_run_failed():
    class BoomLLM:
        async def acompletion(self, **kw):
            raise RuntimeError("provider down")

    async def go():
        run = Runtime(llm=BoomLLM()).start(Session("s1"), Query.text("q"))
        assert await asyncio.wait_for(run.wait(), 1) is RunStatus.FAILED
        assert isinstance(run.error, RuntimeError)
    _run(go())
    print("test_llm_failure_marks_run_failed OK")


def test_tool_exception_becomes_error_result():
    def boom():
        raise ValueError("坏了")

    async def go():
        runtime = Runtime(
            llm=FakeLLM([tool_chunk(name="boom", args="{}")], [chunk(content="收到")]),
            tools=[boom],
        )
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        result = [e for e in events if isinstance(e, ev.ToolResult)][0]
        assert "坏了" in result.result["error"]
        assert run.status is RunStatus.DONE            # 工具失败不该炸整轮
    _run(go())
    print("test_tool_exception_becomes_error_result OK")


def test_max_steps_stops_the_loop():
    async def go():
        runtime = Runtime(
            llm=FakeLLM(*[[tool_chunk(name="get_weather", args='{"city":"X"}')]] * 5),
            tools=[get_weather], max_steps=2,
        )
        run = runtime.start(Session("s1"), Query.text("q"))
        events = [d.event async for d in run]
        finished = [e for e in events if isinstance(e, ev.LoopFinished)]
        assert finished and finished[0].reason == "max_steps"
        assert runtime.llm.calls == 2
    _run(go())
    print("test_max_steps_stops_the_loop OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} RUNTIME E2E TESTS PASSED")
