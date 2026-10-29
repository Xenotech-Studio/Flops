"""Durable user-input inbox and scheduling outbox; SQLite is authoritative.

A lease is a recoverable claim, never a deletion. Delivery callbacks execute on
this transaction's connection and must not commit or write Redis. Notification
and cache refresh happen only after commit. Keys/plaintext are never retained
for encrypted conversations.
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Generator
import sqlite3

from infra.sqlite import get_conn

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_inbound (
    ordinal INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    client_msg_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    encrypted INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
      CHECK(state IN ('pending','waiting_key','processing','delivered','cancelled','completed','failed')),
    version INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until REAL,
    run_id TEXT,
    message_id TEXT,
    accepted_at REAL NOT NULL,
    delivered_at REAL,
    completed_at REAL,
    error TEXT,
    UNIQUE(user_id, conversation_id, client_msg_id)
);
CREATE INDEX IF NOT EXISTS inbound_ready
 ON conversation_inbound(state,lease_until,ordinal);
CREATE TABLE IF NOT EXISTS conversation_delivery_lease (
    user_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    version INTEGER NOT NULL,
    lease_until REAL NOT NULL,
    PRIMARY KEY(user_id,conversation_id)
);
"""


class Conflict(ValueError):
    """The same id was reused for a different message, or a claim is stale."""


def init_schema() -> None:
    get_conn().executescript(SCHEMA)


@contextmanager
def write() -> Generator[sqlite3.Connection]:
    init_schema()
    conn = get_conn()
    conn.execute('PRAGMA synchronous=FULL')
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise


def receipt(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in (
        'client_msg_id','conversation_id','state','message_id','run_id',
        'accepted_at','delivered_at','completed_at','error',
    )}


