"""Capability-page collection over the application's existing LLM stream seam."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, cast

from agent.llm_system.stream_chunks import ReasoningEvidenceFinishChunk
from flops_agent.engine.stream import StreamAccumulator
from flops_agent.entities.contracts import FinishStreamChunk, ReasoningStreamChunk
from flops_agent.seams.llm_client import LLMStreamClient


@dataclass
class ProbeCompletion:
    accumulator: StreamAccumulator = field(default_factory=StreamAccumulator)
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    thinking_seconds: float = 0.0
    reasoning_summary_chars: int = 0
    encrypted_content_chars: int = 0

    @property
    def reasoning_evidence(self) -> dict[str, Any]:
        return {
            "sources": [source for source, count in (
                ("reasoning_summary", self.reasoning_summary_chars),
                ("encrypted_content", self.encrypted_content_chars),
            ) if count > 0],
            "reasoning_summary_chars": self.reasoning_summary_chars,
            "encrypted_content_chars": self.encrypted_content_chars,
        }

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return [
            {"id": call.id, "type": call.type,
             "function": {"name": call.function.name, "arguments": call.function.arguments}}
            for call in self.accumulator.tool_calls()
        ]

    def require_answer(self) -> None:
        # A tool request is retained for diagnosis; this test page never executes tools.
        if self.finish_reason != "stop" or self.tool_calls:
            raise RuntimeError(f"LLM test did not complete an answer (finish_reason={self.finish_reason or 'missing'})")


def _usage_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep terminal token counters, not arbitrary upstream fields; never sum snapshots."""
    out: dict[str, Any] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
                "cache_read_input_tokens", "cache_creation_input_tokens", "cached_tokens"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[key] = value
    for key in ("prompt_tokens_details", "completion_tokens_details", "input_tokens_details", "output_tokens_details"):
        details = raw.get(key)
        if isinstance(details, dict):
            out[key] = {k: v for k, v in cast(dict[str, Any], details).items()
                        if k in ("cached_tokens", "reasoning_tokens", "audio_tokens", "accepted_prediction_tokens", "rejected_prediction_tokens")
                        and isinstance(v, int) and not isinstance(v, bool) and v >= 0}
    return out


async def collect_completion(client: LLMStreamClient, result: ProbeCompletion, **kwargs: Any) -> None:
    """Consume all four public chunk types. Partial state survives exceptions for logs."""
    started = time.monotonic()
    stream = await client.acompletion(**kwargs)
    async for chunk in stream:
        for _event in result.accumulator.feed(chunk):
            pass
        if isinstance(chunk, ReasoningStreamChunk) and chunk.text:
            result.thinking_seconds = time.monotonic() - started
        elif isinstance(chunk, FinishStreamChunk):
            if chunk.reason:
                result.finish_reason = chunk.reason
            if isinstance(chunk, ReasoningEvidenceFinishChunk):
                result.reasoning_summary_chars = chunk.reasoning_summary_chars
                result.encrypted_content_chars = chunk.encrypted_content_chars
            if chunk.usage is not None:
                result.usage = _usage_fields(chunk.usage)
    result.require_answer()


def safe_parameters(kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Explicit allowlist for UI/debug previews: no URLs, headers, keys or OAuth data."""
    out: dict[str, Any] = {}
    choices = {
        "flops_backend": {"siwc", "codex", "openai", "gemini", "anthropic", "deepseek", "zhipu-coding", "xingchiapi"},
        "reasoning_effort": {"none", "minimal", "low", "medium", "high", "xhigh", "max"},
        "reasoning_summary": {"auto", "concise", "detailed"},
        "type": {"enabled", "disabled", "adaptive"},
        "display": {"summarized", "omitted", "updates"},
        "thinkingLevel": {"minimal", "low", "medium", "high", "xhigh"},
        "effort": {"none", "low", "medium", "high", "xhigh", "max"},
    }
    for key, value in kwargs.items():
        if key in choices and isinstance(value, str) and value in choices[key]:
            out[key] = value
        elif key in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "max_output_tokens", "siwc_output_limit", "budget_tokens", "thinkingBudget"):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[key] = value
        elif key in ("stream", "enable_thinking", "enabled", "include_usage", "includeThoughts") and isinstance(value, bool):
            out[key] = value
        elif key in ("thinking", "thinkingConfig", "reasoning", "extra_body", "output_config", "stream_options") and isinstance(value, dict):
            out[key] = safe_parameters(cast(dict[str, Any], value))
    return out


def safe_error(exc: Exception, kwargs: Mapping[str, Any] | None = None) -> str:
    """Redact credentials echoed by an SDK in its exception, including nested headers."""
    message = str(exc)
    def redact_values(value: Any, sensitive: bool = False) -> None:
        nonlocal message
        if isinstance(value, dict):
            for key, item in cast(dict[str, Any], value).items():
                redact_values(item, sensitive or bool(re.search(r"key|token|secret|password|authorization|headers|cookie", key, re.I)))
        elif sensitive and isinstance(value, str) and value:
            message = message.replace(value, "[redacted]")
    redact_values(dict(kwargs or {}))
    message = re.sub(r"(?i)Bearer\s+[^\s\"',}]+", "Bearer [redacted]", message)
    return message[:2000]
