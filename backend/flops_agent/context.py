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


@dataclass
class AgentContext:
    """Loop/hook context.  Kernel fields + a product ``scratch`` dict."""

    user_id: str = ""
    conversation_id: str = ""
    request_id: str = ""
    client_ip: Optional[str] = None

    # Mutable references the loop owns; hooks may read (and, for messages,
    # append to) them.  Not copied — same list objects the loop mutates.
    messages: List[Any] = field(default_factory=list)
    llm_messages: List[Any] = field(default_factory=list)

    step: int = 0

    # Product-owned scratchpad.  The kernel never reads this; the product uses
    # it to pass per-iteration data into hooks and to stage cross-step state.
    scratch: Dict[str, Any] = field(default_factory=dict)


__all__ = ["AgentContext"]
