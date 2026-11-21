"""Opt in to a particular archived summary for a plaintext conversation.

Only the regular storage/projection code handles message content in memory.
Conversations that never recorded a run budget snapshot can be budgeted against an
explicit operator estimate (``--budget-model`` and ``--fixed-overhead-tokens``); the
trust record names which basis was used.
No model calls are made. Standard output contains operational metadata only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    path = os.environ.get("FLOPS_SQLITE_PATH")
    if not path or not Path(path).is_file():
        raise SystemExit("FLOPS_SQLITE_PATH must point to an existing database")

_BACKEND = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(_BACKEND.parent), str(_BACKEND), str(_BACKEND / "flops_agent" / "src")]

from agent.conversation_system import compress
from agent.conversation_system.data import context_policy as persistence
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.message_metadata import format_message_metadata
from flops_agent.engine import stable_compaction as stable
from infra import redis_clients
from infra.sqlite import get_conn, transaction

REASON = "operator_trusted_legacy_summary"
STATE_PATH = "$." + stable.STATE_KEY
READ_META = """
    SELECT encrypted, model, active_context_summary_id AS active,
           json_extract(meta_json, ?) AS state,
           json_extract(meta_json, '$.active_chat_v2_run_id') AS active_run,
           json_extract(meta_json, '$.context_projection_snapshot') AS snapshot
    FROM conversations WHERE id=? AND user_id=?
