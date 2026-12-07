"""Durable terminal identities, containing only routing/version metadata.

No answer, title, key or provider error is persisted here. Storage revisions are
conservative: changing the stored body of a captured message invalidates its completion reference,
even if a writer only re-encrypted it. Never substitute a newer version/run.
"""
from __future__ import annotations
import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from infra import sqlite as _sqlite_mod
from infra.sqlite import get_conn, transaction

SCHEMA = """
CREATE TABLE IF NOT EXISTS completion_message_versions (
 conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
 msg_id TEXT NOT NULL, version INTEGER NOT NULL,
 PRIMARY KEY(conversation_id,msg_id)
);
CREATE TRIGGER IF NOT EXISTS completion_message_insert BEFORE INSERT ON messages BEGIN
 INSERT INTO completion_message_versions VALUES(NEW.conversation_id,NEW.msg_id,0)
 ON CONFLICT(conversation_id,msg_id) DO NOTHING;
 UPDATE completion_message_versions SET version=version+1
 WHERE conversation_id=NEW.conversation_id AND msg_id=NEW.msg_id AND NOT EXISTS (
   SELECT 1 FROM messages WHERE conversation_id=NEW.conversation_id AND msg_id=NEW.msg_id
    AND content IS NEW.content AND content_ciphertext IS NEW.content_ciphertext
    AND tool_calls_json IS NEW.tool_calls_json AND tool_calls_ciphertext IS NEW.tool_calls_ciphertext
    AND role IS NEW.role AND run_id IS NEW.run_id
 );
END;
CREATE TRIGGER IF NOT EXISTS completion_message_update AFTER UPDATE OF content,content_ciphertext,tool_calls_json,tool_calls_ciphertext,role,run_id ON messages
WHEN OLD.content IS NOT NEW.content OR OLD.content_ciphertext IS NOT NEW.content_ciphertext
 OR OLD.tool_calls_json IS NOT NEW.tool_calls_json OR OLD.tool_calls_ciphertext IS NOT NEW.tool_calls_ciphertext
 OR OLD.role IS NOT NEW.role OR OLD.run_id IS NOT NEW.run_id
BEGIN
 INSERT INTO completion_message_versions VALUES(NEW.conversation_id,NEW.msg_id,1)
 ON CONFLICT(conversation_id,msg_id) DO UPDATE SET version=version+1;
END;
CREATE TABLE IF NOT EXISTS conversation_run_completions (
 user_id TEXT NOT NULL,
 conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
 run_id TEXT NOT NULL,
 payload TEXT NOT NULL,
 recipients TEXT NOT NULL DEFAULT '[]',
 routed INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(user_id,conversation_id,run_id)
);
CREATE INDEX IF NOT EXISTS idx_run_completions_conv_id
 ON conversation_run_completions(conversation_id);
CREATE TABLE IF NOT EXISTS conversation_reply_recommendations (
 user_id TEXT NOT NULL,
 conversation_id TEXT NOT NULL,
 run_id TEXT NOT NULL,
 message_id TEXT NOT NULL,
 message_version INTEGER NOT NULL,
 encrypted INTEGER NOT NULL,
 agent_scope TEXT,
 details TEXT NOT NULL,
 option_count INTEGER NOT NULL,
 options TEXT,
 PRIMARY KEY(user_id,conversation_id,run_id),
 FOREIGN KEY(user_id,conversation_id,run_id)
   REFERENCES conversation_run_completions(user_id,conversation_id,run_id) ON DELETE CASCADE,
 FOREIGN KEY(conversation_id,message_id) REFERENCES messages(conversation_id,msg_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_reply_recommendations_message
 ON conversation_reply_recommendations(conversation_id,message_id);
CREATE TRIGGER IF NOT EXISTS completion_recommendation_first_version AFTER INSERT ON completion_message_versions
WHEN NEW.version != 0
BEGIN
 DELETE FROM conversation_reply_recommendations WHERE conversation_id=NEW.conversation_id AND message_id=NEW.msg_id;
END;
CREATE TRIGGER IF NOT EXISTS completion_recommendation_version AFTER UPDATE OF version ON completion_message_versions
WHEN OLD.version IS NOT NEW.version
BEGIN
 DELETE FROM conversation_reply_recommendations WHERE conversation_id=NEW.conversation_id AND message_id=NEW.msg_id;
END;
CREATE TRIGGER IF NOT EXISTS completion_recommendation_encryption AFTER UPDATE OF encrypted ON conversations
WHEN OLD.encrypted IS NOT NEW.encrypted
BEGIN
 DELETE FROM conversation_reply_recommendations WHERE conversation_id=NEW.id;
END;
"""


