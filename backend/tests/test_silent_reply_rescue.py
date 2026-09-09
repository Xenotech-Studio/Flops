"""静默救回 —— 「只思考不说话」的收束步带引导重发一次。

开放 reasoning 通道的模型会偶发把整段回复写在思考里、正文零 token 就 stop。
框架该做的：这条空 assistant 不落历史，追加一步带引导重发（prefill 续写或尾部
system 提示），把原思考合并进最终那条回复；重发仍哑则原样退化，绝不死循环。
"""
import asyncio
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import Query, Runtime, Session  # noqa: E402
from flops_agent.engine.runner import (  # noqa: E402
    SILENT_REPLY_CONTENT_PREFIX,
    SILENT_REPLY_REASONING_CUE,
)
from flops_agent.seams.database import InMemoryDatabase  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def chunk(**delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=None)], usage=None)


def tool_chunk(name, args="{}"):
    return chunk(tool_calls=[SN(index=0, id="c1", type="function",
                                function=SN(name=name, arguments=args))])


class FakeLLM:
    """按步给流；记下每次请求，供断言引导注入的形态。"""

    def __init__(self, *steps):
        self.steps, self.calls, self.requests = list(steps), 0, []

    async def acompletion(self, **kw):
        self.requests.append(kw)
        step = self.steps[self.calls] if self.calls < len(self.steps) else []
        self.calls += 1

        async def gen():
            for c in step:
                yield c
        return gen()


SILENT = [chunk(reasoning_content="其实答案是 42，我直接告诉用户就好。")]


def _session(db):
    db.create_session("s1")
    return Session("s1")


# ── 默认通道：尾部 system 提示 ───────────────────────────────────────────────

def test_silent_step_rescued_via_system_nudge():
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [chunk(reasoning_content="补个思考。"), chunk(content="答案是 42。")])
        runtime = Runtime(llm=llm, database=db)
        await runtime.start(_session(db), Query.text("答案是什么")).wait()

        # 重发那次请求：尾部多一条 system 引导，且带上了被救回的原思考
        assert llm.calls == 2
        tail = llm.requests[1]["messages"][-1]
        assert tail["role"] == "system"
        assert "其实答案是 42" in tail["content"]

        # 历史里只有一条 assistant：正文来自重发，原思考合并在最前
        stored = db.load_messages("s1")
        assert [m["role"] for m in stored] == ["user", "assistant"]
        assert stored[1]["content"] == "答案是 42。"
        assert stored[1]["reasoning_content"].startswith("其实答案是 42")
        assert "补个思考。" in stored[1]["reasoning_content"]
    _run(go())
    print("test_silent_step_rescued_via_system_nudge OK")


# ── prefill 通道 ────────────────────────────────────────────────────────────

def test_content_prefill_channel():
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [chunk(content="答案是 42。")])
        runtime = Runtime(
            llm=llm, database=db,
            reply_rescue_plan={"mode": "content_prefill", "flag": {"prefix": True}},
        )
        await runtime.start(_session(db), Query.text("答案是什么")).wait()

        tail = llm.requests[1]["messages"][-1]
        assert tail == {"role": "assistant",
                        "content": SILENT_REPLY_CONTENT_PREFIX, "prefix": True}

        stored = db.load_messages("s1")
        # 预填开头拼回正文；原思考保住
        assert stored[1]["content"] == SILENT_REPLY_CONTENT_PREFIX + "答案是 42。"
        assert stored[1]["reasoning_content"].startswith("其实答案是 42")
    _run(go())
    print("test_content_prefill_channel OK")


def test_reasoning_prefill_channel():
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [chunk(content="答案是 42。")])
        runtime = Runtime(
            llm=llm, database=db,
            reply_rescue_plan={"mode": "reasoning_prefill", "flag": {"partial": True}},
        )
        await runtime.start(_session(db), Query.text("答案是什么")).wait()

        tail = llm.requests[1]["messages"][-1]
        assert tail["role"] == "assistant" and tail["partial"] is True
        assert tail["reasoning_content"].startswith("其实答案是 42")
        assert tail["reasoning_content"].endswith(SILENT_REPLY_REASONING_CUE)

        stored = db.load_messages("s1")
        assert stored[1]["content"] == "答案是 42。"
        # 原思考 + 引导句都留在最终消息里（与 wire 一致，不藏改写）
        assert SILENT_REPLY_REASONING_CUE in stored[1]["reasoning_content"]
    _run(go())
    print("test_reasoning_prefill_channel OK")


def test_prefill_rescue_drops_tools_and_merges_overrides():
    """prefill 救回步不带 tools（DeepSeek prefix 与 function call 互斥，且救回
    步本就不需要工具）；plan.overrides（切 beta 端点等）并进请求 kwargs。"""
    def ping():
        return {"ok": True}

    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [chunk(content="答案是 42。")])
        runtime = Runtime(
            llm=llm, database=db, tools=[ping],
            reply_rescue_plan={"mode": "content_prefill", "flag": {"prefix": True},
                               "overrides": {"api_base": "https://x/beta"}},
        )
        await runtime.start(_session(db), Query.text("答案是什么")).wait()
        assert "tools" in llm.requests[0]
        assert "tools" not in llm.requests[1]
        assert llm.requests[1]["api_base"] == "https://x/beta"
    _run(go())
    print("test_prefill_rescue_drops_tools_and_merges_overrides OK")


