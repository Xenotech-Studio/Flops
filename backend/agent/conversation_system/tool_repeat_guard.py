"""Product policy: stop a run after ten consecutive identical tool calls.

Count persisted history rather than runner-local state, so recovery keeps the
budget. Tool results do not break the sequence; visible assistant text and any
non-tool message do. A tool-bearing assistant's text precedes its calls.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

TOOL_REPEAT_LIMIT = 10


def repeated_tail_tool(messages: Sequence[Dict[str, Any]], run_id: str) -> Optional[str]:
    """Return the tool name if this run's uninterrupted tail reaches the limit."""
    if not run_id:
        return None
    signature: Optional[Tuple[str, str]] = None
    count = 0
    for message in reversed(messages):
        if message.get("run_id") != run_id:
            break
        role = message.get("role")
        if role == "tool":
            continue
        if role != "assistant":
            break
        calls = cast(List[Dict[str, Any]], message.get("tool_calls") or [])
        for call in reversed(calls):
            function = cast(Dict[str, Any], call.get("function") or {})
            name = function.get("name")
            if not isinstance(name, str) or not name:
                return None
            arguments = function.get("arguments", {})
            try:
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                normalized = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                # Malformed arguments cannot be identified safely as the same call.
                return None
            current = (name, normalized)
            if signature is not None and current != signature:
                return None
            signature = current
            count += 1
            if count >= TOOL_REPEAT_LIMIT:
                return name
        if message.get("content") or not calls:
            break
    return None
