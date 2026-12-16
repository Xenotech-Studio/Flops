"""Durable user-input inbox; SQLite is authoritative.

One job only: an input the client sent is never lost before it reaches history.
``accept`` commits before the client gets a receipt; ``deliver`` moves it into
history in the same transaction that marks it delivered. Nothing is reserved or
leased: a conversation has at most one active run, which is the only consumer,
and ``deliver`` re-checks the state inside its transaction. Once delivered, the
input is history; answering it (including after a hot-reload resume) belongs to
the run, not to this inbox.

Delivery callbacks execute on this transaction's connection and must not commit
or write Redis. Keys/plaintext are never retained for encrypted conversations.
Columns ``version/lease_owner/lease_until`` and the ``conversation_delivery_lease``
table belong to the retired lease protocol and are no longer read or written.
"""
from __future__ import annotations

import json
import hashlib
import logging
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Generator, cast
import sqlite3

from infra import sqlite as _sqlite_mod
from infra.sqlite import get_conn
from infra import redis_clients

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
CREATE INDEX IF NOT EXISTS idx_inbound_conv_state_ord
 ON conversation_inbound(user_id,conversation_id,state,ordinal);
CREATE INDEX IF NOT EXISTS idx_inbound_conv_id
 ON conversation_inbound(conversation_id);
CREATE TABLE IF NOT EXISTS conversation_delivery_lease (
    user_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    version INTEGER NOT NULL,
    lease_until REAL NOT NULL,
    PRIMARY KEY(user_id,conversation_id)
);
"""

_schema_ready: set[str] = set()
_schema_lock = threading.Lock()


class Conflict(ValueError):
    """The same id was reused for a different message, or a claim is stale."""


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


@contextmanager
def write() -> Generator[sqlite3.Connection]:
    init_schema()
    conn = get_conn()
    prev_row = conn.execute('PRAGMA synchronous').fetchone()
    prev_sync = int(prev_row[0]) if prev_row is not None else 1
    if prev_sync != 2:
        conn.execute('PRAGMA synchronous=FULL')
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise
    finally:
        if prev_sync != 2 and not conn.in_transaction:
            try:
                conn.execute(f'PRAGMA synchronous={prev_sync}')
            except Exception:
                pass


def receipt(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in (
        'client_msg_id','conversation_id','state','message_id','run_id',
        'accepted_at','delivered_at','completed_at','error',
    )}


def accept(user_id: str, conversation_id: str, client_msg_id: str,
           payload: dict[str, Any], fingerprint: str, *, encrypted: bool) -> dict[str, Any]:
    if '_completion_ref' in payload:
        raise ValueError('completion references require the internal admission API')
    return _accept(user_id, conversation_id, client_msg_id, payload, fingerprint, encrypted=encrypted)


def accept_completion(user_id: str, conversation_id: str, ref: dict[str, Any], *,
                      connection: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Internal metadata-only input; ordinary encrypted admission stays strict."""
    import hashlib
    from . import completions
    stored = completions.get(user_id, str(ref['conversation_id']), str(ref['run_id']))
    if stored != ref:
        raise ValueError('completion reference is not authoritative')
    identity = json.dumps([user_id, conversation_id, ref['conversation_id'], ref['run_id']])
    mid = 'completion_' + hashlib.sha256(identity.encode()).hexdigest()
    payload = {'_completion_ref': ref, 'arrival': 'injection'}
    return _accept(user_id, conversation_id, mid, payload, mid, encrypted=False, completion=True, connection=connection)


_FORBIDDEN_ID_CATEGORIES = frozenset(('Cc', 'Cf', 'Cs', 'Zl', 'Zp', 'Zs'))


def is_valid_client_msg_id(client_msg_id: str) -> bool:
    """Validate canonical client_msg_id for new writes/admissions.

    Rejects empty, overlong (>128), non-string, ASCII/Unicode whitespace, control,
    surrogate, and zero-width/format characters so lookup keys and persisted keys
    can never drift or alias each other.
    """
    if not client_msg_id or len(client_msg_id) > 128:
        return False
    for ch in client_msg_id:
        if ch.isspace() or unicodedata.category(ch) in _FORBIDDEN_ID_CATEGORIES:
            return False
    return True


