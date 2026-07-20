"""Kernel agent-loop skeleton.

Owns the outermost step-loop scaffold and nothing more: step iteration,
the ``max_steps`` guard, and a cancel-check pipe.  The product (server.py
``chat_stream`` → ``generate_response``) injects its ~3000-line step body
inline — the LLM call, chunk parsing, tool dispatch, SSE emission — and
drives it by iterating ``AgentLoop.steps()``.

Deliberately thin: this is essentially ``itertools.count()`` with two
guards.  It does NOT own what happens inside a step; it owns only *when*
steps happen and *whether* to continue.  Earlier drafts carried extra
abstractions (LoopEvent / StepBody / CancelCheck / StepLoop) that never
gained a consumer — they were removed rather than left as speculative
scaffolding.

Extracted from server.py chat_v2 generate_response().
"""
from __future__ import annotations

import itertools
import logging
from typing import AsyncIterator

logger = logging.getLogger(__name__)


class AgentLoop:
    """Kernel agent-loop orchestrator.

    Owns the step-iteration scaffold: step counting, the max-steps guard,
    and a cancel-check pipe.  The product provides the step body (LLM call,
    chunk parsing, tool dispatch, SSE emission).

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

        Terminates silently when max_steps is reached or cancellation is
        detected.  The product wraps this with its own transport-level
        cancel-handling (SSE cancelled frame, etc.).
        """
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
