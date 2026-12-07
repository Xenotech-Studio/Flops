"""SQLite truth for external waits and their delivery outbox.

Every state transition that the conversation must hear about inserts its
outbox row in the SAME ``BEGIN IMMEDIATE`` transaction (``synchronous=FULL``),
so an HTTP 2xx is only ever returned after both are durable. The Redis
``pending_task_events`` queue is a delivery cache fed from this outbox; losing
it (restart, flush) is recovered by replaying ``queued`` rows whose stable
message id is not yet in history.

Credentials are stored only as SHA-256 digests. Untrusted site text lives in
the outbox payload until the receipt reaches history, then it is scrubbed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Generator, List, Optional, Tuple

from infra.sqlite import get_conn

from . import hpke

TERMINAL_STATES: Tuple[str, ...] = ("succeeded", "failed", "cancelled", "revoked", "expired", "timed_out")
SITE_OUTCOMES: Tuple[str, ...] = ("succeeded", "failed", "cancelled")
# Only business outcomes reported by the site may wake the agent at termination.
WAKE_STATES = frozenset(SITE_OUTCOMES)
PLAIN_NOTIFICATION = 1
SEALED_NOTIFICATION = 2
AGENT_SEALED_NOTIFICATION = 3
NotificationProbe = Callable[[str, str], Optional[bool | str]]
NotificationBindingProbe = Callable[[str, str], Optional[Tuple[str, str, str]]]

_SCHEMA: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS external_wait (
        id                     TEXT PRIMARY KEY,
        user_id                TEXT NOT NULL,
        conversation_id        TEXT NOT NULL,
        mode                   TEXT NOT NULL CHECK(mode IN ('backend','frontend')),
        origin                 TEXT NOT NULL,
        request_id             TEXT NOT NULL,
        request_fingerprint    TEXT NOT NULL,
        title                  TEXT NOT NULL,
        description            TEXT NOT NULL DEFAULT '',
        encrypted              INTEGER NOT NULL,
        state                  TEXT NOT NULL CHECK(state IN
            ('authorized','active','succeeded','failed','cancelled','revoked','expired','timed_out','void')),
        claim_hash             TEXT UNIQUE,
        claim_expires_at       REAL,
        token_hash             TEXT UNIQUE,
        registration_proof_hash TEXT,
        lease_seconds          INTEGER NOT NULL,
        max_duration_seconds   INTEGER NOT NULL,
        lease_expires_at       REAL,
        max_deadline           REAL,
        last_heartbeat_at      REAL,
        progress_json          TEXT,
        completion_id          TEXT,
        completion_fingerprint TEXT,
        result_body            TEXT,
        created_at             REAL NOT NULL,
        registered_at          REAL,
        ended_at               REAL,
        UNIQUE(user_id, origin, request_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_wait_due ON external_wait(state, lease_expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_external_wait_conv ON external_wait(user_id, conversation_id, state)",
    """
    CREATE TABLE IF NOT EXISTS external_wait_outbox (
        event_id        TEXT PRIMARY KEY,
        wait_id         TEXT NOT NULL REFERENCES external_wait(id) ON DELETE CASCADE,
        user_id         TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        wake            INTEGER NOT NULL,
        payload         TEXT NOT NULL,
        state           TEXT NOT NULL DEFAULT 'pending'
            CHECK(state IN ('pending','queued','delivered','dropped')),
        attempts        INTEGER NOT NULL DEFAULT 0,
        last_wake_at    REAL,
        created_at      REAL NOT NULL,
        queued_at       REAL,
        delivered_at    REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_external_wait_outbox_state ON external_wait_outbox(state, created_at)",
    """
    CREATE TABLE IF NOT EXISTS external_wait_protected_result (
        event_id TEXT PRIMARY KEY REFERENCES external_wait_outbox(event_id) ON DELETE CASCADE,
        retry_at REAL NOT NULL,
        ciphertext TEXT
    )
    """,
    # Server liveness clock: lease recovery credits only real downtime, once.
    """
    CREATE TABLE IF NOT EXISTS external_wait_clock (
        name  TEXT PRIMARY KEY,
        value REAL NOT NULL
    )
    """,
)
_ADDED_COLUMNS: Dict[str, Dict[str, str]] = {
    "external_wait": {"registration_proof_hash": "TEXT", "notification_allowed": "INTEGER DEFAULT 0",
                      "registration_notification": "TEXT", "notification_agent_id": "TEXT",
                      "client_finish": "INTEGER NOT NULL DEFAULT 0",
                      "notification_revoked": "INTEGER NOT NULL DEFAULT 0", "notification_binding_revision": "TEXT",
                      "completion_pubkey": "TEXT", "completion_key_ciphertext": "TEXT"},
    "external_wait_outbox": {"last_wake_at": "REAL"},
    "external_wait_protected_result": {"standard_run_id": "TEXT"},
}

_schema_ready: set[str] = set()
_schema_lock = threading.Lock()


class WaitError(Exception):
    """A request the state machine refuses; ``status`` maps to HTTP."""

    def __init__(self, status: int, code: str, **extra: Any) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra: Dict[str, Any] = dict(extra)


def init_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    target = conn or get_conn()
    for stmt in _SCHEMA:
        target.execute(stmt)
    for table, columns in _ADDED_COLUMNS.items():  # additive, rollback-safe
        existing = {str(r["name"]) for r in target.execute(f"PRAGMA table_info({table})")}
        for col, decl in columns.items():
            if col not in existing:
                target.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def _ensure_schema() -> None:
    from infra.sqlite import DB_PATH
    key = str(DB_PATH)
    if key in _schema_ready:
        return
    with _schema_lock:
        init_schema()
        _schema_ready.add(key)