def test_system_nudge_keeps_tools():
    """system 兜底通道不动 tools：模型完全可以用一次工具再作答。"""
    def ping():
        return {"ok": True}

    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [chunk(content="答案是 42。")])
        runtime = Runtime(llm=llm, database=db, tools=[ping])
        await runtime.start(_session(db), Query.text("答案是什么")).wait()
        assert "tools" in llm.requests[1]
    _run(go())
    print("test_system_nudge_keeps_tools OK")


# ── 边界：不误伤、不循环、可关断 ────────────────────────────────────────────

def test_normal_replies_untouched():
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM([chunk(reasoning_content="想一下。"), chunk(content="正常回复。")])
        runtime = Runtime(llm=llm, database=db)
        await runtime.start(_session(db), Query.text("你好")).wait()
        assert llm.calls == 1
        stored = db.load_messages("s1")
        assert stored[1]["content"] == "正常回复。"
    _run(go())
    print("test_normal_replies_untouched OK")


def test_totally_empty_response_is_not_rescued():
    """彻底空响应（连思考都没有）不是本机制的对象。"""
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM([])
        runtime = Runtime(llm=llm, database=db)
        await runtime.start(_session(db), Query.text("你好")).wait()
        assert llm.calls == 1                      # 没有重发
        stored = db.load_messages("s1")
        assert [m["role"] for m in stored] == ["user"]   # 也没有落空轮
    _run(go())
    print("test_totally_empty_response_is_not_rescued OK")


def test_rescue_fires_once_then_promotes_reasoning():
    """重发仍只思考（v4-flash 实测会无视引导）：最新思考提升为正文 —— 它就是
    模型想说的话，晾出来远胜沉默；原思考留在思考通道，绝不第二次武装。"""
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [chunk(reasoning_content="还是只想不说。")])
        runtime = Runtime(llm=llm, database=db)
        await runtime.start(_session(db), Query.text("答案是什么")).wait()
        assert llm.calls == 2
        stored = db.load_messages("s1")
        assert [m["role"] for m in stored] == ["user", "assistant"]
        assert stored[1]["content"] == "还是只想不说。"
        assert stored[1]["reasoning_content"] == "其实答案是 42，我直接告诉用户就好。"
    _run(go())
    print("test_rescue_fires_once_then_promotes_reasoning OK")


def test_rescue_step_totally_empty_degrades_quietly():
    """救回步彻底空（连思考都没有）：无可提升，原思考落轮、正文空（读时
    sentinel 兜底），不炸不循环。"""
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [])
        runtime = Runtime(llm=llm, database=db)
        await runtime.start(_session(db), Query.text("答案是什么")).wait()
        assert llm.calls == 2
        stored = db.load_messages("s1")
        assert stored[1]["content"] == ""
        assert stored[1]["reasoning_content"] == "其实答案是 42，我直接告诉用户就好。"
    _run(go())
    print("test_rescue_step_totally_empty_degrades_quietly OK")


def test_rescue_step_may_switch_to_tools():
    """救回步转头调工具也合法：思考合并进工具轮，循环照常走下去。"""
    def ping():
        return {"ok": True}

    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT, [tool_chunk("ping")], [chunk(content="查完了。")])
        runtime = Runtime(llm=llm, database=db, tools=[ping])
        await runtime.start(_session(db), Query.text("查一下")).wait()
        stored = db.load_messages("s1")
        assert [m["role"] for m in stored] == ["user", "assistant", "tool", "assistant"]
        assert stored[1]["tool_calls"]
        assert stored[1]["reasoning_content"].startswith("其实答案是 42")
        assert stored[3]["content"] == "查完了。"
    _run(go())
    print("test_rescue_step_may_switch_to_tools OK")


def test_kill_switch():
    async def go():
        db = InMemoryDatabase()
        llm = FakeLLM(SILENT)
        runtime = Runtime(llm=llm, database=db, rescue_silent_reply=False)
        await runtime.start(_session(db), Query.text("你好")).wait()
        assert llm.calls == 1
        stored = db.load_messages("s1")
        # 关断后回到旧行为：空正文 + 思考原样落轮
        assert stored[1]["content"] == "" and stored[1]["reasoning_content"]
    _run(go())
    print("test_kill_switch OK")


if __name__ == "__main__":
    test_silent_step_rescued_via_system_nudge()
    test_content_prefill_channel()
    test_reasoning_prefill_channel()
    test_prefill_rescue_drops_tools_and_merges_overrides()
    test_system_nudge_keeps_tools()
    test_normal_replies_untouched()
    test_totally_empty_response_is_not_rescued()
    test_rescue_fires_once_then_promotes_reasoning()
    test_rescue_step_totally_empty_degrades_quietly()
    test_rescue_step_may_switch_to_tools()
    test_kill_switch()
    print("all silent-reply-rescue tests OK")
