"""Bounded structural diagnostics for normalized LLM streams, without payloads."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterable, Sized
from typing import Any, cast

logger = logging.getLogger(__name__)


class EmptyLLMResponseError(RuntimeError):
    """A completed model call produced no text, reasoning, or tool calls."""


def _field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return cast(dict[object, Any], value).get(name)
    return getattr(value, name, None)


async def observe_llm_stream(stream: Any, *, model: str) -> AsyncIterator[Any]:
    """Yield original chunks and record only aggregate lengths and counts.

    Stream failures propagate unchanged so the caller's retry policy still applies.
    No content, reasoning, tool arguments, or provider error messages are logged.
    """
    chunks = content_chars = reasoning_chars = tool_calls = 0
    completed = False
    try:
        async for chunk in stream:
            chunks += 1
            for choice in cast(Iterable[Any], _field(chunk, "choices") or []):
                delta = _field(choice, "delta")
                content = _field(delta, "content")
                reasoning = _field(delta, "reasoning_content")
                content_chars += len(content) if isinstance(content, str) else 0
                reasoning_chars += len(reasoning) if isinstance(reasoning, str) else 0
                calls = _field(delta, "tool_calls")
                tool_calls += len(cast(Sized, calls)) if isinstance(calls, (list, tuple)) else 0
            yield chunk
        completed = True
    finally:
        logger.info(
            "LLM_STREAM_END model=%s chunks=%d content_chars=%d reasoning_chars=%d "
            "tool_call_deltas=%d completed=%s",
            model, chunks, content_chars, reasoning_chars, tool_calls, completed,
        )
