"""Agent step-loop skeleton — kernel-side orchestration.

Owns the dispatch pattern: step iteration, tool-call batch dispatch,
and state synchronisation. The product owns everything around it:
LLM call + chunk parsing, safety review, suspension, SSE transport,
UI layout events, and task event injection.

Extracted from server.py chat_v2 generate_response() — Step 6/6 of
the chat_v2 kernel extraction.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
#  Result types
# ──────────────────────────────────────────────────────────────────────────────


class ToolCallBatchResult:
    """Structured result of executing a batch of tool calls."""

    def __init__(
        self,
        tool_results: List[Dict[str, Any]],
        assistant_msg: Dict[str, Any],
        should_continue: bool = True,
    ):
        self.tool_results = tool_results  # [{index, function_name, tool_call_id, success, result}]
        self.assistant_msg = assistant_msg  # {role: "assistant", content, tool_calls: [...]}
        self.should_continue = should_continue  # True → next LLM turn; False → loop done


class StepLoop:
    """Step-iteration guard: uses itertools.count() with bounds + cancel.

    Thin kernel helper; the product's main generator wraps it.
    """

    def __init__(self, max_steps: int = -1):
        self._max_steps = max_steps

    @property
    def max_steps(self) -> int:
        return self._max_steps

    def steps(self, cancel_event: Optional[asyncio.Event] = None):
        """Yield step numbers until max_steps or cancel."""
        import itertools

        for step in itertools.count():
            if self._max_steps >= 0 and step >= self._max_steps:
                logger.info("agent loop: max_steps=%d reached", self._max_steps)
                break
            if cancel_event is not None and cancel_event.is_set():
                logger.info("agent loop: cancel event set")
                break
            yield step
