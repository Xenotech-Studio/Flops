"""Audit context boundaries on an isolated SQLite copy without editing generations.

Set FLOPS_SQLITE_PATH to the isolated database copy. Use ``audit`` for all
generations or ``inspect --user U --conversation C`` for one.
Identity (v3) generations are verified from stored message ids alone, so
encrypted conversations need no key; v2 content generations of encrypted
history still require the conversation key to verify their content.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

if __name__ == "__main__":
    sqlite_path = os.environ.get("FLOPS_SQLITE_PATH")
    if not sqlite_path or not Path(sqlite_path).is_file() or (Path("/home/ubuntu/database/flops.sqlite").exists()
            and Path(sqlite_path).samefile("/home/ubuntu/database/flops.sqlite")):
        raise SystemExit("Set FLOPS_SQLITE_PATH to an existing isolated database copy.")

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))  # repo root: config.py
sys.path.insert(0, os.path.join(_HERE, ".."))         # backend/
sys.path.insert(0, os.path.join(_HERE, "..", "flops_agent", "src"))

from agent.conversation_system.data import context_policy as persistence  # noqa: E402
from agent.conversation_system.data import hybrid_store  # noqa: E402
from flops_agent.engine import stable_compaction as stable  # noqa: E402
from infra.sqlite import get_conn  # noqa: E402


def _plaintext_messages(user_id: str, conversation_id: str) -> Optional[List[Dict[str, Any]]]:
    """Storage view of a plaintext conversation; ``None`` when any row is encrypted."""
    encrypted = get_conn().execute(
        """SELECT 1 FROM messages WHERE conversation_id=? AND is_canonical=1 AND (
             content_ciphertext IS NOT NULL OR tool_calls_ciphertext IS NOT NULL
             OR reasoning_content_ciphertext IS NOT NULL) LIMIT 1""", (conversation_id,)).fetchone()
    if encrypted is not None:
        return None
    merged = hybrid_store.load_merged_conversation(None, user_id, conversation_id)
    if merged is None or merged.get("encrypted"):
        return None
    return list(merged.get("messages") or [])


def inspect_generation(user_id: str, conversation_id: str) -> Dict[str, Any]:
    state, active = persistence.load(user_id, conversation_id)
    if state is None:
        return {"status": "no_generation"}
    if stable.identity_field_of(state) is not None:
        field = str(stable.identity_field_of(state))
        rows = get_conn().execute(
            "SELECT msg_id FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 ORDER BY msg_index",
            (conversation_id, user_id)).fetchall()
        messages: Optional[List[Dict[str, Any]]] = [{field: str(r[0])} for r in rows]
    else:
        messages = _plaintext_messages(user_id, conversation_id)
    if messages is None:
        return {"status": "encrypted_needs_client_key", "projection_id": state.get("projection_id"),
                "digest_version": state.get("history_digest_version")}
    verdict = stable.check_history(state, messages)
    out: Dict[str, Any] = {"status": verdict.status, "legacy": verdict.legacy,
                           "projection_id": state["projection_id"], "generation": state.get("generation"),
                           "tail_start": state["tail_start"], "boundary_count": state["boundary_count"],
                           "messages": len(messages), "summary": active.id if active else None,
                           "digest_version": state.get("history_digest_version")}
    if verdict.legacy and active is not None:
        out["recovery"] = "rebuild_from_canonical_history_on_next_request"
    return out


def audit() -> List[Dict[str, Any]]:
    rows = get_conn().execute(
        """SELECT id, user_id FROM conversations
             WHERE json_extract(meta_json, '$.context_projection_state_v1') IS NOT NULL""").fetchall()
    report: List[Dict[str, Any]] = []
    for row in rows:
        try:
            plan = inspect_generation(str(row["user_id"]), str(row["id"]))
        except (ValueError, stable.ProjectionFailure) as exc:
            plan = {"status": f"error:{exc}"}
        report.append({"conversation_id": row["id"], "user_id": row["user_id"], **plan})
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("audit")
    rp = sub.add_parser("inspect")
    rp.add_argument("--user", required=True)
    rp.add_argument("--conversation", required=True)
    args = parser.parse_args(argv)
    if args.command == "audit":
        for item in audit():
            print(json.dumps(item, ensure_ascii=False))
        return 0
    result = inspect_generation(args.user, args.conversation)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "match" else 1


if __name__ == "__main__":
    raise SystemExit(main())
