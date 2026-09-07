"""wire —— 内核事件的 wire 序列化：注入槽 + 官方标准版。

采用成本最高的一块空白（原 TODO P0）：内核事件是 Python 对象，没有默认的
「怎么变成 wire 字节」，每个采用者都得自写上百行序列化，前后端还要私下对齐
事件类型表。本模块给出：

* :class:`WireCodec` —— **官方标准序列化器**，也是注入槽 ``runtime.wire`` 的默认值。
  注意它与 ``InMemoryDatabase`` 那类"最简可跑参考"**定位不同**：那些是让最小
  路径能跑起来的简陋版、真实部署要换掉；WireCodec 是**标准版**，第三方直接
  用于生产 —— 注入槽存在的意义是"改一个帧形态有正名的位置"（子类覆写单个
  方法）与"整体换协议仍是一等操作"（注入自己的 codec），而不是"默认的不能用"。
* ``runtime.sse_stream(run)`` —— 槽的内核侧调用点：标准端点体一行接流。
* 模块级便捷函数 ``to_sse`` / ``event_to_wire`` / ``delivery_to_sse`` ——
  委托默认 codec，脚本/单测直接用。

三条契约：

1. **wire type 是稳定词汇**（snake_case，见 :data:`WIRE_TYPES`）——它们是前端
   switch 的分支名，改名即破坏协议；新增内核事件必须同步登表（契约测试把守）。
2. **游标由服务端注入**（``delivery_to_sse`` 的 ``cursor`` 字段）：日志下标空间由
   合并器决定，客户端不能自己数帧 —— 断线重连回传收到的 ``cursor``
   （详见 ARCHITECTURE §2.4 的硬约束）。
3. **字符串直通**：宿主若在 emit 边界已经序列化成 SSE 行（如 Flops 的产品 wire），
   原样透传 —— 标准 codec 与产品序列化器可以共存，各管各的事件。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Tuple, Type, Union, cast

from flops_agent.entities import events as _ev

#: 内核事件 → wire type 的规范表。前端据此分支；新增事件必须登表（契约测试把守）。
WIRE_TYPES: Dict[Type[Any], str] = {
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
    _ev.InteractionRequested: "interaction_requested",
    _ev.InteractionResolved: "interaction_resolved",
    _ev.Cancelled: "cancelled",
    _ev.Error: "error",
    _ev.LLMStreamRetrying: "llm_retrying",
    _ev.HistoryChanged: "history_changed",
}


def _jsonable(value: Any) -> Any:
    """尽力而为的 JSON 化：dict/list 递归，未知对象降级 str（工具结果什么都可能有）。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in cast(Dict[Any, Any], value).items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in cast(Union[List[Any], Tuple[Any, ...]], value)]
    return str(value)


