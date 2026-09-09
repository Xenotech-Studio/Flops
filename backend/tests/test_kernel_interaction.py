"""人在回路归框架：工具要问人 → 挂起；用户回应以 ANSWER 贡献起下一轮 → 框架注入成工具结果 → 模型接着跑。"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import (  # noqa: E402
    Contributor, InMemoryDatabase, Query, Runner, Runtime, ToolRegistry, register_ask_user_question,
)
from flops_agent.engine.execution import RunStatus  # noqa: E402
from flops_agent.engine.interaction import InteractionRequest  # noqa: E402
from flops_agent.entities import events as ev  # noqa: E402


def _tool(name):
    return {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}}


def _chunk(content=None, calls=None):
    d = {"content": content, "reasoning_content": None, "tool_calls": None}
    if calls:
        d["tool_calls"] = [SN(index=i, id=cid, type="function", function=SN(name=n, arguments=json.dumps(a))) for i, (cid, n, a) in enumerate(calls)]
    return SN(choices=[SN(delta=SN(**d), finish_reason=None, index=0)], usage=None)


class ScriptedLLM:
    def __init__(self, *steps):
        self.steps, self.i, self.seen = list(steps), 0, []

    async def acompletion(self, **req):
        self.seen.append([dict(m) for m in req["messages"]])
        step = self.steps[self.i]; self.i += 1
        async def gen():
            for c in step:
                yield c
        return gen()


def _registry():
    reg = ToolRegistry()
    register_ask_user_question(reg)
    async def ping():
        return {"ok": True}
    reg.register_tool("/tools", "ping", _tool("ping"), ping)
    async def deploy(arguments, ctx):
        return InteractionRequest(kind="confirm", payload={"what": "rm -rf build/"})
    reg.register_tool("/tools", "deploy", _tool("deploy"))
    reg.register_unified_handler("/tools", "deploy", deploy)
    return reg


QUESTION = {"questions": [{"question": "继续吗？", "options": ["是", "否"]}]}


def test_ask_suspends_and_answer_resumes():
    async def go():
        db = InMemoryDatabase()
        llm = ScriptedLLM(
            [_chunk(calls=[("c1", "ask_user_question", QUESTION), ("c2", "ping", {})])],   # 第二个调用没轮到执行 → 挂起时截掉
            [_chunk(content="好的，继续。")],
        )
        rt = Runtime(llm=llm, registry=_registry(), database=db)
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query(content="帮我部署", by=Contributor.USER))
        events = [d.event async for d in run.subscribe()]
        kinds = [type(e).__name__ for e in events]
        assert run.status is RunStatus.SUSPENDED, kinds
        assert kinds.index("InteractionRequested") < kinds.index("Suspended")
        req = next(e for e in events if isinstance(e, ev.InteractionRequested))
        assert req.kind == "ask_user_question" and req.tool_call_id == "c1" and req.payload["questions"][0]["question"] == "继续吗？"
        pending = s.pending_interaction
        assert pending and pending["tool_call_id"] == "c1" and pending["kind"] == "ask_user_question"
        assert (db.load_meta("s1", owner_id="u1") or {}).get(s.suspended_field), "挂起标记已落盘"
        last_assistant = [m for m in s.messages if m.get("role") == "assistant"][-1]
        assert [tc["id"] for tc in last_assistant["tool_calls"]] == ["c1"], "挂起调用之后的 tool_calls 被裁掉"
        assert not any(m.get("role") == "tool" for m in s.messages), "挂起时不落工具结果"

        # ── 用户回应：ANSWER 贡献起下一轮 ──
        s2 = await rt.load_session("s1", owner_id="u1")
        run2 = rt.start(s2, Query(content=[{"question": "继续吗？", "answer": "是"}], by=Contributor.ANSWER))
        events2 = [d.event async for d in run2.subscribe()]
        kinds2 = [type(e).__name__ for e in events2]
        assert run2.status is RunStatus.DONE, kinds2
        resolved = next(e for e in events2 if isinstance(e, ev.InteractionResolved))
        assert resolved.tool_call_id == "c1" and resolved.result["answers"][0]["answer"] == "是"
        tool_msg = next(m for m in s2.messages if m.get("role") == "tool")
        assert tool_msg["tool_call_id"] == "c1" and "是" in tool_msg["content"]
        assert not any(m.get("role") == "user" and m.get("content") and "answer" in json.dumps(m.get("content")) for m in s2.messages), "回应不是 user 消息"
        assert s2.pending_interaction is None and not (db.load_meta("s1", owner_id="u1") or {}).get(s2.suspended_field)
        # 模型在续起那步看到的历史：assistant(tool_call c1) → tool(答案)
        seen = llm.seen[-1]
        assert seen[-1]["role"] == "tool" and seen[-1]["tool_call_id"] == "c1"
        assert seen[-2]["role"] == "assistant" and seen[-2]["tool_calls"][0]["id"] == "c1"
    asyncio.run(go())
    print("test_ask_suspends_and_answer_resumes OK")


def test_answer_without_pending_or_twice_is_a_noop():
    async def go():
        llm = ScriptedLLM([_chunk(content="never")])
        rt = Runtime(llm=llm, registry=_registry(), database=InMemoryDatabase())
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query(content="是", by=Contributor.ANSWER))
        events = [d.event async for d in run.subscribe()]
        fin = next(e for e in events if isinstance(e, ev.LoopFinished))
        assert fin.reason == "no_pending_interaction" and llm.seen == [], "没有待答交互：不调模型直接收束"
        assert s.messages == [], "回应不落历史"
    asyncio.run(go())
    print("test_answer_without_pending_or_twice_is_a_noop OK")


def test_host_resolves_other_interaction_kinds():
    """确认类交互：产品层在 resolve_interaction 里把「同意」翻成真正执行、把「拒绝」翻成拒绝结果。"""
    async def go():
        class Host(Runner):
            async def resolve_interaction(self, pending, query):
                if pending["kind"] == "confirm":
                    if query.content == "approve":
                        return {"success": True, "executed": pending["payload"]["what"]}
                    if query.content == "reject":
                        return {"success": False, "error": "用户拒绝"}
                    return None
                return await super().resolve_interaction(pending, query)

        llm = ScriptedLLM([_chunk(calls=[("d1", "deploy", {})])], [_chunk(content="done")])
        rt = Runtime(llm=llm, registry=_registry(), database=InMemoryDatabase(), runner=Host)
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query(content="部署", by=Contributor.USER))
        async for _ in run.subscribe():
            pass
        assert run.status is RunStatus.SUSPENDED and s.pending_interaction["kind"] == "confirm"
        # 回应缺失（None）→ 收束不调模型；再回应 approve → 注入并续跑
        run2 = rt.start(s, Query(content="", by=Contributor.ANSWER))
        async for _ in run2.subscribe():
            pass
        assert run2.status is RunStatus.DONE and s.pending_interaction is not None, "还没法定：标记保留"
        run3 = rt.start(s, Query(content="approve", by=Contributor.ANSWER))
        async for _ in run3.subscribe():
            pass
        tool_msg = next(m for m in s.messages if m.get("role") == "tool")
        assert json.loads(tool_msg["content"])["executed"] == "rm -rf build/" and s.pending_interaction is None
    asyncio.run(go())
    print("test_host_resolves_other_interaction_kinds OK")


def test_suspend_persists_truncation_and_answer_rebuilds_missing_call():
    """挂起截尾要落库（中段改动 persist 差异同步看不见，suspend_for 单条重写）；续起时挂起调用
    若已不在历史里（被后续改写 / 解密丢失），补一条合成 assistant 调用让工具结果成对有效。"""
    async def go():
        db = InMemoryDatabase()
        llm = ScriptedLLM(
            [_chunk(calls=[("c1", "ask_user_question", QUESTION), ("c2", "ping", {})])],
            [_chunk(content="继续。")],
        )
        rt = Runtime(llm=llm, registry=_registry(), database=db)
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query(content="问我", by=Contributor.USER))
        async for _ in run.subscribe():
            pass
        stored = db.load_messages("s1", owner_id="u1")
        stored_assistant = [m for m in stored if m.get("role") == "assistant"][-1]
        assert [tc["id"] for tc in stored_assistant["tool_calls"]] == ["c1"], "截尾后的 assistant 已落库"
        # 挂起调用从历史里消失（模拟被改写）
        s.messages[:] = [m for m in s.messages if m.get("role") != "assistant"]
        run2 = rt.start(s, Query(content=[{"answer": "是"}], by=Contributor.ANSWER))
        events = [d.event async for d in run2.subscribe()]
        assert run2.status is RunStatus.DONE
        roles = [m.get("role") for m in s.messages]
        i = roles.index("tool")
        assert s.messages[i - 1]["role"] == "assistant" and s.messages[i - 1]["tool_calls"][0]["id"] == "c1", "补了合成调用"
        resolved = next(e for e in events if isinstance(e, ev.InteractionResolved))
        assert resolved.tool_call_id == "c1" and resolved.result["answers"] == [{"answer": "是"}]
        wire = llm.seen[-1]
        assert any(m.get("role") == "tool" and m.get("tool_call_id") == "c1" for m in wire), "模型看到了答案"
    asyncio.run(go())
    print("test_suspend_persists_truncation_and_answer_rebuilds_missing_call OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} INTERACTION TESTS PASSED")
