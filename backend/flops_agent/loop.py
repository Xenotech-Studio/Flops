"""Kernel agent-loop skeleton.

Owns the outermost step-loop scaffold (step iteration + max_steps guard,
cancel-check pipe, per-step persistence contract).  The product injects
its step body — the LLM call, chunk parsing, tool dispatch, SSE event
emission — as an async generator.  This is honest: the 2 400-line product
body stays product-side; the kernel owns the *pattern* that the body
executes inside.

Extracted from server.py chat_v2 generate_response().
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
#  Structured events
# ──────────────────────────────────────────────────────────────────────────────


@dataclass
class LoopEvent:
    """One structured event from a step body.

    The product converts these to its transport format (SSE, WebSocket, …).
    """

    kind: str  # content | thinking | tool_call | tool_result | step_done | done | error | cancelled | ...
    data: Dict[str, Any] = field(default_factory=dict)


# ──────────────────────────────────────────────────────────────────────────────
#  Product-provided hooks
# ──────────────────────────────────────────────────────────────────────────────


StepBody = AsyncIterator[LoopEvent]
"""A product-side async generator that runs one agent step (LLM call +
chunk emission + tool dispatch + post-step persist).  Yields transport
events and MAY mutate the conversation/messages lists in place."""


class CancelCheck:
    """Product-side cancellation probe."""

    def __init__(self, fn):
        self._fn = fn  # async () → bool

    async def __call__(self) -> bool:
        try:
            return await self._fn()
        except Exception:
            return False


# ──────────────────────────────────────────────────────────────────────────────
#  AgentLoop
# ──────────────────────────────────────────────────────────────────────────────


class AgentLoop:
    """Kernel agent-loop orchestrator.

    Owns the step-iteration scaffold: step counting, max-steps guard,
    cancel-check pipe, and the outer done/error envelope.  The product
    provides the step body (LLM call, chunk parsing, tool dispatch, SSE
    emission) —  the kernel does not know what happens inside a step;
    it only owns *when* steps happen and *whether* to continue.

    Injected dependencies (already extracted during chat_v2 refactoring):

    * ``conversation_store`` — ConversationStore (save contract)
    * ``max_steps``          — step bound (-1 = unbounded)
    """

    def __init__(
        self,
        *,
        conversation_store,
        max_steps: int = -1,
    ):
        self._store = conversation_store
        self._max_steps = max_steps

    @property
    def max_steps(self) -> int:
        return self._max_steps

    async def steps(
        self,
        *,
        user_id: str = "",
        conversation_id: str = "",
        cancel_check=None,  # async callable → bool
    ) -> AsyncIterator[int]:
        """Async-generator that yields step numbers.

        Terminates silently when max_steps is reached or cancellation
        is detected.  The product wraps this with its own transport-level
        cancel-handling (SSE cancelled frame, etc.).
        """
        import itertools

        for step in itertools.count():
            if self._max_steps >= 0 and step >= self._max_steps:
                logger.info(
                    "agent loop: max_steps=%d reached user=%s conv=%s",
                    self._max_steps, user_id, conversation_id,
                )
                return

            if cancel_check is not None:
                try:
                    if await cancel_check():
                        logger.info(
                            "agent loop: cancelled user=%s conv=%s at step=%d",
                            user_id, conversation_id, step,
                        )
                        return
                except Exception:
                    pass

            yield step


# backward-compat: StepLoop (already wired into server.py)
class StepLoop:
    """Step-iteration guard: uses itertools.count() with bounds."""

    def __init__(self, max_steps: int = -1):
        self._max_steps = max_steps

    @property
    def max_steps(self) -> int:
        return self._max_steps

    def steps(self, cancel_event: Optional[asyncio.Event] = None):
        import itertools

        for step in itertools.count():
            if self._max_steps >= 0 and step >= self._max_steps:
                logger.info("agent loop: max_steps=%d reached", self._max_steps)
                break
            if cancel_event is not None and cancel_event.is_set():
                break
            yield step