class WireCodec:
    """官方标准 wire 序列化器（``runtime.wire`` 注入槽的默认值）。

    定制的三个层级（从轻到重）：

    1. 自定义帧 → 发 ``ProductEvent``，payload 直通，不用碰 codec；
    2. 改某类帧的形态 / 换字段名 → 子类覆写 :meth:`event_to_wire`（命中的类型
       自己处理、其余 ``super()``），注入 ``Runtime(wire=MyCodec())``；
    3. 整套自有协议 → 注入完全自写的 codec（鸭子类型，实现同名三方法即可）；
       或走 emit 边界字符串直通与标准 codec 共存（Flops 生产即此）。

    Args:
        ensure_ascii: JSON 转义策略（默认 False，中文直出；``ProductEvent``
            自带的 ensure_ascii 优先于本设置）。
        types: 事件类型表覆盖（默认共享 :data:`WIRE_TYPES`）。传自己的映射可
            增删类型而不动全局表。
    """

    def __init__(
        self,
        *,
        ensure_ascii: bool = False,
        types: Optional[Mapping[Type[Any], str]] = None,
    ) -> None:
        self.ensure_ascii = ensure_ascii
        self.types: Mapping[Type[Any], str] = types if types is not None else WIRE_TYPES

    # ── 事件 → wire dict ─────────────────────────────────────────────────────

    def event_to_wire(self, event: Any) -> Optional[Dict[str, Any]]:
        """内核事件 → wire dict（``{"type": …, 字段…}``）。

        ``ProductEvent`` 直通其 payload（``type`` 缺省取 ``kind``，payload 自带的
        ``type`` 优先）。字符串（已序列化的 wire 行）与未知对象返回 ``None`` ——
        前者交 :meth:`to_sse` 原样透传，后者降级 unknown_event。
        """
        if isinstance(event, str):
            return None
        if isinstance(event, _ev.ProductEvent):
            out = {"type": event.kind}
            out.update(_jsonable(event.payload) or {})
            return out
        wire_type = self.types.get(cast(Type[Any], type(event)))
        if wire_type is None:
            return None
        out: Dict[str, Any] = {"type": wire_type}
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
            out["done"] = True    # 惯例终止位：前端据此关流，不必额外记 reason 表
        elif isinstance(event, _ev.InteractionRequested):
            out["kind"] = event.kind
            out["index"] = event.index
            out["tool_name"] = event.tool_name
            out["tool_call_id"] = event.tool_call_id
            out["payload"] = _jsonable(event.payload)
        elif isinstance(event, _ev.InteractionResolved):
            out["kind"] = event.kind
            out["tool_name"] = event.tool_name
            out["tool_call_id"] = event.tool_call_id
            out["result"] = _jsonable(event.result)
        elif isinstance(event, _ev.Suspended):
            out["marker"] = _jsonable(event.marker)
            out["done"] = True
        elif isinstance(event, _ev.Cancelled):
            out["done"] = True
        elif isinstance(event, _ev.Error):
            out["message"] = event.message   # exc 不上 wire：栈是服务端的事
        elif isinstance(event, _ev.LLMStreamRetrying):
            # Issue #6：流中途断开即将整步重发；partial_len 提示客户端半截内容长度
            out["attempt"] = event.attempt
            out["max_attempts"] = event.max_attempts
            out["backoff_s"] = event.backoff_s
            out["partial_len"] = event.partial_len
            out["exc_type"] = event.exc_type
        elif isinstance(event, _ev.HistoryChanged):
            out["revision"] = event.revision
            out["message_count"] = event.message_count
        return out

    # ── 事件 / 投递 → SSE 行 ─────────────────────────────────────────────────

    def _dumps(self, wire: Dict[str, Any], event: Any) -> str:
        ensure_ascii = self.ensure_ascii
        if isinstance(event, _ev.ProductEvent):
            ensure_ascii = event.ensure_ascii
        return "data: " + json.dumps(wire, ensure_ascii=ensure_ascii) + "\n\n"

    def to_sse(self, event: Any) -> str:
        """内核事件 → SSE 行。字符串直通；未知对象降级
        ``{"type": "unknown_event", "repr": …}`` —— 宁可让前端看到一帧陌生类型，
        也不静默吞掉一个事件。"""
        if isinstance(event, str):
            return event
        wire = self.event_to_wire(event)
        if wire is None:
            wire = {"type": "unknown_event", "repr": str(event)[:200]}
        return self._dumps(wire, event)

    def delivery_to_sse(self, delivery: Any) -> str:
        """一次投递 → SSE 行，**实时段注入重连游标**（``cursor`` 字段）。

        回放段（``replayed=True``）原样吐 —— 游标语义只对实时段成立；字符串事件
        （宿主已序列化）无法注入，原样透传 —— 需要游标的宿主在自己的序列化器里
        注入（Flops 的 ``sse_inject_replay_cursor`` 即此）。
        """
        event = getattr(delivery, "event", delivery)
        if isinstance(event, str) or getattr(delivery, "replayed", False):
            return self.to_sse(event)
        wire = self.event_to_wire(event)
        if wire is None:
            wire = {"type": "unknown_event", "repr": str(event)[:200]}
        cursor = getattr(delivery, "cursor", None)
        if cursor is not None:
            wire["cursor"] = cursor
        return self._dumps(wire, event)


#: 模块级默认 codec：便捷函数与（未注入时的）``runtime.wire`` 共用的标准实例。
DEFAULT_CODEC = WireCodec()


def event_to_wire(event: Any) -> Optional[Dict[str, Any]]:
    """便捷函数：委托 :data:`DEFAULT_CODEC`。"""
    return DEFAULT_CODEC.event_to_wire(event)


def to_sse(event: Any, *, ensure_ascii: bool = False) -> str:
    """便捷函数：委托标准 codec（``ensure_ascii=True`` 时用临时实例）。"""
    codec = DEFAULT_CODEC if not ensure_ascii else WireCodec(ensure_ascii=True)
    return codec.to_sse(event)


def delivery_to_sse(delivery: Any, *, ensure_ascii: bool = False) -> str:
    """便捷函数：委托标准 codec。"""
    codec = DEFAULT_CODEC if not ensure_ascii else WireCodec(ensure_ascii=True)
    return codec.delivery_to_sse(delivery)


__all__ = [
    "WIRE_TYPES", "WireCodec", "DEFAULT_CODEC",
    "event_to_wire", "to_sse", "delivery_to_sse",
]