def _accept(user_id: str, conversation_id: str, client_msg_id: str,
            payload: dict[str, Any], fingerprint: str, *, encrypted: bool,
            completion: bool = False, connection: sqlite3.Connection | None = None) -> dict[str, Any]:
    if not is_valid_client_msg_id(client_msg_id):
        raise ValueError('client_msg_id must contain 1..128 non-whitespace, non-control characters')
    if encrypted and (payload.get('content') is not None or not payload.get('content_ciphertext')):
        raise ValueError('encrypted input requires ciphertext, never plaintext')
    with (nullcontext(connection) if connection is not None else write()) as conn:
        owner = conn.execute('SELECT user_id,encrypted FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if owner is None or owner['user_id'] != user_id:
            raise LookupError('Conversation not found')
        if bool(owner['encrypted']) and not encrypted and not completion:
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


def get_record(user_id: str, conversation_id: str, client_msg_id: str) -> dict[str, Any] | None:
    """Return receipt, stored payload, fingerprint, and encryption flag for idempotent replay."""
    init_schema()
    row = get_conn().execute(
        'SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?',
        (user_id, conversation_id, client_msg_id),
    ).fetchone()
    if row is None:
        return None
    try:
        payload_obj: Any = json.loads(row['payload'])
    except Exception:
        payload_obj = {}
    return {
        'receipt': receipt(row),
        'payload': payload_obj if isinstance(payload_obj, dict) else {},
        'fingerprint': str(row['fingerprint']),
        'encrypted': bool(row['encrypted']),
    }


def pending(user_id: str, conversation_id: str) -> list[dict[str, Any]]:
    init_schema()
    rows = get_conn().execute("""SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=?
        AND state IN ('pending','waiting_key') ORDER BY ordinal""",(user_id,conversation_id)).fetchall()
    return [{**json.loads(r['payload']), **receipt(r), 'id':r['client_msg_id']} for r in rows]


def pending_counts(user_id: str, conversation_id: str) -> dict[str, int]:
    """Read only state counts, without loading ciphertext, bodies or key errors."""
    try:
        rows = get_conn().execute(
            """SELECT state, COUNT(*) AS count FROM conversation_inbound
            WHERE user_id=? AND conversation_id=? AND state IN ('pending','waiting_key')
            GROUP BY state""", (user_id, conversation_id))
        return {row['state']: row['count'] for row in rows}
    except sqlite3.OperationalError as exc:
        # Fresh databases have no pending rows until the first inbound write initializes the table.
        if str(exc) == 'no such table: conversation_inbound':
            return {}
        raise



def delivered_for_run(user_id: str, conversation_id: str, run_id: str) -> dict[str, Any] | None:
    """Last input actually admitted by this run, excluding rewound/orphan history.

    Ordering follows delivery/history, not acceptance: an explicit injection may
    overtake queued inputs. The payload remains the accepted, immutable snapshot.
    """
    init_schema()
    row = get_conn().execute("""SELECT i.* FROM conversation_inbound i
        JOIN messages m ON m.msg_id=i.message_id AND m.conversation_id=i.conversation_id
            AND m.user_id=i.user_id AND m.is_canonical=1
        WHERE i.user_id=? AND i.conversation_id=? AND i.run_id=? AND i.delivered_at IS NOT NULL
        ORDER BY m.msg_index DESC LIMIT 1""", (user_id, conversation_id, run_id)).fetchone()
    return {**dict(row), 'payload': json.loads(row['payload'])} if row is not None else None


def ready_conversations() -> list[tuple[str,str]]:
    """Conversations with input that can be delivered now (waiting_key needs a client wakeup)."""
    init_schema()
    return [(r[0],r[1]) for r in get_conn().execute("""SELECT DISTINCT user_id,conversation_id
        FROM conversation_inbound WHERE state='pending'""")]


def next_input(user_id: str, conversation_id: str, *, client_msg_id: str | None = None,
               exclude: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Oldest undelivered input (or the named one). Reading it reserves nothing:
    the conversation's single active run is the only consumer, and :func:`deliver`
    re-checks the state inside its transaction."""
    init_schema()
    row = get_conn().execute("""SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=?
        AND state IN ('pending','waiting_key') AND (? IS NULL OR client_msg_id=?)
        AND client_msg_id NOT IN (SELECT value FROM json_each(?)) ORDER BY ordinal LIMIT 1""",
        (user_id,conversation_id,client_msg_id,client_msg_id,json.dumps(exclude))).fetchone()
    if row is None:
        return None
    return {**dict(row), 'payload': json.loads(row['payload'])}


def deliver(item: dict[str, Any], append: Callable[[sqlite3.Connection,str],None], *,
            run_id: str | None = None, expected_arrival: str | None = None) -> str | None:
    """Append to history and mark delivered in ONE transaction.

    Returns the history message id, or None when the input was already delivered,
    cancelled, or recalled to another arrival mode (nothing is appended). Callback
    failure rolls back both. After this commit the input is part of history;
    answering it is the run's job (and hot-reload resume's), not the inbox's.
    """
    with write() as conn:
        row=conn.execute('SELECT state, payload FROM conversation_inbound WHERE ordinal=?',(item['ordinal'],)).fetchone()
        if row is None or row['state'] not in ('pending','waiting_key'):
            return None
        if expected_arrival is not None:
            try:
                current_payload_obj: Any = json.loads(row['payload'])
            except Exception:
                return None
            if not isinstance(current_payload_obj, dict) or cast(dict[str, Any], current_payload_obj).get('arrival') != expected_arrival:
                return None
        mid='in_'+uuid.uuid5(uuid.NAMESPACE_URL, item['user_id']+'\0'+item['conversation_id']+'\0'+item['client_msg_id']).hex
        append(conn,mid)
        conn.execute("""UPDATE conversation_inbound SET state='delivered',message_id=?,delivered_at=?,
            run_id=?,error=NULL WHERE ordinal=?""",(mid,time.time(),run_id,item['ordinal']))
        return mid


def mark_waiting_key(item: dict[str, Any], error: str) -> None:
    """The run's key cannot read this input; keep it (ciphertext intact) for a keyed wakeup."""
    with write() as conn:
        conn.execute("""UPDATE conversation_inbound SET state='waiting_key',error=?
            WHERE ordinal=? AND state IN ('pending','waiting_key')""",(error,item['ordinal']))


def waiting_for_key(user_id: str, conversation_id: str, reason: str) -> None:
    with write() as conn:
        conn.execute("UPDATE conversation_inbound SET state='waiting_key',error=? WHERE user_id=? AND conversation_id=? AND state IN ('pending','waiting_key')",
                     (reason,user_id,conversation_id))


def normalize_legacy_states() -> int:
    """One-time upgrade from the lease protocol (idempotent; run at startup).

    ``processing`` never reached history -> back to ``pending``. ``delivered`` is
    already in history and final. Lease columns/table are left unused (additive
    schema, rollback-safe)."""
    with write() as conn:
        result = conn.execute("""UPDATE conversation_inbound SET state='pending',lease_owner=NULL,
            lease_until=NULL,version=0 WHERE state='processing' AND delivered_at IS NULL""")
        conn.execute("""UPDATE conversation_inbound SET lease_owner=NULL,lease_until=NULL
            WHERE lease_owner IS NOT NULL""")
        return result.rowcount


def cancel(user_id: str, conversation_id: str, client_msg_id: str, *, clear_payload: bool = False) -> bool:
    with write() as conn:
        if clear_payload:
            result=conn.execute("""UPDATE conversation_inbound SET state='cancelled',payload='{}',completed_at=?
                WHERE user_id=? AND conversation_id=? AND client_msg_id=? AND state IN ('pending','waiting_key')""",
                (time.time(),user_id,conversation_id,client_msg_id))
        else:
            result=conn.execute("""UPDATE conversation_inbound SET state='cancelled',completed_at=?
                WHERE user_id=? AND conversation_id=? AND client_msg_id=? AND state IN ('pending','waiting_key')""",
                (time.time(),user_id,conversation_id,client_msg_id))
        return result.rowcount == 1


class InjectionForbidden(Exception):
    """Raised when a queued item (e.g. direct subagent slash command) cannot be mid-run injected."""


def is_direct_subagent_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    meta = cast(dict[str, Any], payload).get("metadata")
    if not isinstance(meta, dict):
        return False
    m = cast(dict[str, Any], meta)
    return bool(
        m.get("direct_subagent_kind") == "direct_subagent_slash"
        or "direct_subagent" in m
        or "direct_subagent_ciphertext" in m
    )


_is_direct_subagent_payload = is_direct_subagent_payload


def request_injection(user_id: str, conversation_id: str, client_msg_id: str) -> bool:
    """Change delivery preference without transferring/removing the durable payload."""
    with write() as conn:
        row = conn.execute("SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=? AND state IN ('pending','waiting_key')",
                           (user_id,conversation_id,client_msg_id)).fetchone()
        if row is None:
            return False
        payload = json.loads(row['payload'])
        if _is_direct_subagent_payload(payload):
            raise InjectionForbidden("直调 Coding Agent 指令不支持穿插到运行中的主模型对话，将等待本轮结束后自动直调执行。")
        payload['arrival'] = 'injection'
        conn.execute('UPDATE conversation_inbound SET payload=? WHERE user_id=? AND conversation_id=? AND client_msg_id=?',
                     (json.dumps(payload,ensure_ascii=False),user_id,conversation_id,client_msg_id))
    notify_injection(user_id, conversation_id)
    return True


def recall_injection(user_id: str, conversation_id: str, client_msg_id: str) -> dict[str, Any]:
    """Atomically recall an undelivered injection back to pending (arrival='trigger').

    Serialized against ``deliver(..., expected_arrival='injection')`` via SQLite
    ``BEGIN IMMEDIATE``. Preserves the exact durable payload (plaintext or
    ciphertext, attachments, refs, metadata) without creating duplicate rows.
    """
    with write() as conn:
        owner = conn.execute('SELECT user_id FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if owner is None or owner['user_id'] != user_id:
            return {
                'status': 404,
                'ok': False,
                'recalled': False,
                'already_pending': False,
                'reason': 'conversation_not_found',
                'detail': 'Conversation not found',
                'receipt': None,
                'item': None,
            }
        row = conn.execute(
            'SELECT * FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?',
            (user_id, conversation_id, client_msg_id),
        ).fetchone()
        if row is None:
            return {
                'status': 404,
                'ok': False,
                'recalled': False,
                'already_pending': False,
                'reason': 'not_found',
                'detail': '消息不存在',
                'receipt': None,
                'item': None,
            }
        rec = receipt(row)
        state = str(row['state'])
        if state not in ('pending', 'waiting_key'):
            consumed = state in ('delivered', 'completed')
            return {
                'status': 409,
                'ok': False,
                'recalled': False,
                'already_pending': False,
                'reason': 'already_consumed' if consumed else state,
                'detail': '消息已被助手接收，无法收回待发' if consumed else '消息状态已变更，无法收回待发',
                'receipt': rec,
                'item': None,
            }
        payload_obj: Any = json.loads(row['payload'])
        if not isinstance(payload_obj, dict):
            return {
                'status': 409,
                'ok': False,
                'recalled': False,
                'already_pending': False,
                'reason': 'invalid_payload',
                'detail': '消息载荷异常，无法收回待发',
                'receipt': rec,
                'item': None,
            }
        payload = cast(dict[str, Any], payload_obj)
        if '_completion_ref' in payload:
            return {
                'status': 409,
                'ok': False,
                'recalled': False,
                'already_pending': False,
                'reason': 'not_recallable',
                'detail': '系统通知消息不可收回待发',
                'receipt': rec,
                'item': None,
            }
        public_payload = {k: v for k, v in payload.items() if k != '_expected_agent_binding'}
        if payload.get('arrival') != 'injection':
            return {
                'status': 200,
                'ok': True,
                'recalled': False,
                'already_pending': True,
                'reason': 'already_pending',
                'detail': None,
                'receipt': rec,
                'item': {**public_payload, **rec, 'id': row['client_msg_id']},
            }
        payload['arrival'] = 'trigger'
        result = conn.execute(
            """UPDATE conversation_inbound SET payload=?
               WHERE ordinal=? AND state IN ('pending','waiting_key')""",
            (json.dumps(payload, ensure_ascii=False), row['ordinal']),
        )
        if result.rowcount != 1:
            return {
                'status': 409,
                'ok': False,
                'recalled': False,
                'already_pending': False,
                'reason': 'already_consumed',
                'detail': '消息已被助手接收，无法收回待发',
                'receipt': rec,
                'item': None,
            }
        public_payload['arrival'] = 'trigger'
        return {
            'status': 200,
            'ok': True,
            'recalled': True,
            'already_pending': False,
            'reason': None,
            'detail': None,
            'receipt': rec,
            'item': {**public_payload, **rec, 'id': row['client_msg_id']},
        }


def injection_channel(user_id: str, conversation_id: str) -> str:
    """Identity-scoped wakeup address; no message or credential is published."""
    identity = json.dumps([user_id, conversation_id], ensure_ascii=False).encode()
    return "inbound:steer:" + hashlib.sha256(identity).hexdigest()


def notify_injection(user_id: str, conversation_id: str) -> None:
    # Only a hint, emitted AFTER the SQLite transaction commits. Durable rows
    # remain authoritative across a lost notification, reload or disconnect.
    r = cast(Any, redis_clients.redis_client_user)
    if r is not None:
        try:
            r.publish(injection_channel(user_id, conversation_id), "1")
        except Exception as exc:
            logging.getLogger(__name__).warning("steer wakeup unavailable: %s", type(exc).__name__)


def injections(user_id: str, conversation_id: str) -> list[str]:
    return [r['id'] for r in pending(user_id,conversation_id)
            if r.get('arrival') == 'injection' and r['state'] in ('pending','waiting_key')]

