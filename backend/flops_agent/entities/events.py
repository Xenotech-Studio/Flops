"""Framework agent-loop event vocabulary.

Structured events emitted by the agent loop, one per meaningful thing that
happens inside a step: text/reasoning deltas, tool-call streaming, tool
dispatch + results, and step/loop lifecycle.  These are the framework → product
contract that replaces the raw ``f"data: {json.dumps(...)}\\n\\n"`` SSE strings
that used to be yielded inline from ``chat_stream``.

The framework knows nothing about SSE.  The product owns the wire mapping
(``server.py``'s ``to_sse``), so the same events can drive SSE today and a
different transport (WebSocket, a plain callback, a test harness) later.

Design notes:
- ``ProductEvent`` is the escape hatch.  Product-specific frames that have no
  generic meaning to the framework (title suggestion, timing telemetry, safety
  review, usage, layout hints, …) ride through as an opaque payload so the
  product can interleave them in-order with framework events.
- These are plain data.  No behavior, no I/O, no serialization here.

Extracted from server.py chat_v2 generate_response() — step 1 of the
AgentLoop framework extraction (pure transport reformat, no behavior change).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


def _empty_dict() -> Dict[str, Any]:
    return {}

# ──────────────────────────────────────────────────────────────────────────────
#  Streaming: text + reasoning
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class TextDelta:
    """A chunk of visible assistant text."""

    text: str


@dataclass
class ReasoningDelta:
    """A reasoning/thinking signal.

    ``phase="start"`` marks the beginning of a thinking segment (no text);
    ``phase="delta"`` carries an incremental chunk of reasoning text.
    """

    text: Optional[str] = None
    phase: str = "delta"  # "start" | "delta"


# ──────────────────────────────────────────────────────────────────────────────
#  Streaming: tool-call assembly
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class ToolCallStarted:
    """A new tool call began streaming (first fragment carrying its name)."""

    index: int
    name: str


@dataclass
class ToolCallArgsDelta:
    """An incremental fragment of a tool call's argument JSON."""

    index: int
    args_delta: str


@dataclass
class ToolCallReady:
    """A tool call is fully assembled and about to be dispatched."""

    index: int
    name: str
    arguments: str


# ──────────────────────────────────────────────────────────────────────────────
#  Tool dispatch + results
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class ToolExecuting:
    """Dispatch of the tool at ``index`` has begun."""

    index: int


@dataclass
class ToolResultDelta:
    """A streaming fragment of a tool's result (stdout append / patch / set)."""

    index: int
    delta: Dict[str, Any]


@dataclass
class ToolResult:
    """Final result of a tool call.

    ``ok`` reflects success (no error in the result); the product decides how
    to surface it on the wire.
    """

    index: int
    name: str
    result: Any
    ok: bool = True


# ──────────────────────────────────────────────────────────────────────────────
#  Step / loop lifecycle
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class StepCompleted:
    """One agent step finished (LLM turn + any tool dispatch)."""

    step: int = -1


@dataclass
class LoopFinished:
    """The agent loop terminated normally (LLM returned no tool calls)."""

    reason: str = "stop"
    send_queue_pending: Any = None


@dataclass
class Suspended:
    """The loop paused mid-tool awaiting a user decision (sensitive review /
    ask_user_question).  ``marker`` carries the product's resume payload."""

    marker: Dict[str, Any] = field(default_factory=_empty_dict)


@dataclass
class InteractionRequested:
    """一次工具调用要一个人来定夺（挂起之前发给订阅者的「请回应」）。

    ``kind`` 标识交互种类（如 ``ask_user_question``）；``payload`` 是要给用户看的内容（问题与
    选项…）；``tool_call_id`` 供客户端把回应对回这次调用。紧随其后是 :class:`Suspended`。
    """

    kind: str
    index: int
    tool_name: str
    tool_call_id: str
    payload: Dict[str, Any] = field(default_factory=_empty_dict)


@dataclass
class InteractionResolved:
    """续起时用户的回应已作为工具结果注入历史。客户端据 ``tool_call_id`` 把那张挂起卡置为完成。"""

    kind: str
    tool_name: str
    tool_call_id: str
    result: Any = None


@dataclass
class Cancelled:
    """The run was cancelled (client abort / worker cancel)."""


@dataclass
class Error:
    """A terminal error ended the run."""

    message: str
    exc: Optional[BaseException] = None


@dataclass
class LLMStreamRetrying:
    """LLM 流式响应中途失败，按策略退避后整步重发。

    ``attempt`` 是刚失败的尝试序号（1 起）；``partial_len`` 是失败前已产出并
    投递下游（SSE / TTS）的正文长度。语义是**丢弃重发**而非断点续写 —— 客户端
    与产品层收到本事件后应把半截状态复位，重发的流从零重新产出本步内容。
    """

    attempt: int
    max_attempts: int
    backoff_s: float
    partial_len: int = 0
    exc_type: str = ""


# ──────────────────────────────────────────────────────────────────────────────
#  Escape hatch
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class HistoryChanged:
    """会话历史已落库，修订号为 ``revision``。

    为什么需要它：事件流描述的是「agent 做了什么」，不等于「历史现在长什么样」——
    中途注入的元消息、上下文压缩、工具结果写回都不在事件流里体现。客户端据此判断
    是否与服务端脱节，脱节就重新拉取。不做实时渲染的调用方可以直接无视。
    """

    revision: int
    message_count: int = 0


@dataclass
class ProductEvent:
    """A product-specific frame with no generic framework meaning.

    ``payload`` is the exact object to emit (already includes its own ``type``
    field where applicable); ``kind`` is an informational tag for filtering.
    ``ensure_ascii`` preserves the product's original serialization choice.
    """

    kind: str
    payload: Dict[str, Any]
    ensure_ascii: bool = True


# All framework event types (excludes the ProductEvent escape hatch).
AgentEvent = (
    TextDelta
    | ReasoningDelta
    | ToolCallStarted
    | ToolCallArgsDelta
    | ToolCallReady
    | ToolExecuting
    | ToolResultDelta
    | ToolResult
    | StepCompleted
    | LoopFinished
    | Suspended
    | Cancelled
    | Error
    | LLMStreamRetrying
    | HistoryChanged
    | ProductEvent
)


__all__ = [
    "TextDelta",
    "ReasoningDelta",
    "ToolCallStarted",
    "ToolCallArgsDelta",
    "ToolCallReady",
    "ToolExecuting",
    "ToolResultDelta",
    "ToolResult",
    "StepCompleted",
    "LoopFinished",
    "Suspended",
    "InteractionRequested",
    "InteractionResolved",
    "Cancelled",
    "Error",
    "LLMStreamRetrying",
    "HistoryChanged",
    "ProductEvent",
    "AgentEvent",
]
