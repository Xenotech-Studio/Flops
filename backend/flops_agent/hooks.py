"""Kernel agent-loop hooks: the product override surface.

``AgentLoop.run()`` is a straight-line generic loop; every place where a
product needs to diverge is a hook.  With ``NoOpHooks`` (all defaults) the loop
is a plain agent — that behavior-neutral baseline is the whole point of the
seam.  A product (Flops) subclasses ``NoOpHooks`` and overrides only what it
needs to inject its middleware.

Lifecycle, in call order per step:

    before_step(ctx)               -> StepPlan     # resume / bridge / stop / normal
      build_request(ctx)           -> dict|None    # per-step completion kwargs
      on_event(event, ctx)         -> event|None   # transform/observe stream events
      build_assistant_message(...) -> dict|None    # shape the assistant turn
    for each tool call:
      before_tool(call, ctx)       -> ToolGate     # gate / rewrite / deny / suspend
      on_tool_executing(call,i,ctx)                 # emit tool_start / stream-open
        (executor streams ToolResultDelta via ctx.stream_sink)
      after_tool(call, result, ctx)-> result       # augment the result
      on_tool_result(call,res,i,ctx)                # emit tool_call_done
    on_turn_end(ctx)               -> TurnDecision  # drain → continue-same-run?
    finalize(ctx, reason)                           # steward / usage / persist
    on_cancelled(ctx)                               # interrupt collateral

Control signals are data, not exceptions, so the loop stays a straight-line
read.  Everything a hook wants to surface as an event goes through
``ctx.emit`` (drained by the loop in-order); hooks never yield.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, List, Optional, Protocol, runtime_checkable


# ── tool gate (before_tool) ──────────────────────────────────────────────────

class ToolAction(Enum):
    PROCEED = "proceed"    # run the call as-is
    REWRITE = "rewrite"    # run ``gate.call`` instead
    DENY = "deny"          # skip execution, use ``gate.result``
    SUSPEND = "suspend"    # pause the run; ``gate.marker`` is the resume payload


@dataclass
class ToolGate:
    """``before_tool`` decision."""

    action: ToolAction = ToolAction.PROCEED
    call: Any = None                              # REWRITE: replacement call
    result: Any = None                            # DENY: short-circuit result
    marker: dict = field(default_factory=dict)    # SUSPEND: resume payload

    @classmethod
    def proceed(cls) -> "ToolGate":
        return cls(ToolAction.PROCEED)

    @classmethod
    def rewrite(cls, call: Any) -> "ToolGate":
        return cls(ToolAction.REWRITE, call=call)

    @classmethod
    def deny(cls, result: Any) -> "ToolGate":
        return cls(ToolAction.DENY, result=result)

    @classmethod
    def suspend(cls, marker: dict) -> "ToolGate":
        return cls(ToolAction.SUSPEND, marker=marker)

    @property
    def proceeding(self) -> bool:
        """True when the loop should actually execute (as-is or rewritten)."""
        return self.action in (ToolAction.PROCEED, ToolAction.REWRITE)

    @property
    def effective_call(self) -> Any:
        return self.call if self.action is ToolAction.REWRITE else None


# ── step plan (before_step) ──────────────────────────────────────────────────

class StepAction(Enum):
    PROCEED = "proceed"      # normal: build request → LLM → parse → dispatch
    SKIP_LLM = "skip_llm"    # no LLM this step; dispatch plan.tool_calls (resume / bridge)
    STOP = "stop"            # end the run now (no LLM, no dispatch)


@dataclass
class StepPlan:
    """``before_step`` decision — what this step should do.

    ``SKIP_LLM`` covers Flops' Phase-5.C resume and the ask_user_question /
    subagent-continue / send-queue bridges: the product has already appended
    the assistant turn (with tool_calls) and just wants the loop to dispatch
    ``tool_calls`` without another LLM round.
    """

    action: StepAction = StepAction.PROCEED
    tool_calls: List[Any] = field(default_factory=list)   # SKIP_LLM: calls to dispatch
    reason: str = ""                                      # STOP: why

    @classmethod
    def proceed(cls) -> "StepPlan":
        return cls(StepAction.PROCEED)

    @classmethod
    def skip_llm(cls, tool_calls: List[Any]) -> "StepPlan":
        return cls(StepAction.SKIP_LLM, tool_calls=list(tool_calls))

    @classmethod
    def stop(cls, reason: str = "stop") -> "StepPlan":
        return cls(StepAction.STOP, reason=reason)


# ── post-execute interaction (after_execute) ─────────────────────────────────

class InteractionAction(Enum):
    CONTINUE = "continue"    # use the result (optionally overridden) — normal
    WAIT = "wait"            # block-wait: poll a product waiter, emit keepalives
    SUSPEND = "suspend"      # pause the run; ``plan.marker`` is the resume payload


# sentinel: "no override" for InteractionPlan.result
_UNSET = object()


@dataclass
class InteractionPlan:
    """``after_execute`` decision — what to do with a tool's (preflight) result.

    A tool may come back needing a user decision: ``ask_user_question`` returns
    ``status=presented``; a sensitive command returns ``requires_double_check``.
    The product either **suspends** the run (resume later as a fresh run) or
    **block-waits** in-line — polling for the decision while emitting keepalive
    frames, then resolving the result (re-executing the approved command, or
    feeding back the answer).  ``WAIT`` carries an async-generator ``waiter``
    yielding ``(event_or_None, result_or__UNSET)``: events are surfaced in-order,
    the last ``result`` becomes the tool's result.
    """

    action: InteractionAction = InteractionAction.CONTINUE
    result: Any = _UNSET                 # CONTINUE: optional result override
    marker: dict = field(default_factory=dict)   # SUSPEND: resume payload
    waiter: Any = None                   # WAIT: async-gen (event_or_None, result_or__UNSET)

    @classmethod
    def cont(cls, result: Any = _UNSET) -> "InteractionPlan":
        return cls(InteractionAction.CONTINUE, result=result)

    @classmethod
    def wait(cls, waiter: Any) -> "InteractionPlan":
        return cls(InteractionAction.WAIT, waiter=waiter)

    @classmethod
    def suspend(cls, marker: dict) -> "InteractionPlan":
        return cls(InteractionAction.SUSPEND, marker=marker)


# ── turn decision (on_turn_end) ──────────────────────────────────────────────

class TurnAction(Enum):
    AUTO = "auto"            # kernel default: continue iff tools were dispatched
    CONTINUE = "continue"    # loop again even without tools (drained events, etc.)
    STOP = "stop"            # end the run


@dataclass
class TurnDecision:
    """``on_turn_end`` decision — continue the same run or stop."""

    action: TurnAction = TurnAction.AUTO
    reason: str = ""

    @classmethod
    def auto(cls) -> "TurnDecision":
        return cls(TurnAction.AUTO)

    @classmethod
    def keep_going(cls) -> "TurnDecision":
        return cls(TurnAction.CONTINUE)

    @classmethod
    def stop(cls, reason: str = "stop") -> "TurnDecision":
        return cls(TurnAction.STOP, reason=reason)

    def should_continue(self, had_tools: bool) -> bool:
        if self.action is TurnAction.CONTINUE:
            return True
        if self.action is TurnAction.STOP:
            return False
        return had_tools  # AUTO: keep the classic agent-loop behavior


# ── hook surface ─────────────────────────────────────────────────────────────

# （AgentHooks / NoOpHooks 帧发射基类已随 product_hooks 委托机制退役 ——
#   2026-07-23 对齐审计 A1；本模块只剩 run_events 在用的数据契约。）
__all__ = [
    "ToolAction",
    "ToolGate",
    "StepAction",
    "StepPlan",
    "InteractionAction",
    "InteractionPlan",
    "TurnAction",
    "TurnDecision",
    ]