def accept(user_id: str, conversation_id: str, client_msg_id: str,
           payload: dict[str, Any], fingerprint: str, *, encrypted: bool) -> dict[str, Any]:
    if not client_msg_id or len(client_msg_id) > 128:
        raise ValueError('client_msg_id must contain 1..128 characters')
    if encrypted and (payload.get('content') is not None or not payload.get('content_ciphertext')):
        raise ValueError('encrypted input requires ciphertext, never plaintext')
    with write() as conn:
        owner = conn.execute('SELECT user_id,encrypted FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if owner is None or owner['user_id'] != user_id:
            raise LookupError('Conversation not found')
        if bool(owner['encrypted']) and not encrypted:
            raise ValueError('encrypted conversation requires encrypted input')
        old = conn.execute('SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?',
                           (user_id,conversation_id,client_msg_id)).fetchone()
        if old is not None:
            if old['fingerprint'] != fingerprint:
                raise Conflict('client_msg_id already belongs to a different message')
            return receipt(old)
        conn.execute('''INSERT INTO conversation_inbound
            (user_id,conversation_id,client_msg_id,payload,fingerprint,encrypted,accepted_at)
            VALUES (?,?,?,?,?,?,?)''',
            (user_id,conversation_id,client_msg_id,json.dumps(payload,ensure_ascii=False),fingerprint,int(encrypted),time.time()))
        row = conn.execute('SELECT * FROM conversation_inbound WHERE ordinal=last_insert_rowid()').fetchone()
        return receipt(row)


def get(user_id: str, conversation_id: str, client_msg_id: str) -> dict[str, Any] | None:
    row = get_conn().execute('SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?',
                            (user_id,conversation_id,client_msg_id)).fetchone()
    return receipt(row) if row is not None else None


def pending(user_id: str, conversation_id: str) -> list[dict[str, Any]]:
    init_schema()
    rows = get_conn().execute("""SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=?
        AND state IN ('pending','waiting_key','processing','delivered') ORDER BY ordinal""",(user_id,conversation_id)).fetchall()
    return [{**json.loads(r['payload']), **receipt(r), 'id':r['client_msg_id']} for r in rows]


def ready_conversations() -> list[tuple[str,str]]:
    recover_expired()
    return [(r[0],r[1]) for r in get_conn().execute("""SELECT DISTINCT user_id,conversation_id FROM conversation_inbound
        WHERE state IN ('pending','waiting_key','processing','delivered')""")]


def claim(user_id: str, conversation_id: str, *, owner: str | None = None,
          seconds: float = 120, now: float | None = None,
          client_msg_id: str | None = None,
          exclude: tuple[str, ...] = ()) -> dict[str, Any] | None:
    at = time.time() if now is None else now
    token = owner or uuid.uuid4().hex
    with write() as conn:
        lock = conn.execute('SELECT * FROM conversation_delivery_lease WHERE user_id=? AND conversation_id=?',
                            (user_id,conversation_id)).fetchone()
        reuse = lock is not None and lock['lease_until'] > at and lock['owner'] == token
        if lock is not None and lock['lease_until'] > at and not reuse:
            return None
        row = conn.execute("""SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=?
            AND state IN ('pending','waiting_key','processing','delivered') AND (? IS NULL OR client_msg_id=?)
            AND client_msg_id NOT IN (SELECT value FROM json_each(?)) ORDER BY ordinal LIMIT 1""",
            (user_id,conversation_id,client_msg_id,client_msg_id,json.dumps(exclude))).fetchone()
        if row is None:
            return None
        version = int(lock['version']) if reuse and lock is not None else (int(lock['version']) if lock is not None else 0) + 1
        conn.execute('''INSERT INTO conversation_delivery_lease VALUES (?,?,?,?,?)
            ON CONFLICT(user_id,conversation_id) DO UPDATE SET owner=excluded.owner,
            version=excluded.version,lease_until=excluded.lease_until''',
            (user_id,conversation_id,token,version,at+seconds))
        conn.execute('''UPDATE conversation_inbound SET lease_owner=?,version=?,lease_until=?,
            state=CASE WHEN delivered_at IS NULL THEN 'processing' ELSE 'delivered' END
            WHERE ordinal=?''',(token,version,at+seconds,row['ordinal']))
        return {**dict(row), 'lease_owner':token,'version':version,'lease_until':at+seconds,
                'payload':json.loads(row['payload'])}


def assert_claim(conn: sqlite3.Connection, item: dict[str, Any], *, now: float | None = None) -> None:
    at = time.time() if now is None else now
    row = conn.execute('''SELECT 1 FROM conversation_delivery_lease WHERE user_id=? AND conversation_id=?
        AND owner=? AND version=? AND lease_until>?''',
        (item['user_id'],item['conversation_id'],item['lease_owner'],item['version'],at)).fetchone()
    valid = conn.execute("""SELECT 1 FROM conversation_inbound WHERE ordinal=? AND lease_owner=? AND version=?
        AND state IN ('processing','delivered')""",(item['ordinal'],item['lease_owner'],item['version'])).fetchone()
    if row is None or valid is None:
        raise Conflict('delivery lease expired or superseded')


def renew(item: dict[str, Any], *, seconds: float = 120) -> None:
    with write() as conn:
        assert_claim(conn,item)
        until=time.time()+seconds
        conn.execute('UPDATE conversation_delivery_lease SET lease_until=? WHERE user_id=? AND conversation_id=?',
                     (until,item['user_id'],item['conversation_id']))
        conn.execute('UPDATE conversation_inbound SET lease_until=? WHERE user_id=? AND conversation_id=? AND lease_owner=? AND version=?',
                     (until,item['user_id'],item['conversation_id'],item['lease_owner'],item['version']))


def deliver(item: dict[str, Any], append: Callable[[sqlite3.Connection,str],None]) -> str:
    """Append messages and mark delivery in ONE transaction; callback failure rolls back both."""
    with write() as conn:
        assert_claim(conn,item)
        row=conn.execute('SELECT message_id FROM conversation_inbound WHERE ordinal=?',(item['ordinal'],)).fetchone()
        if row['message_id']:
            return str(row['message_id'])
        mid='in_'+uuid.uuid5(uuid.NAMESPACE_URL, item['user_id']+'\0'+item['conversation_id']+'\0'+item['client_msg_id']).hex
        append(conn,mid)
        conn.execute("UPDATE conversation_inbound SET state='delivered',message_id=?,delivered_at=? WHERE ordinal=?",
                     (mid,time.time(),item['ordinal']))
        return mid


def bind_run(item: dict[str, Any], run_id: str) -> None:
    with write() as conn:
        assert_claim(conn,item)
        conn.execute('UPDATE conversation_inbound SET run_id=? WHERE ordinal=?',(run_id,item['ordinal']))


def release(item: dict[str, Any], *, state: str = 'pending', error: str | None = None) -> None:
    if state not in ('pending','waiting_key','completed','failed'):
        raise ValueError('invalid release state')
    with write() as conn:
        assert_claim(conn,item)
        conn.execute('''UPDATE conversation_inbound SET state=CASE
            WHEN delivered_at IS NOT NULL AND ? IN ('pending','waiting_key') THEN 'delivered' ELSE ? END,
            lease_until=NULL,lease_owner=NULL,error=?,completed_at=? WHERE ordinal=?''',
            (state,state,error,time.time() if state in ('completed','failed') else None,item['ordinal']))
        # Preserve monotonic fencing version even after release.
        conn.execute('''UPDATE conversation_delivery_lease SET lease_until=0 WHERE user_id=? AND conversation_id=?
            AND NOT EXISTS (SELECT 1 FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND lease_owner=? AND version=? AND state IN ('processing','delivered'))''',
                     (item['user_id'],item['conversation_id'],item['user_id'],item['conversation_id'],item['lease_owner'],item['version']))


def cancel(user_id: str, conversation_id: str, client_msg_id: str) -> bool:
    with write() as conn:
        result=conn.execute("""UPDATE conversation_inbound SET state='cancelled',completed_at=?
            WHERE user_id=? AND conversation_id=? AND client_msg_id=? AND state IN ('pending','waiting_key')""",
            (time.time(),user_id,conversation_id,client_msg_id))
        return result.rowcount == 1


def request_injection(user_id: str, conversation_id: str, client_msg_id: str) -> bool:
    """Change delivery preference without transferring/removing the durable payload."""
    with write() as conn:
        row = conn.execute("SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=? AND state IN ('pending','waiting_key')",
                           (user_id,conversation_id,client_msg_id)).fetchone()
        if row is None:
            return False
        payload = json.loads(row['payload'])
        payload['arrival'] = 'injection'
        conn.execute('UPDATE conversation_inbound SET payload=? WHERE user_id=? AND conversation_id=? AND client_msg_id=?',
                     (json.dumps(payload,ensure_ascii=False),user_id,conversation_id,client_msg_id))
        return True


def injections(user_id: str, conversation_id: str) -> list[str]:
    return [r['id'] for r in pending(user_id,conversation_id)
            if r.get('arrival') == 'injection' and r['state'] in ('pending','waiting_key')]


def ready_to_claim(user_id: str, conversation_id: str) -> bool:
    init_schema()
    lock = get_conn().execute('SELECT lease_until FROM conversation_delivery_lease WHERE user_id=? AND conversation_id=?',
                              (user_id,conversation_id)).fetchone()
    return lock is None or lock['lease_until'] <= time.time()


def waiting_for_key(user_id: str, conversation_id: str, reason: str) -> None:
    with write() as conn:
        conn.execute("UPDATE conversation_inbound SET state='waiting_key',error=? WHERE user_id=? AND conversation_id=? AND state IN ('pending','waiting_key')",
                     (reason,user_id,conversation_id))


def inputs_for_run(user_id: str, conversation_id: str, run_id: str) -> list[str]:
    init_schema()
    return [str(row[0]) for row in get_conn().execute("SELECT client_msg_id FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND run_id=? AND state IN ('pending','waiting_key','processing','delivered') ORDER BY ordinal",
                                                    (user_id,conversation_id,run_id))]


def recover_expired(*, now: float | None = None, user_id: str | None = None,
                    conversation_id: str | None = None) -> int:
    """Return abandoned claims to durable scheduling, preserving payload and delivery.

    The same write lock fences the old owner before releasing its rows. A live
    conversation lease is never disturbed, even if an individual row is old.
    Optional scope supports a reviewed incident recovery without replaying input.
    """
    at = time.time() if now is None else now
    with write() as conn:
        rows = conn.execute("""SELECT DISTINCT i.user_id,i.conversation_id FROM conversation_inbound i
            LEFT JOIN conversation_delivery_lease l
              ON l.user_id=i.user_id AND l.conversation_id=i.conversation_id
            WHERE i.state IN ('processing','delivered') AND i.lease_owner IS NOT NULL
              AND (l.lease_until IS NULL OR l.lease_until<=?)
              AND (i.lease_until IS NULL OR i.lease_until<=?)
              AND (? IS NULL OR i.user_id=?) AND (? IS NULL OR i.conversation_id=?)""",
            (at,at,user_id,user_id,conversation_id,conversation_id)).fetchall()
        recovered = 0
        for row in rows:
            conn.execute("""UPDATE conversation_delivery_lease SET version=version+1,lease_until=0
                WHERE user_id=? AND conversation_id=?""", tuple(row))
            result = conn.execute("""UPDATE conversation_inbound
                SET state=CASE WHEN delivered_at IS NULL THEN 'pending' ELSE 'delivered' END,
                    lease_owner=NULL,lease_until=NULL,error='delivery lease expired; awaiting retry'
                WHERE user_id=? AND conversation_id=? AND state IN ('processing','delivered')
                  AND lease_owner IS NOT NULL""", tuple(row))
            recovered += result.rowcount
        return recovered