_schema_ready: set[str] = set()
_schema_lock = threading.Lock()


def _db_key(conn: sqlite3.Connection) -> str:
    path = str(_sqlite_mod.DB_PATH)
    return path if path and path != ":memory:" else f":memory:{id(conn)}"


def init_schema() -> None:
    conn = get_conn()
    key = _db_key(conn)
    if key in _schema_ready:
        return
    with _schema_lock:
        if key in _schema_ready:
            return
        conn.executescript(SCHEMA)
        _schema_ready.add(key)


def _has_completion_table(conn: Any) -> bool:
    # The first terminal run creates this table. History reads are read-only.
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_run_completions'"
    ).fetchone() is not None


def status(uid: str, cid: str, rid: str) -> str | None:
    """Return the durable terminal status without reading the completion payload."""
    conn = get_conn()
    if not _has_completion_table(conn):
        return None
    row = conn.execute("""
        SELECT json_extract(payload, '$.status')
        FROM conversation_run_completions WHERE user_id=? AND conversation_id=? AND run_id=?
    """, (uid, cid, rid)).fetchone()
    return row[0] if row is not None and isinstance(row[0], str) else None


def protected_receipt_failures(user_id: str, conversation_id: str, event_ids: list[str]) -> dict[str, str]:
    """Public outcome metadata for authenticated history, without reading message content."""
    if not event_ids:
        return {}
    conn = get_conn()
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_wait_outbox'"
    ).fetchone() is None:
        return {}
    if not _has_completion_table(conn):
        rows = conn.execute("""
            SELECT o.event_id, CASE
              WHEN w.notification_agent_id IS NOT NULL THEN 'authorization_failed'
              ELSE 'notification_revoked' END
            FROM external_wait_outbox o JOIN external_wait w ON w.id=o.wait_id
            WHERE o.user_id=? AND o.conversation_id=? AND o.event_id IN (SELECT value FROM json_each(?))
              AND (w.notification_revoked=1 OR w.state='revoked')
              AND (w.notification_agent_id IS NOT NULL OR w.notification_allowed=2)
        """, (user_id, conversation_id, json.dumps(event_ids)))
        return {str(row[0]): str(row[1]) for row in rows}
    rows = conn.execute("""
        SELECT o.event_id, CASE
          WHEN w.notification_agent_id IS NOT NULL AND (w.notification_revoked=1 OR w.state='revoked') THEN 'authorization_failed'
          WHEN w.notification_agent_id IS NULL AND (w.notification_revoked=1 OR w.state='revoked') THEN 'notification_revoked'
          WHEN json_extract(c.payload,'$.status')='cancelled' THEN 'stopped'
          ELSE 'execution_failed' END
        FROM external_wait_outbox o JOIN external_wait w ON w.id=o.wait_id
        LEFT JOIN external_wait_protected_result p ON p.event_id=o.event_id
        LEFT JOIN conversation_run_completions c ON c.user_id=o.user_id
          AND c.conversation_id=o.conversation_id AND c.run_id=p.standard_run_id
        WHERE o.user_id=? AND o.conversation_id=? AND o.event_id IN (SELECT value FROM json_each(?))
          AND (
            (w.notification_agent_id IS NOT NULL
             AND (w.notification_revoked=1 OR w.state='revoked'
                  OR json_extract(c.payload,'$.status') IN ('failed','interrupted','cancelled')))
            OR (w.notification_agent_id IS NULL AND w.notification_allowed=2
                AND (w.notification_revoked=1 OR w.state='revoked'))
          )
    """, (user_id, conversation_id, json.dumps(event_ids)))
    return {str(row[0]): str(row[1]) for row in rows}


