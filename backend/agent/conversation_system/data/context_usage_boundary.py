"""Content-free canonical history boundary used by lightweight meta reads."""
from __future__ import annotations

from typing import Any

from infra.sqlite import get_conn


def load(user_id: str, conversation_id: str) -> dict[str, Any] | None:
    """Return trusted count/tail identity without loading any message payload."""
    row = get_conn().execute(
        """
        SELECT c.message_count,
               (SELECT m.msg_id
                  FROM messages m
                 WHERE m.conversation_id=c.id AND m.is_canonical=1
                 ORDER BY m.msg_index DESC
                 LIMIT 1) AS last_message_id
          FROM conversations c
         WHERE c.id=? AND c.user_id=?
        """,
        (conversation_id, user_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "message_count": max(0, int(row["message_count"] or 0)),
        "last_message_id": str(row["last_message_id"] or ""),
    }
