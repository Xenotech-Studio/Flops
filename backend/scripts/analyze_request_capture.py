"""Read-only mixed-format archive analysis; never print body text or key material.

Plaintext records are analyzed directly. Legacy ciphertext optionally accepts an
already authorized raw 32-byte K_conv from an already-open file descriptor >=3.
No model calls, product database access, credential recovery, or plaintext export.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, cast

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "flops_agent" / "src"))
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND.parent))

from agent.llm_system.request_capture import read_record
from agent.llm_system.request_capture_store import CaptureStore, ENCRYPTED_ENCODING, PLAINTEXT_ENCODING

_FIELDS = frozenset({"instructions", "tools", "input", "model", "prompt_cache_key", "reasoning", "effort", "summary",
                     "type", "role", "content", "text", "arguments", "output", "call_id", "id", "name", "parameters",
                     "description", "encrypted_content", "image_url", "input_schema", "function", "tool_choice",
                     "parallel_tool_calls", "include", "store", "stream", "properties", "required"})


def shape(value: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"json_type": type(value).__name__}
    if isinstance(value, (str, list, dict)):
        result["length"] = len(cast("str | list[Any] | dict[str, Any]", value))
    if isinstance(value, str):
        result["utf8_bytes"] = len(value.encode("utf-8"))
    if isinstance(value, dict):
        allowed = {"system", "developer", "user", "assistant", "tool", "message", "function_call", "function_call_output",
                   "reasoning", "input_text", "output_text", "input_image", "function"}
        for field in ("role", "type"):
            item = cast(dict[str, Any], value).get(field)
            if isinstance(item, str) and item in allowed:
                result[field] = item
    return result


def first_difference(left: Any, right: Any, path: str = "$", depth: int = 0) -> dict[str, Any] | None:
    """Structural location only; redact arbitrary schema keys and all leaf values."""
    if left == right:
        # Object order can still affect the serialized input supplied upstream.
        if json.dumps(left, ensure_ascii=False) == json.dumps(right, ensure_ascii=False):
            return None
    if depth < 80 and isinstance(left, dict) and isinstance(right, dict):
        a, b = cast(dict[str, Any], left), cast(dict[str, Any], right)
        for ka, kb in zip(a, b):
            if ka != kb:
                return {"path": path, "change": "object_key_order_or_set", "before": shape(a), "after": shape(b)}
            label = ka if ka in _FIELDS else "<field>"
            found = first_difference(a[ka], b[kb], path + "." + label, depth + 1)
            if found is not None:
                return found
    elif depth < 80 and isinstance(left, list) and isinstance(right, list):
        for index, (a, b) in enumerate(zip(cast(list[Any], left), cast(list[Any], right))):
            found = first_difference(a, b, f"{path}[{index}]", depth + 1)
            if found is not None:
                return found
    result: dict[str, Any] = {"path": path, "change": "value_or_length", "before": shape(left), "after": shape(right)}
    if isinstance(left, str) and isinstance(right, str):
        common = 0
        for a, b in zip(left, right):
            if a != b:
                break
            common += 1
        result["unchanged_leading_characters"] = common
    return result


def compare(left: bytes, right: bytes) -> dict[str, Any]:
    a, b = json.loads(left), json.loads(right)
    common = 0
    for x, y in zip(left, right):
        if x != y:
            break
        common += 1
    # Deliberately omit values and arbitrary JSON paths, which can contain text.
    def ordered(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    sections = {name: ordered(a.get(name)) == ordered(b.get(name))
                for name in ("instructions", "tools", "input", "model", "prompt_cache_key", "reasoning")}
    old, new = a.get("input", []), b.get("input", [])
    old_items = cast(list[Any], old) if isinstance(old, list) else None
    new_items = cast(list[Any], new) if isinstance(new, list) else None
    common_items = 0
    if old_items is not None and new_items is not None:
        for x, y in zip(old_items, new_items):
            if ordered(x) != ordered(y):
                break
            common_items += 1
    first_input = None
    if old_items is not None and new_items is not None and common_items < max(len(old_items), len(new_items)):
        before = old_items[common_items] if common_items < len(old_items) else None
        after = new_items[common_items] if common_items < len(new_items) else None
        first_input = {"index": common_items, "before": shape(before), "after": shape(after),
                       "difference": first_difference(before, after, f"$.input[{common_items}]")}
    return {"identical_http_bytes": left == right, "common_http_bytes": common,
            "same_sections": sections, "unchanged_leading_input_items": common_items,
            "input_items_before": len(old_items) if old_items is not None else None,
            "input_items_after": len(new_items) if new_items is not None else None,
            "old_input_is_exact_prefix": old_items is not None and new_items is not None and common_items == len(old_items),
            "first_structural_difference": first_difference(a, b), "first_input_difference": first_input,
            "note": "HTTP byte/item prefixes are not provider-rendered token prefixes"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--conversation", required=True)
    parser.add_argument("--after", type=int, default=0, help="exclusive archive sequence cursor")
    parser.add_argument("--through", type=int, help="inclusive sequence cutoff for a reproducible cohort")
    parser.add_argument("--key-fd", type=int, help="optional raw 32-byte conversation key descriptor, never argv/environment")
    args = parser.parse_args()
    key = None
    if args.key_fd is not None:
        if args.key_fd < 3:
            parser.error("--key-fd must be >=3")
        key = os.read(args.key_fd, 33)
        if len(key) != 32:
            parser.error("key descriptor must contain exactly 32 bytes")
    store = CaptureStore(args.db)
    previous: tuple[dict[str, Any], bytes] | None = None
    cursor = args.after
    while True:
        rows = store.rows(args.user, args.conversation, after=cursor)
        if not rows:
            break
        for row in rows:
            if args.through is not None and row["seq"] > args.through:
                return
            result = {name: row[name] for name in ("seq", "attempt_id", "capture_id", "run_id", "step", "runner_attempt", "retry",
                                                   "operation_id", "http_attempt", "purpose", "model", "backend", "build_id",
                                                   "observed_at", "outcome", "input_tokens", "cached_tokens", "body_bytes")}
            encoding = row.get("encoding", ENCRYPTED_ENCODING)
            result["encoding"] = encoding
            if encoding == PLAINTEXT_ENCODING or key is not None:
                try:
                    raw, context = read_record(row, key)
                except Exception:
                    raise SystemExit("Cannot read this record with its declared encoding and available authorization") from None
                result["body_analysis"] = "available"
                result["config_sha256"] = context.get("config_sha256")
                if previous is not None and all(previous[0][field] == row[field] for field in ("purpose", "capture_id", "model", "backend", "build_id")):
                    result["compared_with_seq"] = previous[0]["seq"]
                    result["diff"] = compare(previous[1], raw)
                previous = row, raw
            else:
                result["body_analysis"] = "legacy_encrypted_no_key"
                previous = None  # Never bridge a gap hidden by an unreadable request.
            print(json.dumps(result, ensure_ascii=False))
            cursor = row["seq"]


if __name__ == "__main__":
    main()
