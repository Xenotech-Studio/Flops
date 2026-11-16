"""Bounded Responses evidence: types, lengths and numeric usage, never payloads."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, cast


def _label(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", value) else "unknown"


def safe_usage(value: Any) -> Dict[str, Any]:
    """An explicit allowlist, also usable for attempt accounting diagnostics."""
    if not isinstance(value, Mapping):
        return {}
    value = cast(Mapping[str, Any], value)
    out: Dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens",
                "cached_tokens", "cache_write_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                "prompt_cache_hit_tokens"):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
            out[key] = number
    for key in ("input_tokens_details", "output_tokens_details", "prompt_tokens_details", "completion_tokens_details"):
        details = value.get(key)
        if isinstance(details, Mapping):
            details = cast(Mapping[str, Any], details)
            numbers: Dict[str, int] = {}
            for name in ("cached_tokens", "cache_write_tokens", "reasoning_tokens", "audio_tokens", "text_tokens"):
                number = details.get(name)
                if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
                    numbers[name] = number
            out[key] = numbers
    return out


class ResponsesDiagnostics:
    """One aggregate per HTTP attempt. IDs, text and opaque state are not retained."""

    def __init__(self, attempt_id: str, backend: str) -> None:
        self.attempt_id = attempt_id
        self.backend = backend
        self.events: Dict[str, int] = {}
        self.items: Dict[int, Dict[str, Any]] = {}
        self.terminal: Dict[str, str] = {}
        self.usage: Dict[str, Any] = {}
        self.delta_chars: Dict[str, int] = {}

    def observe(self, event: Dict[str, Any]) -> None:
        kind = _label(event.get("type"))
        if kind not in self.events and len(self.events) >= 48:
            kind = "other"
        self.events[kind] = self.events.get(kind, 0) + 1
        delta = event.get("delta")
        if isinstance(delta, str) and kind.endswith(".delta"):
            self.delta_chars[kind] = self.delta_chars.get(kind, 0) + len(delta)
        item = event.get("item")
        if isinstance(item, dict):
            self._item(cast(Dict[str, Any], item), event.get("output_index", 0))
        response = event.get("response")
        if kind in ("response.completed", "response.failed", "response.incomplete", "error"):
            self.terminal = {"event": kind}
            if isinstance(response, dict):
                response = cast(Dict[str, Any], response)
                self.terminal["status"] = _label(response.get("status"))
                details = response.get("incomplete_details")
                if isinstance(details, dict):
                    self.terminal["reason"] = _label(cast(Dict[str, Any], details).get("reason"))
                self.usage = safe_usage(response.get("usage"))
                output = response.get("output")
                if isinstance(output, list):
                    for index, entry in enumerate(cast(List[Any], output)):
                        if isinstance(entry, dict):
                            self._item(cast(Dict[str, Any], entry), index)
                error = response.get("error")
            else:
                error = event.get("error")
            if isinstance(error, dict):
                self.terminal["error_code"] = _label(cast(Dict[str, Any], error).get("code"))

    def _item(self, item: Dict[str, Any], index: Any) -> None:
        if not isinstance(index, int) or not 0 <= index < 128:
            return
        counts: Dict[str, Any] = {"type": _label(item.get("type"))}
        for field, target in (("encrypted_content", "encrypted_chars"), ("arguments", "arguments_chars")):
            value = item.get(field)
            counts[target] = len(value) if isinstance(value, str) else 0
        for field, target in (("content", "text_chars"), ("summary", "summary_chars")):
            raw_parts = item.get(field)
            parts: List[Dict[str, Any]] = ([cast(Dict[str, Any], part) for part in cast(List[Any], raw_parts)
                if isinstance(part, dict)] if isinstance(raw_parts, list) else [])
            counts[target] = sum(len(str(part["text"])) for part in parts if isinstance(part.get("text"), str))
            counts[field + "_types"] = sorted({_label(part.get("type")) for part in parts})[:24]
        counts["has_call_identity"] = bool(item.get("name") or item.get("call_id"))
        self.items[index] = counts

    def snapshot(self) -> Dict[str, Any]:
        return {"attempt_id": self.attempt_id, "backend": self.backend,
                "events": dict(self.events), "delta_chars": dict(self.delta_chars),
                "output_items": [dict(self.items[i]) for i in sorted(self.items)],
                "terminal": dict(self.terminal), "usage": dict(self.usage)}
