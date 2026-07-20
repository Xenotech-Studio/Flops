"""Kernel agent-loop hooks: the product override surface.

The loop wraps tool dispatch with two hook calls:

    gate = await hooks.before_tool(call, ctx)   # gate / suspend / rewrite / deny
    ... executor.execute ...
    result = await hooks.after_tool(call, result, ctx)   # augment / writeback

``AgentHooks`` is a Protocol; ``NoOpHooks`` is the default that overrides
nothing — the loop then behaves as a plain agent (dispatch every call, keep
every result verbatim).  The product subclasses to inject Flops middleware
(sensitive-command review, ask_user_question suspend, vision-inject, subagent
bridge, …).

Control signals are data, not exceptions, so the loop stays a straight-line
read: ``before_tool`` returns a ``ToolGate`` telling the loop whether to run
the call, run a rewritten call, short-circuit with a canned result, or suspend
the whole run awaiting a user decision.

Step 2 of the AgentLoop extraction — this defines the contract.  The product's
concrete before/after logic is migrated in later, dedicated commits (it is not
a behavior-neutral mechanical move; see the extraction notes).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable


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


@runtime_checkable
class AgentHooks(Protocol):
    async def before_tool(self, call: Any, ctx: Any) -> ToolGate:
        ...

    async def after_tool(self, call: Any, result: Any, ctx: Any) -> Any:
        ...


class NoOpHooks:
    """Default hooks: no product behavior.  Execute every call, keep results."""

    async def before_tool(self, call: Any, ctx: Any) -> ToolGate:
        return ToolGate.proceed()

    async def after_tool(self, call: Any, result: Any, ctx: Any) -> Any:
        return result


__all__ = ["ToolAction", "ToolGate", "AgentHooks", "NoOpHooks"]
