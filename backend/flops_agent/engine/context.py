"""Kernel agent-loop context.

One object threaded through the loop and its hooks.  The kernel owns a few
request-dimension fields (ids, the mutable message lists, the step counter);
everything product-specific rides in ``scratch`` — a plain dict the kernel
never reads.  This is what lets ``before_tool`` / ``after_tool`` (and, later,
the per-step / turn hooks) carry Flops state (per-slot tool data, the subagent
bridge, …) without the kernel growing product knowledge.

Step 2 of the AgentLoop extraction: ``AgentContext`` is created once per run in
``generate_response`` and handed to the hooks.  Per-iteration data (the current
tool slot, parsed args, streaming accumulator, …) is stashed in ``scratch`` by
the loop right before each hook call.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


def _empty_list() -> List[Any]:
    return []


def _empty_dict() -> Dict[str, Any]:
    return {}


@dataclass
class AgentContext:
    """Loop/hook context.  Kernel fields + a product ``scratch`` dict."""

    user_id: str = ""
    conversation_id: str = ""
    request_id: str = ""
    client_ip: Optional[str] = None

    # Mutable references the loop owns; hooks may read (and, for messages,
    # append to) them.  Not copied — same list objects the loop mutates.
    messages: List[Any] = field(default_factory=_empty_list)
    llm_messages: List[Any] = field(default_factory=_empty_list)

    step: int = 0

    # Product-owned scratchpad.  The kernel never reads this; the product uses
    # it to pass per-iteration data into hooks and to stage cross-step state.
    scratch: Dict[str, Any] = field(default_factory=_empty_dict)

    # Hooks push AgentEvents here; the loop drains after each hook call so
    # ordering with the loop's own yields is preserved.  Default None — the
    # loop creates the list.  Products with a zero-emit path never allocate.
    _event_queue: Optional[List[Any]] = None

    async def emit(self, event: Any) -> None:
        """Push an event for the loop to yield in-order.

        Hooks call this to surface product frames (e.g. ask_user_question
        required, safety_review pending) without yielding directly — yielding
        from a hook would break the loop's step ordering.
        """
        if self._event_queue is None:
            self._event_queue = []
        self._event_queue.append(event)

    def drain_events(self) -> List[Any]:
        """Return and clear queued events.  The loop calls this after each hook."""
        if not self._event_queue:
            return []
        out = self._event_queue
        self._event_queue = []
        return out


__all__ = ["AgentContext"]
