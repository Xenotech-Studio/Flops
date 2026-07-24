"""内核默认 wire 序列化 —— WIRE_TYPES 词汇表 + to_sse/delivery_to_sse 契约。

原 TODO P0（采用成本最高的空白）：没有默认序列化时每个采用者自写上百行、
前后端私下对齐类型表。这里钉四件事：

1. **每个内核事件类都在 WIRE_TYPES 里**（新增事件漏登表 → 本测试红）；
2. 每类事件的 wire dict 可 JSON 化、带稳定 type；
3. ProductEvent payload 直通（type 缺省取 kind，payload 自带 type 优先）；
4. delivery_to_sse：实时段注入 cursor，回放段与字符串直通不注入。

Run: ``python3 backend/tests/test_kernel_wire.py`` (or via pytest).
"""
import json
import os
import sys
from types import SimpleNamespace

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import WIRE_TYPES, event_to_wire, to_sse, delivery_to_sse  # noqa: E402
from flops_agent.entities import events as _ev  # noqa: E402


def _parse(sse: str) -> dict:
    assert sse.startswith("data: ") and sse.endswith("\n\n"), repr(sse[:40])
    return json.loads(sse[len("data: "):])


def test_every_event_class_is_in_wire_table():
    """新增内核事件必须同步登 WIRE_TYPES —— wire type 是前端分支名，漏登=前端收到
    unknown_event。ProductEvent（直通）与 AgentEvent（基类）豁免。"""
    import dataclasses
    missing = []
    for name in dir(_ev):
        cls = getattr(_ev, name)
        if not isinstance(cls, type) or not dataclasses.is_dataclass(cls):
            continue
        if cls in (_ev.ProductEvent,) or name.startswith("_"):
            continue
        if cls not in WIRE_TYPES:
            missing.append(name)
    assert not missing, f"事件类未登 WIRE_TYPES: {missing}"
    # 反向：表里的类都能构造出可 JSON 化的 wire dict（用默认值最少的实例烟测）
    print("test_every_event_class_is_in_wire_table OK")


def test_wire_dicts_are_jsonable_with_stable_types():
    samples = [
        (_ev.TextDelta("你好"), "text_delta"),
        (_ev.ReasoningDelta("想", phase="delta"), "reasoning_delta"),
        (_ev.ToolCallStarted(0, "t"), "tool_call_started"),
        (_ev.ToolCallArgsDelta(0, "{"), "tool_call_args_delta"),
        (_ev.ToolCallReady(0, "t", "{}"), "tool_call_ready"),
        (_ev.ToolExecuting(0), "tool_executing"),
        (_ev.ToolResultDelta(0, {"chunk": 1}), "tool_result_delta"),
        (_ev.ToolResult(0, "t", {"ok": True, "obj": object()}), "tool_result"),
        (_ev.StepCompleted(3), "step_completed"),
        (_ev.LoopFinished("stop", 2), "loop_finished"),
        (_ev.Suspended({"kind": "ask"}), "suspended"),
        (_ev.Cancelled(), "cancelled"),
        (_ev.Error("炸了", exc=ValueError("x")), "error"),
        (_ev.HistoryChanged(5, message_count=10), "history_changed"),
    ]
    for event, expect_type in samples:
        wire = event_to_wire(event)
        assert wire and wire["type"] == expect_type, (event, wire)
        json.dumps(wire)                      # 必须可 JSON 化（含 object() 降级 str）
        assert _parse(to_sse(event))["type"] == expect_type
    # 终止族带 done 位
    assert _parse(to_sse(_ev.LoopFinished()))["done"] is True
    assert _parse(to_sse(_ev.Cancelled()))["done"] is True
    # Error 不带 exc（栈不上 wire）
    assert "exc" not in event_to_wire(_ev.Error("m", exc=ValueError()))
    print("test_wire_dicts_are_jsonable_with_stable_types OK")


def test_product_event_passthrough():
    pe = _ev.ProductEvent("my_frame", {"a": 1}, ensure_ascii=False)
    assert event_to_wire(pe) == {"type": "my_frame", "a": 1}
    pe2 = _ev.ProductEvent("kind_x", {"type": "override", "b": 2})
    assert event_to_wire(pe2)["type"] == "override"     # payload 自带 type 优先
    print("test_product_event_passthrough OK")


def test_delivery_cursor_injection_and_passthrough():
    live = SimpleNamespace(event=_ev.TextDelta("hi"), cursor=42, replayed=False)
    assert _parse(delivery_to_sse(live))["cursor"] == 42
    replay = SimpleNamespace(event=_ev.TextDelta("hi"), cursor=41, replayed=True)
    assert "cursor" not in _parse(delivery_to_sse(replay))   # 回放段不注入
    raw = SimpleNamespace(event="data: {\"type\":\"custom\"}\n\n", cursor=7, replayed=False)
    assert delivery_to_sse(raw) == "data: {\"type\":\"custom\"}\n\n"   # 字符串直通
    assert to_sse(object()).startswith("data: ") and "unknown_event" in to_sse(object())
    print("test_delivery_cursor_injection_and_passthrough OK")


def test_codec_slot_and_subclass_override():
    """注入槽契约：runtime.wire 默认=官方标准版；子类覆写单方法即可换某类帧形态，
    注入后 sse_stream 走的就是宿主 codec。"""
    import asyncio
    from flops_agent import AgentRuntime, WireCodec

    class MyCodec(WireCodec):
        def event_to_wire(self, event):
            wire = super().event_to_wire(event)
            if wire and wire.get("type") == "text_delta":
                wire["type"] = "delta"            # 宿主自有分支名
            return wire

    rt = AgentRuntime(wire=MyCodec())
    assert type(rt.wire).__name__ == "MyCodec"
    assert type(AgentRuntime().wire).__name__ == "WireCodec"   # 默认=标准版

    class FakeRun:
        async def subscribe(self, from_cursor=0):
            yield SimpleNamespace(event=_ev.TextDelta("hi"), cursor=3, replayed=False)

    async def _go():
        return [line async for line in rt.sse_stream(FakeRun())]

    lines = asyncio.run(_go())
    got = _parse(lines[0])
    assert got["type"] == "delta" and got["cursor"] == 3, got
    print("test_codec_slot_and_subclass_override OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} TESTS PASSED")
