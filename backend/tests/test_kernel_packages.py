"""工具包的会话状态归内核：开关包改 Session、落盘走 patch_meta；导航工具是内核自带的；
截断历史后能从历史重放出已开包。"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import (  # noqa: E402
    Contributor, InMemoryDatabase, Query, Runtime, Session, ToolRegistry, register_navigation_tools,
)
from flops_agent.entities import events as ev  # noqa: E402


def _tool(name):
    return {"type": "function", "function": {"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}}


def _chunk(content=None, calls=None):
    d = {"content": content, "reasoning_content": None, "tool_calls": None}
    if calls:
        d["tool_calls"] = [SN(index=i, id=f"c{i}", type="function", function=SN(name=n, arguments=json.dumps(a))) for i, (n, a) in enumerate(calls)]
    return SN(choices=[SN(delta=SN(**d), finish_reason=None, index=0)], usage=None)


class ScriptedLLM:
    def __init__(self, *steps):
        self.steps, self.i = list(steps), 0

    async def acompletion(self, **req):
        step = self.steps[self.i]; self.i += 1
        async def gen():
            for c in step:
                yield c
        return gen()


def _registry():
    reg = ToolRegistry()
    register_navigation_tools(reg)
    reg.register_package("/tools/weather", name="天气", description="查天气")
    async def get_weather(city: str = "上海"):
        return {"city": city, "temp": 26}
    reg.register_tool("/tools/weather", "get_weather", _tool("get_weather"), get_weather)
    reg.register_package("/tools/empty", name="空包", description="没工具")
    return reg


def test_open_and_close_change_session_and_persist():
    async def go():
        db = InMemoryDatabase()
        rt = Runtime(registry=_registry(), database=db)
        s = await rt.load_session("s1", owner_id="u1")
        assert s.opened_packages == []
        r = rt.open_packages(s, ["/tools/weather"])
        assert r["success"] and r["opened_tool_packages"] == ["/tools/weather"] and "已打开 1 个" in r["message"]
        assert s.opened_packages == ["/tools/weather"]
        assert (db.load_meta("s1", owner_id="u1") or {}).get("opened_tool_packages") == ["/tools/weather"], "落盘经 patch_meta"
        assert rt.open_packages(s, ["/tools/nope"])["error"].startswith("工具包不存在或为空")
        assert rt.open_packages(s, ["/tools/empty"])["error"].startswith("工具包不存在或为空"), "没工具的包不可开"
        assert rt.open_packages(s, ["bad"])["error"].startswith("无效的工具包路径")
        assert rt.open_packages(s, "x")["error"] == "无效的工具包路径: x（必须以 /tools/ 开头）"
        assert rt.open_packages(s, ["/tools"])["error"] == "未提供可打开的有效工具包路径"
        r = rt.close_packages(s, ["/tools/weather", "/tools/whatever"])
        assert r["success"] and s.opened_packages == [] and "已关闭 2 个" in r["message"]
    asyncio.run(go())
    print("test_open_and_close_change_session_and_persist OK")


def test_navigation_tools_run_inside_the_kernel_loop():
    """模型先开包再调包里的工具：两步都走内核默认执行器与注册表，不需要产品代码。"""
    async def go():
        llm = ScriptedLLM(
            [_chunk(calls=[("open_tool_packages", {"package_paths": ["/tools/weather"]})])],
            [_chunk(calls=[("get_weather", {"city": "北京"})])],
            [_chunk(content="北京 26 度。")],
        )
        rt = Runtime(llm=llm, registry=_registry(), database=InMemoryDatabase())
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query(content="北京天气", by=Contributor.USER))
        events = [d.event async for d in run.subscribe()]
        results = [e for e in events if isinstance(e, ev.ToolResult)]
        assert len(results) == 2, [type(e).__name__ for e in events]
        assert s.opened_packages == ["/tools/weather"]
        tool_msgs = [m for m in s.messages if m.get("role") == "tool"]
        assert "已打开 1 个工具包" in json.dumps(tool_msgs[0].get("content"), ensure_ascii=False)
        assert "北京" in json.dumps(tool_msgs[1].get("content"), ensure_ascii=False)
        assert run.status.name == "DONE"
    asyncio.run(go())
    print("test_navigation_tools_run_inside_the_kernel_loop OK")


def test_tool_in_unopened_package_is_gated():
    async def go():
        llm = ScriptedLLM([_chunk(calls=[("get_weather", {})])], [_chunk(content="好。")])
        rt = Runtime(llm=llm, registry=_registry(), database=InMemoryDatabase())
        s = await rt.load_session("s1", owner_id="u1")
        run = rt.start(s, Query(content="天气", by=Contributor.USER))
        async for _ in run.subscribe():
            pass
        tool_msg = next(m for m in s.messages if m.get("role") == "tool")
        body = json.dumps(tool_msg.get("content"), ensure_ascii=False)
        assert "open_tool_packages" in body and "/tools/weather" in body
    asyncio.run(go())
    print("test_tool_in_unopened_package_is_gated OK")


def test_replay_opened_packages_from_history():
    hist = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "tool_calls": [{"function": {"name": "open_tool_packages", "arguments": json.dumps({"package_paths": ["/tools/a", "/tools/b"]})}}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "close_tool_packages", "arguments": {"package_paths": "/tools/a"}}}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "open_tool_packages", "arguments": "not json"}}]},
    ]
    assert Session.opened_packages_from_history(hist) == ["/tools/b"]
    print("test_replay_opened_packages_from_history OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} PACKAGE TESTS PASSED")