"""


def _busy(conn: Any, conversation_id: str, row: Any) -> bool:
    return bool(row["active_run"] or conn.execute(
        "SELECT 1 FROM context_compaction_tasks WHERE conversation_id=? AND outcome='running' LIMIT 1",
        (conversation_id,),
    ).fetchone())


def migrate(owner: str, conversation_id: str, summary_id: str, model: str,
            *, apply: bool = False, budget_model: str | None = None,
            fixed_overhead_tokens: int = 0) -> dict[str, Any]:
    conn = get_conn()
    key = (STATE_PATH, conversation_id, owner)
    row = conn.execute(READ_META, key).fetchone()
    if row is None:
        return {"status": "missing_or_not_owned"}
    state: dict[str, Any] | None = json.loads(row["state"]) if row["state"] else None
    if state and state.get("legacy_summary_trust", {}).get("summary_id") == summary_id:
        return {"status": "already_migrated"}
    if row["encrypted"] or conn.execute(
        """SELECT 1 FROM messages WHERE conversation_id=? AND is_canonical=1 AND
           (content_ciphertext IS NOT NULL OR reasoning_content_ciphertext IS NOT NULL
            OR tool_calls_ciphertext IS NOT NULL) LIMIT 1""",
        (conversation_id,),
    ).fetchone():
        return {"status": "encrypted_requires_authorized_client"}
    if _busy(conn, conversation_id, row):
        return {"status": "active_work"}
    restored = state and state.get("reason") == "legacy_summary_source_unverified" and not row["active"]
    legacy = not state or state.get("history_digest_version") not in stable.VERIFIED_DIGEST_VERSIONS
    if not restored and not (legacy and row["active"] == summary_id and (
        not state or state.get("active_summary_id") == summary_id
    )):
        return {"status": "ineligible_generation"}
    if row["model"] and row["model"] != model:
        return {"status": "model_changed"}
    snapshot: dict[str, Any] = json.loads(row["snapshot"]) if row["snapshot"] else {}
    window = int(snapshot.get("model_max_input_tokens") or 0)
    hard_limit = int(snapshot.get("verbatim_hard_max_tokens") or 0)
    # Standalone tooling has no access to the request-scoped model resolver.
    # Use the hard line recorded by the live projection and the wire guard margin.
    safety = int(hard_limit * 0.895)
    fixed_tokens = sum(int(snapshot.get(field) or 0)
                       for field in ("primary_system_tokens", "tools_schema_tokens"))
    budget_basis: dict[str, Any] = {"source": "run_snapshot"}
    if fixed_tokens <= 0 or not 0 < hard_limit <= window or not row["model"]:
        # A partial or mismatched snapshot is not replaced by an estimate. Only a
        # conversation that never recorded one may use the operator's stated budget.
        if snapshot or not budget_model or fixed_overhead_tokens <= 0:
            return {"status": "missing_matching_budget_snapshot"}
        window = compress.model_max_input_tokens_for(budget_model)
        hard_limit = compress.verbatim_hard_max_tokens(budget_model)
        safety = compress.context_wire_safe_tokens(budget_model)
        fixed_tokens = fixed_overhead_tokens
        if not 0 < hard_limit <= window:
            return {"status": "missing_matching_budget_snapshot"}
        budget_basis = {"source": "operator_estimate", "model": budget_model,
                        "window_tokens": window, "fixed_overhead_tokens": fixed_tokens}

    record = persistence.load_record(owner, conversation_id, summary_id)
    if record is None:
        return {"status": "missing_archive"}
    if restored:
        newest = conn.execute(
            "SELECT id FROM compactions WHERE conversation_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if newest is None or newest["id"] != summary_id:
            return {"status": "archive_is_not_latest"}

    rows = persistence.canonical_rows(conversation_id)
    # Match the ordinary plaintext projection view without populating Redis.
    messages = [compress.prepare_context_history_message(
        hybrid_store._strip_for_api(message),  # pyright: ignore[reportPrivateUsage] — same shape as merged storage view
    ) for message in hybrid_store.get_conv_messages(conversation_id)]
    if len(messages) != len(rows) or not 0 < record.covers_exclusive_end < len(messages):
        return {"status": "invalid_coverage"}
    config, policy = compress.context_policy_config()
    previous: dict[str, Any] = state or stable.initial_state(
        config, policy, messages, None, format_metadata=format_message_metadata,
        window_usable=window, fixed_overhead_tokens=fixed_tokens,
    )
    # Recompute the baseline digest even for a retired v2 generation. Its digest
    # is a future rewrite detector, and never evidence of the archive's origin.
    previous = {**previous, "history_digest_version": None, "summary_checkpoints": []}
    try:
        candidate = stable.next_generation(
            config, policy, messages, previous, record,
            format_metadata=format_message_metadata,
            target_tokens=int(previous.get("target_tokens") or safety),
            fixed_overhead_tokens=fixed_tokens, minimum_tail_tokens=0,
            reason=REASON, send_safety_tokens=safety,
        )
    except stable.ProjectionFailure as exc:
        return {"status": str(exc)}
    candidate["legacy_summary_trust"] = {
        "summary_id": summary_id, "source_verified": False,
        "accepted_at": datetime.now(timezone.utc).isoformat(),
        "previous_state": state, "previous_active_summary_id": row["active"],
        "budget_basis": budget_basis,
    }
    report = {"status": "ready", "summary_id": summary_id, "covered": record.covers_exclusive_end,
              "estimated_tokens": candidate["committed_tokens"], "safety_tokens": safety,
              "budget_basis": budget_basis["source"]}
    if not apply:
        return report

    with transaction(immediate=True):
        current = conn.execute(READ_META, key).fetchone()
        if (current is None or tuple(current) != tuple(row) or _busy(conn, conversation_id, current)
                or persistence.canonical_rows(conversation_id) != rows
                or persistence.load_record(owner, conversation_id, summary_id) != record):
            return {"status": "concurrent_change"}
        if restored:
            newest = conn.execute(
                "SELECT id FROM compactions WHERE conversation_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if newest is None or newest["id"] != summary_id:
                return {"status": "concurrent_change"}
        conn.execute(
            """UPDATE conversations
               SET active_context_summary_id=?, meta_json=json_set(COALESCE(meta_json,'{}'),?,json(?))
               WHERE id=? AND user_id=?""",
            (summary_id, STATE_PATH, json.dumps(candidate, ensure_ascii=False), conversation_id, owner),
        )
    try:
        hybrid_store.invalidate_conversation_meta_cache(conversation_id)
    except Exception:
        return {**report, "status": "migrated", "projection_id": candidate["projection_id"],
                "cache_invalidation": "failed"}
    return {**report, "status": "migrated", "projection_id": candidate["projection_id"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user", required=True)
    parser.add_argument("--conversation", required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--apply-user-trust", action="store_true")
    parser.add_argument("--budget-model", help="budget model when the conversation has no run snapshot")
    parser.add_argument("--fixed-overhead-tokens", type=int, default=0,
                        help="system + tool schema tokens assumed with --budget-model")
    parser.add_argument("--redis-url", help="optional conversation cache endpoint for invalidation after commit")
    args = parser.parse_args()
    if args.redis_url and not args.apply_user_trust:
        parser.error("--redis-url requires --apply-user-trust")
    if bool(args.budget_model) != (args.fixed_overhead_tokens > 0):
        parser.error("--budget-model and a positive --fixed-overhead-tokens go together")
    try:
        if args.redis_url:
            from redis import Redis

            redis_clients.redis_client_user = Redis.from_url(  # pyright: ignore[reportUnknownMemberType] — redis-py kwargs
                args.redis_url, socket_connect_timeout=2, socket_timeout=2)
        result = migrate(args.user, args.conversation, args.summary, args.model,
                         apply=args.apply_user_trust, budget_model=args.budget_model,
                         fixed_overhead_tokens=args.fixed_overhead_tokens)
    except Exception as exc:
        # Storage/parse exceptions may contain data.
        print(json.dumps({"status": "error", "type": type(exc).__name__}))
        return 1
    print(json.dumps(result))
    return 0 if result["status"] in {"ready", "migrated", "already_migrated"} else 2


if __name__ == "__main__":
    sys.exit(main())
