"""Read-only encrypted archive analysis; never print request content or key material.

An optional raw 32-byte K_conv is read from an already-open file descriptor >=3.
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

from agent.llm_system.request_capture import decrypt_record
from agent.llm_system.request_capture_store import CaptureStore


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
    common_items = 0
    if isinstance(old, list) and isinstance(new, list):
        for x, y in zip(cast(list[Any], old), cast(list[Any], new)):
            if ordered(x) != ordered(y):
                break
            common_items += 1
    return {"identical_http_bytes": left == right, "common_http_bytes": common,
            "same_sections": sections, "unchanged_leading_input_items": common_items,
            "note": "HTTP byte/item prefixes are not provider-rendered token prefixes"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--conversation", required=True)
    parser.add_argument("--after", type=int, default=0, help="exclusive archive sequence cursor")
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
            result = {name: row[name] for name in ("seq", "attempt_id", "capture_id", "run_id", "step", "runner_attempt", "retry",
                                                   "operation_id", "http_attempt", "purpose", "model", "backend", "build_id",
                                                   "observed_at", "outcome", "input_tokens", "cached_tokens", "body_bytes")}
            if key is not None:
                try:
                    raw, context = decrypt_record(row, key)
                except Exception:
                    raise SystemExit("Cannot decrypt this record with the supplied conversation key") from None
                result["config_sha256"] = context.get("config_sha256")
                if previous is not None and previous[0]["purpose"] == row["purpose"]:
                    result["compared_with_seq"] = previous[0]["seq"]
                    result["diff"] = compare(previous[1], raw)
                previous = row, raw
            print(json.dumps(result, ensure_ascii=False))
            cursor = row["seq"]


if __name__ == "__main__":
    main()
