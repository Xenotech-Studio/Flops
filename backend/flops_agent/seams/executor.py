"""Kernel tool-executor seam.

The agent loop dispatches a tool call through a ``ToolExecutor``:

    result = await executor.execute(call, ctx)

``ctx`` is the protocol-level ``ToolContext`` (request-dimension data only:
user/conversation/tool_domains/stream_sink/…).  The kernel does not know how
a tool actually runs — the executor owns that.

Two implementations:

* ``DefaultToolExecutor`` — zero-injection default.  Parses the call's
  arguments and runs it straight through the kernel dispatch seam
  (``dispatch_tool``: package gate → route → invoke).  A third-party developer
  gets a working agent with this and nothing else.
* The product (Flops) injects its own executor that wraps ``server.execute_tool``
  (which adds tool-name compat, tool_domains resolution, redis injection, ctx
  construction, executor routing, sensitive-command scanning, streaming relay,
  … before calling the same ``dispatch_tool``).

Step 2 of the AgentLoop extraction.  This establishes the seam; the product
executor still wraps the existing ``execute_tool`` unchanged.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional, Protocol, runtime_checkable

from flops_agent.tools.registry import ToolContext, ToolRouter
from flops_agent.tools.dispatch import dispatch_tool

logger = logging.getLogger(__name__)


@runtime_checkable
class ToolExecutor(Protocol):
    """Runs one assembled tool call and returns its result object."""

    async def execute(self, call: Any, ctx: ToolContext) -> Any:
        ...


class DefaultToolExecutor:
    """Zero-injection executor: dispatch the call through the kernel registry.

    ``call`` is any object exposing ``.function.name`` / ``.function.arguments``
    (OpenAI/LiteLLM tool-call shape).  ``ctx.function_name`` and
    ``ctx.tool_domains`` drive dispatch; an optional ``router`` decides
    executor-routed tools (``None`` → everything runs against the registry).
    """

    def __init__(self, *, router: Optional[ToolRouter] = None):
        self._router = router

    async def execute(self, call: Any, ctx: ToolContext) -> Any:
        raw = getattr(call.function, "arguments", None)
        try:
            arguments: Any = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            arguments = {}
        return await dispatch_tool(call, arguments, ctx, router=self._router)


__all__ = ["ToolExecutor", "DefaultToolExecutor", "ToolContext"]
