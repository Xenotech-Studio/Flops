"""读时投影覆写点：历史 ≠ wire。

框架默认恒等（历史即 wire），产品覆写接自己的压缩 / 裁剪。关键性质是**每次组装请求都现算**——
增量维护一份平行 wire 列表的做法，每个往历史追加的地方都得记得同步，漏一处就静默错位。
"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import Agent, InMemoryDatabase, Query, Runner, Runtime  # noqa: E402
from flops_agent.engine.execution import RunStatus  # noqa: E402


def _chunk(content=None):
    return SN(choices=[SN(delta=SN(content=content, reasoning_content=None, tool_calls=None),
                          finish_reason=None, index=0)], usage=None)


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


def test_default_projection_is_identity():
    async def go():
        llm = ScriptedLLM([_chunk("hi")])
        rt = Runtime(llm=llm, database=InMemoryDatabase())
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query.text("在吗"))
        _ = [d async for d in run.subscribe()]
        assert run.status is RunStatus.DONE
        sent = llm.seen[0]
        assert [(m["role"], m["content"]) for m in sent] == [("user", "在吗")], sent
        assert sent[0] is not s.messages[0] or sent == s.messages, "默认投影就是历史本身"
    asyncio.run(go())
    print("test_default_projection_is_identity OK")


def test_projection_is_recomputed_every_request_and_never_touches_history():
    """两步：第二步的投影必须看见第一步刚落进历史的那条 assistant —— 现算才做得到。
    同时历史本身不受投影影响（投影是读出来的，不写回）。"""
    calls = {"n": 0}

    class Projecting(Runner):
        async def project_messages(self):
            calls["n"] += 1
            # 典型投影：早期区段折成一条 system 摘要 + 尾部逐条
            tail = self.messages[-2:]
            return [{"role": "system", "content": f"前情摘要（共 {len(self.messages)} 条）"}] + [
                {k: v for k, v in m.items() if k != "id"} for m in tail
            ]

        async def should_continue(self):
            return self.step == 0        # 跑满两步

    async def go():
        llm = ScriptedLLM([_chunk("第一步")], [_chunk("第二步")])
        rt = Runtime(llm=llm, database=InMemoryDatabase(), runner=Projecting)
        s = await rt.load_session("s2", owner_id="u1")
        run = rt.start(s, Query.text("开始"))
        _ = [d async for d in run.subscribe()]
        assert run.status is RunStatus.DONE
        assert calls["n"] == 2, "每次组装请求都要现算"
        first, second = llm.seen
        assert first[0]["content"] == "前情摘要（共 1 条）"
        assert [m["content"] for m in first[1:]] == ["开始"]
        # 第二步：第一步的 assistant 已落历史，投影必须带上它
        assert second[0]["content"] == "前情摘要（共 2 条）"
        assert [m["content"] for m in second[1:]] == ["开始", "第一步"]
        # 投影是读出来的：造出来的 system 摘要绝不能落进历史
        assert not any(m.get("role") == "system" for m in s.messages)
        assert [m["role"] for m in s.messages] == ["user", "assistant"]
    asyncio.run(go())
    print("test_projection_is_recomputed_every_request_and_never_touches_history OK")


def test_identity_and_persona_ride_on_top_of_the_projection():
    """身份 system 拼在投影之上，不是拼在原始历史之上。"""
    class Trimming(Runner):
        async def project_messages(self):
            return [{"role": "user", "content": "投影后的唯一一条"}]

    class Persona(Agent):
        async def persona(self, session, *, query=None):
            return "你是助手"

    async def go():
        llm = ScriptedLLM([_chunk("ok")])
        rt = Runtime(llm=llm, database=InMemoryDatabase(), runner=Trimming, agent=Persona())
        s = await rt.load_session("s3", owner_id="u1")
        s.append({"role": "user", "content": "第一句"})
        s.append({"role": "assistant", "content": "第二句"})
        run = rt.start(s, Query.text("第三句"))
        _ = [d async for d in run.subscribe()]
        sent = llm.seen[0]
        assert sent[0]["role"] == "system" and "你是助手" in sent[0]["content"]
        assert [m["content"] for m in sent[1:]] == ["投影后的唯一一条"], "原始历史不该漏进请求"
    asyncio.run(go())
    print("test_identity_and_persona_ride_on_top_of_the_projection OK")


if __name__ == "__main__":
    test_default_projection_is_identity()
    test_projection_is_recomputed_every_request_and_never_touches_history()
    test_identity_and_persona_ride_on_top_of_the_projection()