def protected_receipt_legacy_results(user_id: str, conversation_id: str, event_ids: list[str]) -> dict[str, str]:
    """Return legacy protected summary ciphertexts for authorized, non-revoked receipts."""
    if not event_ids:
        return {}
    conn = get_conn()
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_wait_protected_result'"
    ).fetchone() is None:
        return {}
    rows = conn.execute("""
        SELECT o.event_id, p.ciphertext
        FROM external_wait_outbox o
        JOIN external_wait w ON w.id=o.wait_id
        JOIN external_wait_protected_result p ON p.event_id=o.event_id
        WHERE o.user_id=? AND o.conversation_id=? AND o.event_id IN (SELECT value FROM json_each(?))
          AND w.notification_agent_id IS NOT NULL
          AND w.notification_revoked=0 AND w.state NOT IN ('authorized','void','revoked')
          AND p.ciphertext IS NOT NULL AND p.ciphertext <> ''
    """, (user_id, conversation_id, json.dumps(event_ids)))
    return {str(row[0]): str(row[1]) for row in rows}


def versions(uid: str, cid: str, rid: str) -> list[list[Any]]:
    if not rid:
        return []
    # Unary '+' disables idx_msg_conv_canon_idx so SQLite uses the existing
    # idx_msg_run(run_id) index (O(log N + run_msgs)) instead of scanning all
    # canonical messages in the conversation, while keeping every ownership,
    # canonical, and ordering predicate identical.
    return [[row['msg_id'], row['version']] for row in get_conn().execute('''
      SELECT m.msg_id,COALESCE(v.version,0) AS version FROM messages m
      LEFT JOIN completion_message_versions v ON m.conversation_id=v.conversation_id AND m.msg_id=v.msg_id
      WHERE m.run_id=? AND +m.conversation_id=? AND +m.user_id=? AND m.role='assistant' AND +m.is_canonical=1
      ORDER BY m.msg_index''', (rid, cid, uid))]


def recommendation_source(uid: str, cid: str, rid: str, mid: str, version: int | None, encrypted: bool) -> bool:
    return get_conn().execute("""
      SELECT 1 FROM messages m JOIN conversations c ON c.id=m.conversation_id AND c.user_id=m.user_id
      LEFT JOIN completion_message_versions v ON v.conversation_id=m.conversation_id AND v.msg_id=m.msg_id
      WHERE m.user_id=? AND m.conversation_id=? AND m.run_id=? AND m.msg_id=?
        AND m.role='assistant' AND m.is_canonical=1 AND COALESCE(v.version,0)=? AND c.encrypted=?
    """, (uid, cid, rid, mid, version, encrypted)).fetchone() is not None


def recommendation_tail(uid: str, cid: str) -> tuple[str, str, int, bool] | None:
    """Return the current reply identity only while it is still the conversation tail."""
    conn = get_conn()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_run_completions'").fetchone() is None:
        return None
    row = conn.execute("""
      SELECT m.role,m.run_id,m.msg_id,COALESCE(v.version,0) AS version,c.encrypted
      FROM messages m JOIN conversations c ON c.id=m.conversation_id AND c.user_id=m.user_id
      LEFT JOIN completion_message_versions v ON v.conversation_id=m.conversation_id AND v.msg_id=m.msg_id
      WHERE m.user_id=? AND m.conversation_id=? AND m.is_canonical=1 AND COALESCE(m.is_meta,0)=0
      AND NOT EXISTS (
        SELECT 1 FROM conversation_inbound i WHERE i.user_id=m.user_id
        AND i.conversation_id=m.conversation_id AND i.state IN ('pending', 'waiting_key')
      )
      ORDER BY m.msg_index DESC LIMIT 1
    """, (uid, cid)).fetchone()
    if row is None or row["role"] != "assistant" or not row["run_id"]:
        return None
    return row["run_id"], row["msg_id"], row["version"], bool(row["encrypted"])


