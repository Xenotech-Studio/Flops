"""wire —— 内核事件的默认序列化（SSE / JSON dict）。

采用成本最高的一块空白（原 TODO P0）：内核事件是 Python 对象，没有默认的
「怎么变成 wire 字节」，每个采用者都得自写上百行序列化，前后端还要私下对齐
事件类型表。本模块给出**规范 wire 词汇表 + 默认 JSON 序列化器**：

    async for delivery in run.subscribe():
        yield delivery_to_sse(delivery)      # 就这一行，含重连游标注入

前后端共用同一张 :data:`WIRE_TYPES` 表；产品要改的只是**增量**（自定义帧走
``ProductEvent``，或包一层自己的序列化器只覆写要改的类型）。

三条契约：

1. **wire type 是稳定词汇**（snake_case，见 WIRE_TYPES）——它们是前端 switch 的
   分支名，改名即破坏协议；新增内核事件必须同步登表（有契约测试把守）。
2. **游标由服务端注入**（``delivery_to_sse`` 的 ``cursor`` 字段）：日志下标空间由
   合并器决定，客户端不能自己数帧 —— 断线重连回传收到的 ``cursor``
   （详见 ARCHITECTURE §2.4 的硬约束）。
3. **字符串直通**：宿主若在 emit 边界已经序列化成 SSE 行（如 Flops 的产品 wire），
   原样透传 —— 默认序列化器与产品序列化器可以共存，各管各的事件。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from flops_agent.entities import events as _ev

#: 内核事件 → wire type 的规范表。前端据此分支；新增事件必须登表（契约测试把守）。
WIRE_TYPES: Dict[type, str] = {
    _ev.TextDelta: "text_delta",
    _ev.ReasoningDelta: "reasoning_delta",
    _ev.ToolCallStarted: "tool_call_started",
    _ev.ToolCallArgsDelta: "tool_call_args_delta",
    _ev.ToolCallReady: "tool_call_ready",
    _ev.ToolExecuting: "tool_executing",
    _ev.ToolResultDelta: "tool_result_delta",
    _ev.ToolResult: "tool_result",
    _ev.StepCompleted: "step_completed",
    _ev.LoopFinished: "loop_finished",
    _ev.Suspended: "suspended",
    _ev.Cancelled: "cancelled",
    _ev.Error: "error",
    _ev.HistoryChanged: "history_changed",
}


def _jsonable(value: Any) -> Any:
    """尽力而为的 JSON 化：dict/list 递归，未知对象降级 str（工具结果什么都可能有）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)


def event_to_wire(event: Any) -> Optional[Dict[str, Any]]:
    """内核事件 → wire dict（``{"type": …, 字段…}``）。

    ``ProductEvent`` 直通其 payload（``type`` 缺省取 ``kind``，payload 自带的
    ``type`` 优先 —— 宿主要完全掌控就整个自己给）。字符串（已序列化的 wire 行）
    返回 ``None`` —— 交 :func:`to_sse` 原样透传。未知对象也返回 ``None``。
    """
    if isinstance(event, str):
        return None
    if isinstance(event, _ev.ProductEvent):
        out = {"type": event.kind}
        out.update(_jsonable(event.payload) or {})
        return out
    wire_type = WIRE_TYPES.get(type(event))
    if wire_type is None:
        return None
    out = {"type": wire_type}
    if isinstance(event, _ev.TextDelta):
        out["text"] = event.text
    elif isinstance(event, _ev.ReasoningDelta):
        out["text"] = event.text
        out["phase"] = event.phase
    elif isinstance(event, _ev.ToolCallStarted):
        out["index"] = event.index
        out["name"] = event.name
    elif isinstance(event, _ev.ToolCallArgsDelta):
        out["index"] = event.index
        out["args_delta"] = event.args_delta
    elif isinstance(event, _ev.ToolCallReady):
        out["index"] = event.index
        out["name"] = event.name
        out["arguments"] = event.arguments
    elif isinstance(event, _ev.ToolExecuting):
        out["index"] = event.index
    elif isinstance(event, _ev.ToolResultDelta):
        out["index"] = event.index
        out["delta"] = _jsonable(event.delta)
    elif isinstance(event, _ev.ToolResult):
        out["index"] = event.index
        out["name"] = event.name
        out["result"] = _jsonable(event.result)
        out["ok"] = event.ok
    elif isinstance(event, _ev.StepCompleted):
        out["step"] = event.step
    elif isinstance(event, _ev.LoopFinished):
        out["reason"] = event.reason
        if event.send_queue_pending is not None:
            out["send_queue_pending"] = event.send_queue_pending
        out["done"] = True          # 惯例终止位：前端据此关流，不必额外记 reason 表
    elif isinstance(event, _ev.Suspended):
        out["marker"] = _jsonable(event.marker)
        out["done"] = True
    elif isinstance(event, _ev.Cancelled):
        out["done"] = True
    elif isinstance(event, _ev.Error):
        out["message"] = event.message   # exc 不上 wire：栈是服务端的事
    elif isinstance(event, _ev.HistoryChanged):
        out["revision"] = event.revision
        out["message_count"] = event.message_count
    return out


def to_sse(event: Any, *, ensure_ascii: bool = False) -> str:
    """内核事件 → SSE 行（``data: {...}\\n\\n``）。

    字符串直通（已是 wire 行）；无法识别的对象降级为
    ``{"type": "unknown_event", "repr": …}`` —— 宁可让前端看到一帧陌生类型，
    也不静默吞掉一个事件。
    """
    if isinstance(event, str):
        return event
    if isinstance(event, _ev.ProductEvent):
        ensure_ascii = event.ensure_ascii
    wire = event_to_wire(event)
    if wire is None:
        wire = {"type": "unknown_event", "repr": str(event)[:200]}
    return "data: " + json.dumps(wire, ensure_ascii=ensure_ascii) + "\n\n"


def delivery_to_sse(delivery: Any, *, ensure_ascii: bool = False) -> str:
    """一次投递 → SSE 行，**实时段注入重连游标**。

    回放段（``replayed=True``，来自合并后 log）原样吐 —— 游标语义只对实时段成立；
    实时段在 wire dict 上加 ``cursor`` 字段（值 = ``Delivery.cursor``），断线重连
    时客户端把最后收到的 ``cursor`` 回传给 ``run.subscribe(from_cursor=…)``。
    字符串事件（宿主已序列化）无法注入游标，原样透传 —— 需要游标的宿主应在
    自己的序列化器里注入（Flops 的 ``sse_inject_replay_cursor`` 即此）。
    """
    event = getattr(delivery, "event", delivery)
    if isinstance(event, str) or getattr(delivery, "replayed", False):
        return to_sse(event, ensure_ascii=ensure_ascii)
    if isinstance(event, _ev.ProductEvent):
        ensure_ascii = event.ensure_ascii
    wire = event_to_wire(event)
    if wire is None:
        wire = {"type": "unknown_event", "repr": str(event)[:200]}
    cursor = getattr(delivery, "cursor", None)
    if cursor is not None:
        wire["cursor"] = cursor
    return "data: " + json.dumps(wire, ensure_ascii=ensure_ascii) + "\n\n"


__all__ = ["WIRE_TYPES", "event_to_wire", "to_sse", "delivery_to_sse"]
