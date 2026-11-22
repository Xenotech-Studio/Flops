"""Inventory archived context summaries for one owner without loading message bodies."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3


QUERY = """
WITH archive AS (
    SELECT p.conversation_id, p.id, p.covers_exclusive_end,
           count(*) OVER (PARTITION BY p.conversation_id) AS archive_count,
           row_number() OVER (
             PARTITION BY p.conversation_id ORDER BY p.created_at DESC, p.id DESC
           ) AS newest
      FROM conversations c JOIN compactions p ON p.conversation_id=c.id
     WHERE c.user_id=:owner
)
SELECT c.id AS conversation_id, c.encrypted, newest.archive_count,
       c.active_context_summary_id IS NOT NULL AS active_summary,
       CASE WHEN c.active_context_summary_id IS NULL THEN newest.covers_exclusive_end
            ELSE active.covers_exclusive_end END AS candidate_end,
       json_extract(c.meta_json, '$.context_projection_state_v1.reason') AS reason,
       json_extract(c.meta_json, '$.context_projection_state_v1.history_digest_version') AS digest_version,
       json_type(c.meta_json, '$.context_projection_state_v1.legacy_summary_trust')='object' AS trusted,
       json_type(c.meta_json, '$.context_projection_snapshot')='object' AS has_budget_snapshot,
       json_extract(c.meta_json, '$.active_chat_v2_run_id') IS NOT NULL AS active_run_marker,
       EXISTS (SELECT 1 FROM context_compaction_tasks t
               WHERE t.conversation_id=c.id AND t.outcome='running') AS running_task_marker,
       (SELECT count(*) FROM messages m
        WHERE m.conversation_id=c.id AND m.is_canonical=1) AS canonical_count,
       EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id AND m.is_canonical=1
               AND (m.content_ciphertext IS NOT NULL OR m.reasoning_content_ciphertext IS NOT NULL
                    OR m.tool_calls_ciphertext IS NOT NULL)) AS encrypted_history
  FROM conversations c
  JOIN archive newest ON newest.conversation_id=c.id AND newest.newest=1
  LEFT JOIN compactions active ON active.conversation_id=c.id AND active.id=c.active_context_summary_id
 WHERE c.user_id=:owner
 ORDER BY c.id
"""


def disposition(row: dict[str, object]) -> str:
    if row["trusted"]:
        return "trust_already_recorded"
    if row["active_summary"] and row["digest_version"] in (2, 3):
        return "existing_verified_generation"
    end, count = row["candidate_end"], row["canonical_count"]
    if not isinstance(end, int) or not isinstance(count, int) or not 0 < end < count:
        return "candidate_boundary_invalid"
    if row["active_run_marker"] or row["running_task_marker"]:
        return "activity_marker_requires_recheck"
    if row["encrypted"] or row["encrypted_history"]:
        return "requires_authorized_client"
    if not row["active_summary"] and row["reason"] != "legacy_summary_source_unverified":
        return "requires_archive_only_support"
    return "plaintext_preflight_candidate"


def inventory(path: Path, owner: str) -> dict[str, object]:
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        sessions = conn.execute(
            "SELECT count(*) FROM conversations WHERE user_id=?", (owner,)
        ).fetchone()[0]
        rows: list[dict[str, object]] = []
        for raw in conn.execute(QUERY, {"owner": owner}):
            row = dict(raw)
            row["disposition"] = disposition(row)
            rows.append(row)
    return {
        "account_sessions": sessions,
        "sessions_with_archives": len(rows),
        "archive_rows": sum(int(str(row["archive_count"])) for row in rows),
        "dispositions": dict(Counter(row["disposition"] for row in rows)),
        "activity_markers": sum(bool(row["active_run_marker"] or row["running_task_marker"]) for row in rows),
        "sessions": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--details", action="store_true", help="Include per-conversation metadata.")
    args = parser.parse_args()
    result = inventory(args.database, args.owner)
    if not args.details:
        result.pop("sessions")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