def capture(uid: str, cid: str, rid: str, reason: str, *, kind: str = 'flops',
            recipients: list[str] | None = None, wait_revision: str = '') -> dict[str, Any]:
    """Called synchronously at run clearance, before an async/new run can race it."""
    from . import inbound
    init_schema()
    with inbound.write() as conn:
        old = conn.execute('SELECT payload FROM conversation_run_completions WHERE user_id=? AND conversation_id=? AND run_id=?',
                           (uid,cid,rid)).fetchone()
        if old:
            return json.loads(old['payload'])
        owner = conn.execute('SELECT user_id FROM conversations WHERE id=?', (cid,)).fetchone()
        if owner is None or owner['user_id'] != uid:
            raise LookupError('completion source unavailable')
        if reason in ('cancelled','canceled','killed','stopped'):
            status = 'cancelled'
        elif reason in ('interrupted','stale'):
            status = 'interrupted'
        elif reason in ('error','failed','circuit_break','circuit_breaker','llm_error','exhausted','timeout'):
            status = 'failed'
        elif reason in ('done','completed','stop','stop_sequence','end_turn'):
            status = 'completed'
        else:
            status = 'unknown'
        ref = {'conversation_id':cid,'run_id':rid,'messages':versions(uid,cid,rid),
               'wait_revision':wait_revision,
               'status':status,'finished_at':datetime.now(timezone.utc).isoformat(),'agent_type':kind if kind in ('flops','grok') else 'flops'}
        conn.execute('INSERT INTO conversation_run_completions(user_id,conversation_id,run_id,payload,recipients) VALUES(?,?,?,?,?)',
                     (uid,cid,rid,json.dumps(ref),json.dumps(sorted(set(recipients or [])))))
        # Source terminal identity and every recipient's pending input commit
        # together. Source deletion after this transaction cannot lose the bell.
        for recipient in sorted(set(recipients or [])):
            if recipient == cid:
                continue
            try:
                inbound.accept_completion(uid, recipient, ref, connection=conn)
            except LookupError:
                continue
        return ref


def get(uid: str, cid: str, rid: str) -> dict[str, Any] | None:
    row = get_conn().execute('SELECT payload FROM conversation_run_completions WHERE user_id=? AND conversation_id=? AND run_id=?',
                            (uid,cid,rid)).fetchone()
    return json.loads(row['payload']) if row else None


def save_recommendation(uid: str, cid: str, rid: str, mid: str, version: int, encrypted: bool,
                        scope: dict[str, Any] | None, details: dict[str, Any], count: int,
                        options: str | None) -> bool:
    cur = get_conn().execute("""
        INSERT INTO conversation_reply_recommendations
        SELECT c.user_id, c.id, m.run_id, m.msg_id, ?, c.encrypted, ?, ?, ?, ?
          FROM conversations c JOIN messages m ON m.conversation_id=c.id AND m.user_id=c.user_id
          LEFT JOIN completion_message_versions v ON v.conversation_id=c.id AND v.msg_id=m.msg_id
         WHERE c.user_id=? AND c.id=? AND c.encrypted=? AND m.run_id=? AND m.msg_id=?
           AND m.role='assistant' AND m.is_canonical=1 AND COALESCE(v.version,0)=?
        ON CONFLICT(user_id,conversation_id,run_id) DO UPDATE SET
            details=excluded.details, option_count=excluded.option_count, options=excluded.options
        WHERE json_extract(conversation_reply_recommendations.details, '$.outcome') IN ('scheduled', 'publish_failed')
          AND conversation_reply_recommendations.message_id=excluded.message_id
          AND conversation_reply_recommendations.message_version=excluded.message_version
          AND conversation_reply_recommendations.agent_scope IS excluded.agent_scope
    """, (version, json.dumps(scope) if scope else None, json.dumps(details), count, options,
          uid, cid, encrypted, rid, mid, version))
    return cur.rowcount > 0


def publish_recommendation(uid: str, cid: str, rid: str, mid: str, version: int, encrypted: bool,
                           scope: dict[str, Any] | None, details: dict[str, Any], count: int,
                           options: str | None, *, verify: Callable[[], bool] | None = None) -> bool:
    """Commit durable published recommendation inside BEGIN IMMEDIATE before cache warm."""
    with transaction(immediate=True):
        if verify is not None and not verify():
            return False
        return save_recommendation(uid, cid, rid, mid, version, encrypted, scope, details, count, options)


