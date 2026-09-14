"""工具包的会话状态归框架：开关包改 Session、落盘走 patch_meta；导航工具是框架自带的；
截断历史后能从历史重放出已开包。"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import (  # noqa: E402
    Contributor, InMemoryDatabase, Query, Runtime, Session, ToolRegistry, register_package_navigation,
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
    register_package_navigation(
        reg,
        open_definition=_tool("open_packages"),
        close_definition=_tool("close_packages"),
    )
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
        assert r["success"] and r["opened_packages"] == ["/tools/weather"] and "Opened 1 tool" in r["message"]
        assert s.opened_packages == ["/tools/weather"]
        assert (db.load_meta("s1", owner_id="u1") or {}).get("opened_packages") == ["/tools/weather"], "落盘经 patch_meta"
        assert rt.open_packages(s, ["/tools/nope"])["error"].startswith("Tool package does not exist or is empty")
        assert rt.open_packages(s, ["/tools/empty"])["error"].startswith("Tool package does not exist or is empty"), "没工具的包不可开"
        assert rt.open_packages(s, ["bad"])["error"].startswith("Invalid tool package path")
        assert rt.open_packages(s, "x")["error"] == "Invalid tool package path: x (must start with /tools/)"
        assert rt.open_packages(s, ["/tools"])["error"] == "No valid tool package paths to open were provided"
        r = rt.close_packages(s, ["/tools/weather", "/tools/whatever"])
        assert r["success"] and s.opened_packages == [] and "Closed 2 tool" in r["message"]
    asyncio.run(go())
    print("test_open_and_close_change_session_and_persist OK")


def test_navigation_tools_run_inside_the_kernel_loop():
    """模型先开包再调包里的工具：两步都走框架默认执行器与注册表，不需要产品代码。"""
    async def go():
        llm = ScriptedLLM(
            [_chunk(calls=[("open_packages", {"package_paths": ["/tools/weather"]})])],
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
        assert "Opened 1 tool package" in json.dumps(tool_msgs[0].get("content"), ensure_ascii=False)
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
        assert "open_package_request" in body and "/tools/weather" in body
    asyncio.run(go())
    print("test_tool_in_unopened_package_is_gated OK")


def test_replay_opened_packages_from_history():
    hist = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "tool_calls": [{"function": {"name": "open_packages", "arguments": json.dumps({"package_paths": ["/tools/a", "/tools/b"]})}}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "close_packages", "arguments": {"package_paths": "/tools/a"}}}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "open_packages", "arguments": "not json"}}]},
    ]
    assert Session.opened_packages_from_history(hist) == []
    assert Session.opened_packages_from_history(
        hist,
        open_action_name="open_packages",
        close_action_name="close_packages",
    ) == ["/tools/b"]
    print("test_replay_opened_packages_from_history OK")


def test_visible_tools_follow_opened_packages_and_capability_tags():
    """可见 = 根 + 已开包（含叠加包）− 包/工具缺能力 − 对产品层多余；同名去重、顺序稳定。"""
    reg = ToolRegistry()
    register_package_navigation(
        reg,
        open_definition=_tool("open_packages"),
        close_definition=_tool("close_packages"),
    )
    reg.register_tool("/tools", "read_image", _tool("read_image"), hidden_when=["model:vision"])
    reg.register_package("/tools/a", name="A", description="")
    reg.register_tool("/tools/a", "a1", _tool("a1"))
    reg.register_tool("/tools/a", "a2", _tool("a2"), requires=["cap.x"])
    reg.register_package("/tools/remote", name="R", description="", requires=["executor:online"])
    reg.register_tool("/tools/remote", "r1", _tool("r1"))
    reg.register_package("/tools/ov", name="O", description="")
    reg.register_tool("/tools/ov", "o1", _tool("o1"))
    reg.register_tool("/tools/ov", "a1", _tool("a1"))          # 与 /tools/a 同名 → 去重

    names = lambda tools: [t["function"]["name"] for t in tools]
    root = ["open_packages", "close_packages", "read_image"]
    assert names(reg.visible_tools(["/tools"], set())) == root
    assert names(reg.visible_tools(["/tools", "/tools/a"], set())) == root + ["a1"], "a2 缺 cap.x"
    assert names(reg.visible_tools(["/tools", "/tools/a"], {"cap.x"})) == root + ["a1", "a2"]
    assert names(reg.visible_tools(["/tools", "/tools/remote"], set())) == root, "整包需要执行端在线"
    assert names(reg.visible_tools(["/tools", "/tools/remote"], {"executor:online"})) == root + ["r1"]
    assert names(reg.visible_tools(["/tools"], {"model:vision"})) == root[:2], "视觉模型不给读图工具"
    assert names(reg.visible_tools(["/tools", "/tools/a", "/tools/ov"], set())) == root + ["a1", "o1"], "同名去重按先到"

    s = Session("s1", meta={"opened_packages": ["/tools/a"], "package_overlays": ["/tools/ov", "/tools/a"]})
    assert s.effective_packages == ["/tools/a", "/tools/ov"]
    print("test_visible_tools_follow_opened_packages_and_capability_tags OK")


def test_runner_hooks_drive_visibility_into_the_request():
    """build_request 里的 tools 来自 Runner.visible_tools；available_capabilities 是产品给标签的地方。"""
    async def go():
        from flops_agent import Runner
        reg = ToolRegistry()
        reg.register_package("/tools/remote", name="R", description="", requires=["executor:online"])
        reg.register_tool("/tools/remote", "r1", _tool("r1"))

        class Offline(Runner):
            pass

        class Online(Runner):
            def available_capabilities(self):
                return {"executor:online"}

        seen = {}
        class Capture:
            async def acompletion(self, **req):
                seen["tools"] = [t["function"]["name"] for t in req.get("tools") or []]
                async def gen():
                    yield _chunk(content="ok")
                return gen()
        for cls in (Offline, Online):
            rt = Runtime(llm=Capture(), registry=reg, database=InMemoryDatabase(), runner=cls)
            s = await rt.load_session("s", owner_id="u")
            rt.open_packages(s, ["/tools/remote"])
            run = rt.start(s, Query(content="hi", by=Contributor.USER))
            async for _ in run.subscribe():
                pass
            seen[cls.__name__] = seen.pop("tools")
        assert seen["Offline"] == [] and seen["Online"] == ["r1"], seen
    asyncio.run(go())
    print("test_runner_hooks_drive_visibility_into_the_request OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} PACKAGE TESTS PASSED")