@contextmanager
def _write() -> Generator[sqlite3.Connection, None, None]:
    """Durable write: the caller's 2xx happens only after this commits."""
    _ensure_schema()
    conn = get_conn()
    prev_row = conn.execute("PRAGMA synchronous").fetchone()
    prev_sync = int(prev_row[0]) if prev_row is not None else 1
    if prev_sync != 2:
        conn.execute("PRAGMA synchronous=FULL")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        if prev_sync != 2 and not conn.in_transaction:
            try:
                conn.execute(f"PRAGMA synchronous={prev_sync}")
            except Exception:
                pass


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _iso(ts: Optional[float]) -> str:
    if not ts:
        return ""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()


def _row(conn: sqlite3.Connection, wait_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM external_wait WHERE id=?", (wait_id,)).fetchone()


def public_view(row: sqlite3.Row) -> Dict[str, Any]:
    """What an external site may see about its own wait (no conversation, no user)."""
    return {
        "wait_id": row["id"],
        "state": row["state"],
        "lease_seconds": int(row["lease_seconds"]),
        "lease_expires_at": _iso(row["lease_expires_at"]) if row["state"] == "active" else "",
        "max_deadline": _iso(row["max_deadline"]),
        **({"finish_requested": row["client_finish"] == 2} if row["client_finish"] else {}),
    }


def owner_view(row: sqlite3.Row) -> Dict[str, Any]:
    """What the authenticated Flops user sees (list / revoke)."""
    return {
        **public_view(row),
        "conversation_id": row["conversation_id"],
        "mode": row["mode"],
        "origin": row["origin"],
        "title": row["title"],
        "created_at": _iso(row["created_at"]),
        "registered_at": _iso(row["registered_at"]),
        "ended_at": _iso(row["ended_at"]),
        "claim_expires_at": _iso(row["claim_expires_at"]) if row["state"] == "authorized" else "",
    }


# ── events ──────────────────────────────────────────────────────────────────

def event_id_for(wait_id: str, phase: str) -> str:
    return f"xwait:{wait_id}:{phase}"


def _base_event(row: sqlite3.Row, phase: str, now: float) -> Dict[str, Any]:
    eid = event_id_for(row["id"], phase)
    return {
        "kind": "external_wait",
        "phase": phase,
        "notification_id": eid,
        "task_id": row["id"],
        "wait_id": row["id"],
        "mode": row["mode"],
        "origin": row["origin"],
        "encrypted": bool(row["encrypted"]),
        "observed_at": _iso(now),
    }


def _set_sealed_notification(payload: Dict[str, Any], row: sqlite3.Row, ciphertext: str, binding_id: str) -> None:
    if row["notification_agent_id"]:
        payload["notification_agent_id"] = row["notification_agent_id"]
        payload["notification_agent_ciphertext"] = ciphertext
    else:
        payload["notification_ciphertext"] = ciphertext
    payload["notification_conversation_id"] = str(row["conversation_id"])
    payload["notification_binding_id"] = binding_id


def _insert_event(conn: sqlite3.Connection, row: sqlite3.Row, payload: Dict[str, Any], *, wake: bool,
                  now: float) -> str:
    eid = str(payload["notification_id"])
    payload["wake"] = bool(wake)
    conn.execute(
        """INSERT INTO external_wait_outbox(event_id,wait_id,user_id,conversation_id,wake,payload,created_at)
           VALUES(?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING""",
        (eid, row["id"], row["user_id"], row["conversation_id"], int(wake),
         json.dumps(payload, ensure_ascii=False), now),
    )
    if payload.get("notification_agent_ciphertext") or (
        payload.get("notification_agent_id") and payload.get("notification_sealed")
    ):
        queue_protected_receipt(conn, eid)
    return eid


def _terminate(conn: sqlite3.Connection, row: sqlite3.Row, state: str, now: float,
               extra: Optional[Dict[str, Any]] = None) -> str:
    """active → terminal + terminal outbox row, inside the caller's transaction."""
    changed = conn.execute(
        """UPDATE external_wait SET state=?, ended_at=?,
             title=CASE WHEN encrypted=1 THEN '' ELSE title END,
             progress_json=CASE WHEN encrypted=1 THEN NULL ELSE progress_json END,
             completion_pubkey=NULL, completion_key_ciphertext=NULL
           WHERE id=? AND state='active'""",
        (state, now, row["id"]),
    ).rowcount
    if changed != 1:
        raise WaitError(409, "state_changed")
    payload = _base_event(row, "terminal", now)
    payload.update({"state": state, "status": state})
    payload.update(extra or {})
    wake = state in WAKE_STATES
    return _insert_event(conn, row, payload, wake=wake, now=now)


def _settle_due(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> Tuple[sqlite3.Row, List[str]]:
    """Lazily apply an overdue deadline before serving a request on this wait."""
    events: List[str] = []
    if row["state"] == "active":
        if row["max_deadline"] is not None and now >= float(row["max_deadline"]):
            events.append(_terminate(conn, row, "timed_out", now))
        elif row["lease_expires_at"] is not None and now >= float(row["lease_expires_at"]):
            events.append(_terminate(conn, row, "expired", now))
    elif row["state"] == "authorized" and row["claim_expires_at"] is not None and now >= float(row["claim_expires_at"]):
        conn.execute(
            """UPDATE external_wait SET state='void', ended_at=?, claim_hash=NULL,
                 registration_notification=NULL, completion_pubkey=NULL, completion_key_ciphertext=NULL
               WHERE id=? AND state='authorized'""",
            (now, row["id"]),
        )
    if events or row["state"] in ("active", "authorized"):
        fresh = _row(conn, row["id"])
        assert fresh is not None
        row = fresh
    return row, events


def settle(wait_id: str, now: float) -> List[str]:
    """Commit any overdue deadline of one wait on its own, so that a refusal
    raised later (which rolls back its transaction) cannot undo it."""
    with _write() as conn:
        row = _row(conn, wait_id)
        if row is None:
            return []
        _, events = _settle_due(conn, row, now)
        return events


def wait_id_for_claim(claim_hash: str) -> Optional[str]:
    _ensure_schema()
    row = get_conn().execute("SELECT id FROM external_wait WHERE claim_hash=?", (claim_hash,)).fetchone()
    return str(row["id"]) if row is not None else None


def wait_id_for_request(user_id: str, origin: str, request_id: str) -> Optional[str]:
    _ensure_schema()
    row = get_conn().execute("SELECT id FROM external_wait WHERE user_id=? AND origin=? AND request_id=?",
                             (user_id, origin, request_id)).fetchone()
    return str(row["id"]) if row is not None else None


# ── authorization (Flops-authenticated, called by the trusted CoBrowser bridge) ──

def authorize(*, user_id: str, conversation_id: str, mode: str, origin: str, request_id: str,
              encrypted: bool, lease_seconds: int, max_duration_seconds: int,
              claim_hash: Optional[str], claim_expires_at: Optional[float], max_active_per_conversation: int,
              max_active_per_user: int, now: float,
              notification: Optional[Dict[str, str]] = None,
              notification_encrypted: bool = False, notification_ciphertext: Optional[str] = None,
              notification_agent_id: Optional[str] = None,
              notification_binding_revision: Optional[Tuple[str, str, str]] = None,
              completion_pubkey: Optional[str] = None,
              completion_key_ciphertext: Optional[str] = None,
              probe: Optional[NotificationProbe] = None) -> Tuple[Dict[str, Any], bool, List[str]]:
    """Activate frontend waits atomically; issue an unclaimed code for backend waits."""
    fingerprint_parts: List[Any] = [conversation_id, mode, lease_seconds, max_duration_seconds]
    if notification is not None:
        fingerprint_parts.append(notification)
    if notification_encrypted:
        fingerprint_parts.extend(["sealed", notification_ciphertext])
    if notification_agent_id is not None:
        fingerprint_parts.extend(["agent-sealed", notification_agent_id, notification_ciphertext])
    if completion_pubkey is not None or completion_key_ciphertext is not None:
        fingerprint_parts.extend(["completion-seal", completion_pubkey, completion_key_ciphertext])
    fingerprint = digest(json.dumps(fingerprint_parts, ensure_ascii=False, sort_keys=True))
    with _write() as conn:
        old = conn.execute("SELECT * FROM external_wait WHERE user_id=? AND origin=? AND request_id=?",
                           (user_id, origin, request_id)).fetchone()
        if old is not None:
            old, _ = _settle_due(conn, old, now)
            if (mode == "frontend" and old["mode"] == "frontend" and old["state"] == "void"
                    and old["conversation_id"] == conversation_id):
                raise WaitError(409, "request_already_used", state="void")
            if old["request_fingerprint"] != fingerprint:
                raise WaitError(409, "request_conflict")
            if mode == "frontend" and old["state"] == "active":
                return owner_view(old), True, []
            if old["state"] != "authorized":
                raise WaitError(409, "request_already_used", state=old["state"])
            conn.execute("UPDATE external_wait SET claim_hash=?, claim_expires_at=? WHERE id=? AND state='authorized'",
                         (claim_hash, claim_expires_at, old["id"]))
            fresh = _row(conn, old["id"])
            assert fresh is not None
            return owner_view(fresh), True, []
        busy = conn.execute(
            """SELECT
                 SUM(CASE WHEN conversation_id=? THEN 1 ELSE 0 END) AS conv,
                 COUNT(*) AS total
               FROM external_wait WHERE user_id=? AND state IN ('authorized','active')
                 AND NOT (state='authorized' AND claim_expires_at<=?)""",
            (conversation_id, user_id, now),
        ).fetchone()
        if int(busy["conv"] or 0) >= max_active_per_conversation or int(busy["total"] or 0) >= max_active_per_user:
            raise WaitError(429, "quota")
        custom = notification is not None or notification_encrypted or notification_agent_id is not None
        protection = probe(user_id, conversation_id) if probe and custom else None
        notification_kind = 0
        registration_notice = None
        if notification_agent_id and protection == notification_agent_id:
            notification_kind = AGENT_SEALED_NOTIFICATION
            registration_notice = notification_ciphertext
        elif notification_encrypted and encrypted and protection is True:
            notification_kind = SEALED_NOTIFICATION
            registration_notice = notification_ciphertext
        elif notification is not None and not encrypted and protection is False:
            notification_kind = PLAIN_NOTIFICATION
            registration_notice = json.dumps(notification, ensure_ascii=False) if notification else None
        wait_id = "xw_" + uuid.uuid4().hex
        agent_bound = notification_kind == AGENT_SEALED_NOTIFICATION
        keep_completion_seal = (
            mode == "backend"
            and notification_kind in (SEALED_NOTIFICATION, AGENT_SEALED_NOTIFICATION)
            and bool(completion_pubkey) and bool(completion_key_ciphertext)
        )
        conn.execute(
            """INSERT INTO external_wait(id,user_id,conversation_id,mode,origin,request_id,request_fingerprint,
                 title,description,encrypted,state,claim_hash,claim_expires_at,lease_seconds,max_duration_seconds,
                 created_at,notification_allowed,registration_notification,notification_agent_id,
                 notification_binding_revision,completion_pubkey,completion_key_ciphertext)
               VALUES(?,?,?,?,?,?,?,?,?,?,'authorized',?,?,?,?,?,?,?,?,?,?,?)""",
            (wait_id, user_id, conversation_id, mode, origin, request_id, fingerprint, "", "",
             int(encrypted or agent_bound), claim_hash, claim_expires_at, lease_seconds, max_duration_seconds,
             now, notification_kind, registration_notice, notification_agent_id if agent_bound else None,
             json.dumps(notification_binding_revision) if (agent_bound and notification_binding_revision
                 and notification_binding_revision[0] == notification_agent_id) else None,
             completion_pubkey if keep_completion_seal else None,
             completion_key_ciphertext if keep_completion_seal else None),
        )
        row = _row(conn, wait_id)
        assert row is not None
        if mode == "frontend":
            row, event = _activate(conn, row, now)
            return owner_view(row), False, [event]
        return owner_view(row), False, []


# ── external, single-wait credential ─────────────────────────────────────────

def _binding_matches(row: sqlite3.Row, binding_probe: Optional[NotificationBindingProbe]) -> bool:
    stored = row["notification_binding_revision"]
    if not stored:
        return True
    if binding_probe is None:
        return False
    current = binding_probe(row["user_id"], row["conversation_id"])
    return current is not None and list(current) == json.loads(stored)


def _notification_seal_view(row: sqlite3.Row) -> Optional[Dict[str, Any]]:
    if (row["mode"] != "backend"
            or row["notification_allowed"] not in (SEALED_NOTIFICATION, AGENT_SEALED_NOTIFICATION)
            or row["notification_revoked"]
            or not row["completion_pubkey"]
            or not row["completion_key_ciphertext"]):
        return None
    return {
        "v": hpke.HPKE_VERSION,
        "alg": hpke.HPKE_ALG,
        "pubkey": str(row["completion_pubkey"]),
        "wait_id": str(row["id"]),
        "phase": "terminal",
        "origin": str(row["origin"]),
    }


def _activate(conn: sqlite3.Connection, row: sqlite3.Row, now: float, *,
              token_hash: Optional[str] = None, proof_hash: Optional[str] = None,
              allow_notification: bool = True) -> Tuple[sqlite3.Row, str]:
    lease = int(row["lease_seconds"])
    deadline = now + int(row["max_duration_seconds"])
    conn.execute(
        """UPDATE external_wait SET state='active', token_hash=?, registration_proof_hash=?, registered_at=?,
             last_heartbeat_at=?, lease_expires_at=?, max_deadline=?, registration_notification=NULL,
             notification_allowed=CASE WHEN ? THEN notification_allowed ELSE 0 END,
             completion_pubkey=CASE WHEN ? THEN completion_pubkey ELSE NULL END,
             completion_key_ciphertext=CASE WHEN ? THEN completion_key_ciphertext ELSE NULL END
           WHERE id=?""",
        (token_hash, proof_hash, now, now, min(now + lease, deadline), deadline,
         int(allow_notification), int(allow_notification), int(allow_notification), row["id"]),
    )
    fresh = _row(conn, row["id"])
    assert fresh is not None
    payload = _base_event(fresh, "registered", now)
    payload.update({
        "state": "active", "status": "running",
        "lease_seconds": lease, "max_deadline": _iso(deadline),
    })
    if allow_notification and row["registration_notification"]:
        if row["notification_allowed"] in (SEALED_NOTIFICATION, AGENT_SEALED_NOTIFICATION):
            _set_sealed_notification(payload, row, str(row["registration_notification"]), str(row["request_id"]))
        elif row["notification_allowed"] == PLAIN_NOTIFICATION:
            payload["notification"] = json.loads(row["registration_notification"])
    return fresh, _insert_event(conn, fresh, payload, wake=True, now=now)


def register(*, claim_hash: str, proof_hash: str, token_hash: str, now: float,
             client_finish: bool = False, probe: Optional[NotificationProbe] = None,
             binding_probe: Optional[NotificationBindingProbe] = None
             ) -> Tuple[Dict[str, Any], List[str], bool]:
    """Exchange a claim code + the backend's registration secret for the wait token.

    The first exchange binds the wait to ``proof_hash`` (digest of a secret the
    website backend generated and keeps), activates it and writes the one
    registered receipt. A lost-response retry must present the same claim code
    AND the same secret before the claim expires: it changes nothing and the
    caller re-derives the very same token (``idempotent=True``). The claim code
    alone can never reopen the claim or retrieve/rotate the token.
    """
    with _write() as conn:
        row = conn.execute("SELECT * FROM external_wait WHERE claim_hash=?", (claim_hash,)).fetchone()
        if row is None or row["mode"] != "backend":
            raise WaitError(404, "not_found")
        row, events = _settle_due(conn, row, now)
        state = row["state"]
        if state == "authorized":
            protection = probe(row["user_id"], row["conversation_id"]) if row["notification_allowed"] and probe else None
            allow = ((row["notification_allowed"] == PLAIN_NOTIFICATION and protection is False)
                     or (row["notification_allowed"] == SEALED_NOTIFICATION and protection is True)
                     or (row["notification_allowed"] == AGENT_SEALED_NOTIFICATION
                         and protection == row["notification_agent_id"]
                         and _binding_matches(row, binding_probe)))
            fresh, event = _activate(conn, row, now, token_hash=token_hash, proof_hash=proof_hash,
                                     allow_notification=allow)
            if client_finish:
                conn.execute("UPDATE external_wait SET client_finish=1 WHERE id=?", (fresh["id"],))
                fresh = _row(conn, str(fresh["id"]))
                assert fresh is not None
            view = public_view(fresh)
            seal = _notification_seal_view(fresh) if allow else None
            if seal is not None:
                view["notification_seal"] = seal
            return view, [*events, event], False
        if state == "void":
            raise WaitError(410, "claim_expired")
        same_registration = bool(row["registration_proof_hash"]) and hmac.compare_digest(
            str(row["registration_proof_hash"]), proof_hash)
        if state == "active" and same_registration and row["claim_expires_at"] is not None \
                and now < float(row["claim_expires_at"]):
            if bool(row["client_finish"]) != client_finish:
                raise WaitError(409, "registration_conflict", _events=events)
            view = public_view(row)
            seal = _notification_seal_view(row)
            if seal is not None and probe is not None:
                protection = probe(row["user_id"], row["conversation_id"])
                still_ok = (
                    (row["notification_allowed"] == SEALED_NOTIFICATION and protection is True)
                    or (row["notification_allowed"] == AGENT_SEALED_NOTIFICATION
                        and protection == row["notification_agent_id"]
                        and _binding_matches(row, binding_probe))
                )
                if still_ok:
                    view["notification_seal"] = seal
            return view, events, True
        # Already claimed by a registration this caller cannot prove, claim expired, or terminal.
        raise WaitError(410, "claim_used", state=state if state in TERMINAL_STATES else "active")


def _authorized_row(conn: sqlite3.Connection, wait_id: str, token_hash: Optional[str],
                    user_id: Optional[str]) -> sqlite3.Row:
    row = _row(conn, wait_id)
    if row is not None:
        if user_id is not None and row["mode"] == "frontend" and row["user_id"] == user_id:
            return row
        if user_id is None and row["mode"] == "backend" and token_hash and row["token_hash"] \
                and hmac.compare_digest(str(row["token_hash"]), token_hash):
            return row
    raise WaitError(404, "not_found")


def heartbeat(*, wait_id: str, token_hash: Optional[str], min_interval_seconds: int,
              now: float, user_id: Optional[str] = None) -> Tuple[Dict[str, Any], List[str]]:
    """Extend the lease. Never produces a conversation message."""
    with _write() as conn:
        row, events = _settle_due(conn, _authorized_row(conn, wait_id, token_hash, user_id), now)
        if row["state"] != "active":
            # A deadline settled in this transaction is rolled back with the refusal;
            # callers run ``settle`` first, and the periodic sweep is the backstop.
            raise WaitError(410, "not_active", state=row["state"])
        last = float(row["last_heartbeat_at"] or 0)
        if now - last < min_interval_seconds:
            raise WaitError(429, "too_frequent", retry_after=max(1, int(min_interval_seconds - (now - last) + 0.999)))
        lease_until = min(now + int(row["lease_seconds"]), float(row["max_deadline"]))
        conn.execute(
            "UPDATE external_wait SET lease_expires_at=?, last_heartbeat_at=? WHERE id=? AND state='active'",
            (lease_until, now, wait_id),
        )
        fresh = _row(conn, wait_id)
        assert fresh is not None
        return public_view(fresh), events


def complete(*, wait_id: str, token_hash: Optional[str], completion_id: str, outcome: str,
             result_ref: str, result_body: str, now: float, user_id: Optional[str] = None,
             probe: Optional[NotificationProbe] = None,
             binding_probe: Optional[NotificationBindingProbe] = None,
             parse_notification: Optional[Callable[[str], Dict[str, str]]] = None,
             notification_ciphertext: Optional[str] = None, notification_agent_id: Optional[str] = None,
             notification_sealed: Optional[Dict[str, Any]] = None
             ) -> Tuple[Dict[str, Any], List[str], bool]:
    """Deduplicate by completion id and retained business fields."""
    with _write() as conn:
        row, events = _settle_due(conn, _authorized_row(conn, wait_id, token_hash, user_id), now)
        notification = (parse_notification(row["origin"])
                        if parse_notification and row["notification_allowed"] == PLAIN_NOTIFICATION else None)
        sealed = notification_ciphertext if user_id is not None and (
            (row["notification_allowed"] == SEALED_NOTIFICATION and notification_agent_id is None)
            or (row["notification_allowed"] == AGENT_SEALED_NOTIFICATION
                and notification_agent_id == row["notification_agent_id"])
        ) else None
        backend_sealed = (
            notification_sealed
            if user_id is None and notification_sealed is not None and row["mode"] == "backend"
            and row["notification_allowed"] in (SEALED_NOTIFICATION, AGENT_SEALED_NOTIFICATION)
            else None
        )
        parts: List[Any] = [outcome, result_ref]
        if notification is not None:
            parts.append(notification)
        if sealed is not None:
            parts.extend(["sealed", sealed])
        if backend_sealed is not None:
            parts.extend(["sealed_hpke", backend_sealed["enc"], backend_sealed["ciphertext"]])
        fingerprint = digest(json.dumps(parts, sort_keys=True))
        if row["state"] in TERMINAL_STATES:
            if row["completion_id"] == completion_id and row["completion_fingerprint"] == fingerprint:
                return {**public_view(row), "result_body": row["result_body"] or "none"}, events, True
            raise WaitError(409, "already_terminal", state=row["state"])
        if row["state"] != "active":
            raise WaitError(409, "not_active", state=row["state"])
        conn.execute("UPDATE external_wait SET completion_id=?, completion_fingerprint=?, result_body=? WHERE id=?",
                     (completion_id, fingerprint, result_body, wait_id))
        payload: Dict[str, Any] = {"outcome": outcome, "result_ref": result_ref, "result_body": result_body}
        needs_probe = bool(notification or sealed or backend_sealed)
        protection = probe(row["user_id"], row["conversation_id"]) if probe and needs_probe else None
        if notification and protection is False:
            payload["notification"] = notification
        scope_matches = protection is True if notification_agent_id is None else (
            protection == notification_agent_id and _binding_matches(row, binding_probe)
        )
        if sealed and scope_matches:
            _set_sealed_notification(payload, row, sealed, wait_id)
        if (backend_sealed is not None and not row["notification_revoked"]
                and row["completion_pubkey"] and row["completion_key_ciphertext"]):
            backend_scope_matches = (
                (row["notification_allowed"] == SEALED_NOTIFICATION and protection is True)
                or (row["notification_allowed"] == AGENT_SEALED_NOTIFICATION
                    and protection == row["notification_agent_id"]
                    and _binding_matches(row, binding_probe))
            )
            if backend_scope_matches:
                payload["notification_sealed"] = {
                    **backend_sealed,
                    "pubkey": str(row["completion_pubkey"]),
                }
                payload["notification_key_ciphertext"] = str(row["completion_key_ciphertext"])
                payload["notification_conversation_id"] = str(row["conversation_id"])
                payload["notification_binding_id"] = str(row["request_id"])
                payload["completion_id"] = completion_id
                if row["notification_agent_id"]:
                    payload["notification_agent_id"] = str(row["notification_agent_id"])
        events.append(_terminate(conn, row, outcome, now, payload))
        fresh = _row(conn, wait_id)
        assert fresh is not None
        return {**public_view(fresh), "result_body": result_body}, events, False


def status(*, wait_id: str, token_hash: Optional[str], now: float, user_id: Optional[str] = None) -> Tuple[Dict[str, Any], List[str]]:
    with _write() as conn:
        row, events = _settle_due(conn, _authorized_row(conn, wait_id, token_hash, user_id), now)
        return public_view(row), events


# ── owner operations ─────────────────────────────────────────────────────────

def site_control(*, user_id: str, conversation_id: str, origin: str, now: float,
                 wait_id: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Read or signal only this owner's opted-in waits from the presenting origin."""
    with _write() as conn:
        rows = conn.execute(
            """SELECT * FROM external_wait WHERE user_id=? AND conversation_id=? AND origin=?
                AND mode='backend' AND client_finish<>0
                AND (id=? OR (? IS NULL AND (state='active' OR ended_at>=?)))
                ORDER BY registered_at DESC LIMIT 200""",
            (user_id, conversation_id, origin, wait_id, wait_id, now - 180),
        ).fetchall()
        if wait_id is not None and not rows:
            raise WaitError(404, "not_found")
        events: List[str] = []
        result: List[Dict[str, Any]] = []
        for row in rows:
            row, expired = _settle_due(conn, row, now)
            events.extend(expired)
            if wait_id is not None and row["state"] == "active" and row["client_finish"] == 1:
                conn.execute("UPDATE external_wait SET client_finish=2 WHERE id=?", (wait_id,))
                row = _row(conn, wait_id)
                assert row is not None
            result.append({**public_view(row), "registered_at": _iso(row["registered_at"])})
        return result, events


def cancel_frontend_authorization(*, user_id: str, conversation_id: str, origin: str,
                                  request_id: str, now: float) -> List[str]:
    """Revoke an ambiguous registration, or prevent its in-flight write."""
    with _write() as conn:
        row = conn.execute("SELECT * FROM external_wait WHERE user_id=? AND origin=? AND request_id=?",
                           (user_id, origin, request_id)).fetchone()
        if row is None:
            conn.execute(
                """INSERT INTO external_wait(id,user_id,conversation_id,mode,origin,request_id,request_fingerprint,
                     title,encrypted,state,lease_seconds,max_duration_seconds,created_at,ended_at)
                   VALUES(?,?,?,'frontend',?,?,'','',0,'void',0,0,?,?)""",
                ("xw_" + uuid.uuid4().hex, user_id, conversation_id, origin, request_id, now, now),
            )
            return []
        if row["mode"] != "frontend" or row["conversation_id"] != conversation_id:
            raise WaitError(404, "not_found")
        row, events = _settle_due(conn, row, now)
        if row["state"] == "active":
            events.append(_terminate(conn, row, "revoked", now))
        return events


def revoke(*, user_id: str, wait_id: str, now: float) -> Tuple[Dict[str, Any], List[str]]:
    with _write() as conn:
        row = _row(conn, wait_id)
        if row is None or row["user_id"] != user_id:
            raise WaitError(404, "not_found")
        row, events = _settle_due(conn, row, now)
        if row["state"] == "authorized":
            conn.execute(
                """UPDATE external_wait SET state='void', ended_at=?, claim_hash=NULL,
                     registration_notification=NULL, completion_pubkey=NULL, completion_key_ciphertext=NULL
                   WHERE id=? AND state='authorized'""",
                (now, wait_id),
            )
        elif row["state"] == "active":
            events.append(_terminate(conn, row, "revoked", now))
        conn.execute(
            "UPDATE external_wait SET notification_revoked=1, completion_pubkey=NULL, completion_key_ciphertext=NULL WHERE id=?",
            (wait_id,),
        )
        fresh = _row(conn, wait_id)
        assert fresh is not None
        return owner_view(fresh), events


def list_for_conversation(user_id: str, conversation_id: str, *, include_ended: bool = False) -> List[Dict[str, Any]]:
    _ensure_schema()
    states = "" if include_ended else "AND state IN ('authorized','active')"
    rows = get_conn().execute(
        f"""SELECT * FROM external_wait WHERE user_id=? AND conversation_id=?
            AND request_fingerprint <> '' {states} ORDER BY created_at DESC LIMIT 200""",
        (user_id, conversation_id),
    ).fetchall()
    return [owner_view(r) for r in rows]


def active_wait_ids(user_id: str, conversation_id: str) -> List[str]:
    _ensure_schema()
    return [r["id"] for r in get_conn().execute(
        "SELECT id FROM external_wait WHERE user_id=? AND conversation_id=? AND state='active'",
        (user_id, conversation_id))]


# ── deadline sweep & restart grace ───────────────────────────────────────────

def sweep(now: float, *, limit: int = 200) -> List[str]:
    """Settle every overdue wait; returns new outbox event ids."""
    _ensure_schema()
    ids = [r["id"] for r in get_conn().execute(
        """SELECT id FROM external_wait WHERE
             (state='active' AND (lease_expires_at<=? OR max_deadline<=?))
             OR (state='authorized' AND claim_expires_at<=?)
           LIMIT ?""", (now, now, now, limit))]
    events: List[str] = []
    for wid in ids:
        with _write() as conn:
            row = _row(conn, wid)
            if row is not None:
                _, ev = _settle_due(conn, row, now)
                events.extend(ev)
    return events


_CLOCK = "last_alive"


def touch_clock(now: float) -> None:
    """Record that the server is alive and sweeping (called every reconcile tick)."""
    with _write() as conn:
        conn.execute("""INSERT INTO external_wait_clock(name,value) VALUES(?,?)
                        ON CONFLICT(name) DO UPDATE SET value=MAX(value, excluded.value)""", (_CLOCK, now))


def recover_after_restart(now: float) -> Dict[str, Any]:
    """Credit server downtime to leases — once, and never past ``max_deadline``.

    Downtime = ``now - last_alive`` where ``last_alive`` is the last tick the
    previous process recorded. Only waits whose lease was still valid at that
    moment get the credit (a lease that had already run out while the server
    was up is not revived). The clock advances to ``now`` in the same
    transaction, so repeated restarts each credit only their own gap and a
    restart storm cannot keep a dead backend's wait alive. A clock that moved
    backwards (or a first boot without a recorded clock) credits nothing.
    """
    with _write() as conn:
        row = conn.execute("SELECT value FROM external_wait_clock WHERE name=?", (_CLOCK,)).fetchone()
        last = float(row["value"]) if row is not None else None
        gap = max(0.0, now - last) if last is not None else 0.0
        credited = 0
        if last is not None and gap > 0:
            credited = conn.execute(
                """UPDATE external_wait SET lease_expires_at=MIN(lease_expires_at + ?, max_deadline)
                   WHERE state='active' AND lease_expires_at > ? AND max_deadline > ?""",
                (gap, last, now)).rowcount
        conn.execute("""INSERT INTO external_wait_clock(name,value) VALUES(?,?)
                        ON CONFLICT(name) DO UPDATE SET value=MAX(value, excluded.value)""", (_CLOCK, now))
        return {"last_alive": last, "downtime_seconds": gap, "credited": credited}


# ── outbox ───────────────────────────────────────────────────────────────────

def outbox_get(event_id: str) -> Optional[Dict[str, Any]]:
    _ensure_schema()
    row = get_conn().execute("SELECT * FROM external_wait_outbox WHERE event_id=?", (event_id,)).fetchone()
    return _outbox_dict(row) if row is not None else None


def _outbox_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "event_id": row["event_id"], "wait_id": row["wait_id"], "user_id": row["user_id"],
        "conversation_id": row["conversation_id"], "wake": bool(row["wake"]),
        "payload": json.loads(row["payload"]), "state": row["state"], "attempts": int(row["attempts"]),
        "last_wake_at": row["last_wake_at"],
    }


def outbox_by_state(state: str, *, limit: int = 200) -> List[Dict[str, Any]]:
    _ensure_schema()
    rows = get_conn().execute(
        "SELECT * FROM external_wait_outbox WHERE state=? ORDER BY created_at LIMIT ?", (state, limit)).fetchall()
    return [_outbox_dict(r) for r in rows]


def outbox_mark_queued(event_id: str, now: float) -> None:
    with _write() as conn:
        conn.execute(
            """UPDATE external_wait_outbox SET state='queued', queued_at=COALESCE(queued_at, ?), attempts=attempts+1
               WHERE event_id=? AND state IN ('pending','queued')""", (now, event_id))


def outbox_claim_wake(event_id: str, now: float, *, previous_wake_at: Optional[float],
                      min_gap_seconds: float) -> bool:
    """Claim the observed revision, including when a cache replay waives the retry delay."""
    with _write() as conn:
        return conn.execute(
            """UPDATE external_wait_outbox SET last_wake_at=? WHERE event_id=? AND wake=1
                 AND state IN ('pending','queued') AND last_wake_at IS ?
                 AND (last_wake_at IS NULL OR last_wake_at <= ?)""",
            (now, event_id, previous_wake_at, now - min_gap_seconds)).rowcount == 1


def outbox_strip_notification(event_id: str) -> None:
    with _write() as conn:
        conn.execute("UPDATE external_wait_outbox SET payload=json_remove(payload, '$.notification') WHERE event_id=? AND json_type(payload, '$.notification') IS NOT NULL",
                     (event_id,))


def outbox_mark_final(event_id: str, state: str, now: float) -> None:
    """``delivered`` (receipt is in history) or ``dropped`` (conversation gone).

    The untrusted site text is scrubbed: history now owns the only copy.
    """
    assert state in ("delivered", "dropped")
    with _write() as conn:
        row = conn.execute("SELECT payload FROM external_wait_outbox WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return
        payload = json.loads(row["payload"])
        kept = {k: payload[k] for k in ("kind", "phase", "notification_id", "task_id", "wait_id", "state",
                                        "status", "wake", "observed_at") if k in payload}
        conn.execute(
            "UPDATE external_wait_outbox SET state=?, delivered_at=?, payload=? WHERE event_id=? AND state IN ('pending','queued')",
            (state, now, json.dumps(kept, ensure_ascii=False), event_id))


def now_ts() -> float:
    return time.time()


def protected_receipt_scope(user_id: str, conversation_id: str, wait_id: str, phase: str) -> Optional[Dict[str, Any]]:
    """Authoritative enrollment and delivery facts for a protected timeline card."""
    _ensure_schema()
    row = get_conn().execute(
        """SELECT w.*, o.state AS delivery_state, p.ciphertext AS protected_result, p.retry_at AS protected_retry_at, p.standard_run_id
             FROM external_wait w
             JOIN external_wait_outbox o ON o.wait_id=w.id AND o.event_id=?
             LEFT JOIN external_wait_protected_result p ON p.event_id=o.event_id
            WHERE w.id=? AND w.user_id=? AND w.conversation_id=? AND w.notification_allowed=?
              AND o.state IN ('pending','queued','delivered')
              AND w.notification_revoked=0 AND w.state NOT IN ('authorized','void','revoked')""",
        (event_id_for(wait_id, phase), wait_id, user_id, conversation_id, AGENT_SEALED_NOTIFICATION),
    ).fetchone()
    if row is None or (phase == "terminal" and row["state"] not in SITE_OUTCOMES):
        return None
    if row["state"] == "active" and min(row["lease_expires_at"], row["max_deadline"]) <= now_ts():
        return None
    return {
        "origin": row["origin"], "agent_id": row["notification_agent_id"],
        "binding_id": row["request_id"] if (phase == "registered" or row["mode"] == "backend") else wait_id,
        "request_id": row["request_id"], "mode": row["mode"],
        "result": row["protected_result"], "retry_at": row["protected_retry_at"],
        "delivered": row["delivery_state"] == "delivered", "standard_run_id": row["standard_run_id"],
        "binding_revision": json.loads(row["notification_binding_revision"]) if row["notification_binding_revision"] else None,
    }


def receipt_revoked(user_id: str, conversation_id: str, wait_id: str) -> bool:
    """Return True if a wait receipt is missing, revoked, void, or owned by another scope."""
    _ensure_schema()
    row = get_conn().execute(
        "SELECT state, notification_revoked FROM external_wait WHERE id=? AND user_id=? AND conversation_id=?",
        (wait_id, user_id, conversation_id),
    ).fetchone()
    if row is None:
        return True
    return bool(row["notification_revoked"]) or row["state"] in ("authorized", "void", "revoked")


def queue_protected_receipt(conn: sqlite3.Connection, event_id: str) -> None:
    """Keep a keyless job beside its existing outbox event."""
    conn.execute(
        "INSERT INTO external_wait_protected_result(event_id,retry_at) VALUES(?,0) "
        "ON CONFLICT(event_id) DO NOTHING",
        (event_id,),
    )


def wait_for_protected_receipt_key(event_id: str) -> None:
    with _write() as conn:
        queue_protected_receipt(conn, event_id)


def record_standard_receipt_run(event_id: str, run_id: str, now: float) -> None:
    """Record the standard background/active run consuming a protected receipt."""
    if not event_id or not run_id:
        return
    with _write() as conn:
        exists = conn.execute(
            "SELECT 1 FROM external_wait_outbox WHERE event_id=?", (event_id,),
        ).fetchone()
        if exists is None:
            return
        conn.execute(
            """INSERT INTO external_wait_protected_result(event_id,retry_at,standard_run_id)
               VALUES(?,0,?)
               ON CONFLICT(event_id) DO UPDATE SET standard_run_id=excluded.standard_run_id
               WHERE external_wait_protected_result.ciphertext IS NULL""",
            (event_id, run_id),
        )
        conn.execute("UPDATE external_wait_outbox SET last_wake_at=? WHERE event_id=?", (now, event_id))


def claim_standard_receipt(event_id: str, run_id: str, now: float) -> bool:
    """Reserve one standard run per durable receipt, across workers and retries."""
    with _write() as conn:
        cursor = conn.execute(
            """UPDATE external_wait_protected_result SET standard_run_id=?
               WHERE event_id=? AND standard_run_id IS NULL AND ciphertext IS NULL
                 AND EXISTS(SELECT 1 FROM external_wait_outbox o JOIN external_wait w ON w.id=o.wait_id
                   WHERE o.event_id=? AND o.state IN ('pending','queued','delivered') AND w.notification_revoked=0
                     AND w.state NOT IN ('void','revoked','authorized')
                     AND (w.state!='active' OR MIN(w.lease_expires_at,w.max_deadline)>?))""",
            (run_id, event_id, event_id, now),
        )
        if cursor.rowcount != 1:
            return False
        conn.execute("UPDATE external_wait_outbox SET last_wake_at=? WHERE event_id=?", (now, event_id))
        return True