def recommendation_rows(uid: str, cid: str, rid: str | None, after: str, limit: int,
                        *, include_options: bool) -> list[dict[str, Any]]:
    conn = get_conn()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_reply_recommendations'").fetchone() is None:
        return []
    options_column = "r.options" if include_options else "NULL"
    rows = conn.execute(f"""
        SELECT r.run_id, r.message_id, r.message_version, r.encrypted, r.agent_scope,
               r.details, r.option_count, {options_column} AS options
          FROM conversation_reply_recommendations r
          JOIN conversations c ON c.id=r.conversation_id AND c.user_id=r.user_id AND c.encrypted=r.encrypted
          JOIN messages m ON m.conversation_id=c.id AND m.user_id=c.user_id AND m.msg_id=r.message_id
             AND m.run_id=r.run_id AND m.role='assistant' AND m.is_canonical=1
          LEFT JOIN completion_message_versions v ON v.conversation_id=c.id AND v.msg_id=m.msg_id
         WHERE r.user_id=? AND r.conversation_id=? AND r.run_id>? AND (? IS NULL OR r.run_id=?)
           AND COALESCE(v.version,0)=r.message_version
         ORDER BY r.run_id LIMIT ?
    """, (uid, cid, after, rid, rid, limit))
    return [dict(row) for row in rows]


def recommendation_for_tail(
    uid: str, cid: str, rid: str, mid: str, version: int, encrypted: bool,
) -> dict[str, Any] | None:
    """Return the durable published persistent recommendation matching the current tail identity."""
    conn = get_conn()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_reply_recommendations'").fetchone() is None:
        return None
    row = conn.execute("""
        SELECT r.run_id, r.message_id, r.message_version, r.encrypted, r.agent_scope,
               r.details, r.option_count, r.options
          FROM conversation_reply_recommendations r
          JOIN conversations c ON c.id=r.conversation_id AND c.user_id=r.user_id AND c.encrypted=r.encrypted
          JOIN messages m ON m.conversation_id=c.id AND m.user_id=c.user_id AND m.msg_id=r.message_id
             AND m.run_id=r.run_id AND m.role='assistant' AND m.is_canonical=1
          LEFT JOIN completion_message_versions v ON v.conversation_id=c.id AND v.msg_id=m.msg_id
         WHERE r.user_id=? AND r.conversation_id=? AND r.run_id=? AND r.message_id=?
           AND r.message_version=? AND r.encrypted=? AND COALESCE(v.version,0)=r.message_version
           AND json_extract(r.details, '$.outcome')='ready'
           AND json_extract(r.details, '$.published')=1
           AND json_extract(r.details, '$.persistent')=1
           AND r.options IS NOT NULL
         LIMIT 1
    """, (uid, cid, rid, mid, version, encrypted)).fetchone()
    return dict(row) if row is not None else None


def route_pending(uid: str | None = None, cid: str | None = None, rid: str | None = None) -> list[tuple[str, str]]:
    """Retry fan-out after crash; each recipient's existing inbox owns deduplication."""
    from . import inbound
    init_schema()
    rows = get_conn().execute("""SELECT * FROM conversation_run_completions WHERE routed=0
        AND (? IS NULL OR user_id=?) AND (? IS NULL OR conversation_id=?) AND (? IS NULL OR run_id=?)""",
        (uid,uid,cid,cid,rid,rid)).fetchall()
    wakes: list[tuple[str, str]] = []
    for row in rows:
        for recipient in json.loads(row['recipients']):
            try:
                receipt = inbound.accept_completion(row['user_id'], recipient, json.loads(row['payload']))
            except LookupError:
                continue  # Deleted recipient; never recreate it.
            if receipt['state'] in ('pending', 'waiting_key'):
                wakes.append((row['user_id'], recipient))
        get_conn().execute('UPDATE conversation_run_completions SET routed=1 WHERE user_id=? AND conversation_id=? AND run_id=?',
                           (row['user_id'],row['conversation_id'],row['run_id']))
    return wakes
