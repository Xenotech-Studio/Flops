"""Bounded structural diagnostics for normalized LLM streams, without payloads."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from agent.llm_system.stream_lifetime import ClosingStream

from flops_agent.entities.contracts import (
    ReasoningStreamChunk,
    StreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)

logger = logging.getLogger(__name__)


# Product-only sentinel: the framework owns this call's sole retry budget.
MANAGED_RETRY_KWARG = "_flops_retry_managed"


class UnusableLLMResponseError(RuntimeError):
    """A terminal without a usable answer, unsafe to automatically replay."""
    retryable: bool = False


class EmptyLLMResponseError(UnusableLLMResponseError):
    """A completed, side-effect-free call with no displayable output."""
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


async def _observe_llm_stream(
    stream: AsyncIterator[StreamChunk], *, model: str
) -> AsyncIterator[StreamChunk]:
    """Yield original chunks and record only aggregate lengths and counts.

    Stream failures propagate unchanged so the caller's retry policy still applies.
    No content, reasoning, tool arguments, or provider error messages are logged.

    ``chunks`` counts typed ``StreamChunk`` values, not provider frames: one frame
    carrying text plus two parallel tool-call fragments arrives here as three chunks.
    """
    chunks = content_chars = reasoning_chars = tool_calls = 0
    completed = False
    try:
        async for chunk in stream:
            chunks += 1
            if isinstance(chunk, TextStreamChunk):
                content_chars += len(chunk.text)
            elif isinstance(chunk, ReasoningStreamChunk):
                reasoning_chars += len(chunk.text)
            elif isinstance(chunk, ToolCallStreamChunk):
                tool_calls += 1
            yield chunk
        completed = True
    finally:
        logger.info(
            "LLM_STREAM_END model=%s chunks=%d content_chars=%d reasoning_chars=%d "
            "tool_call_deltas=%d completed=%s",
            model, chunks, content_chars, reasoning_chars, tool_calls, completed,
        )


def observe_llm_stream(stream: AsyncIterator[StreamChunk], *, model: str) -> AsyncIterator[StreamChunk]:
    return ClosingStream(_observe_llm_stream(stream, model=model), stream)
