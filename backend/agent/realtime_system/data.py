"""Persistence & cross-process lease primitives for ``agent.realtime_system``.

Owns all direct ``infra.sqlite`` / Redis lease operations for realtime calls so
other modules in ``realtime_system`` stay cleanly above the ``infra`` layer.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable
from typing import Any, Dict, Optional, Tuple, TypeVar, cast

from agent.conversation_system.data import message as message_data
from infra.sqlite import transaction

_T = TypeVar("_T")

CALL_LEASE_TTL_SECONDS = 30
CALL_LEASE_HEARTBEAT_SECONDS = 10
CALL_STOP_POLL_INTERVAL_SECONDS = 0.25
CALL_STOP_SIGNAL_TTL_SECONDS = 60
REMOTE_STOP_WAIT_SECONDS = 4.0
REMOTE_STOP_POLL_SECONDS = 0.1

_LUA_REFRESH_LEASE = """
local cur = redis.call('GET', KEYS[1])
if not cur then return 0 end
if string.find(cur, ARGV[1], 1, true) then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
    return 1
end
return 0
"""

_LUA_RELEASE_LEASE = """
local cur = redis.call('GET', KEYS[1])
if not cur then return 0 end
if string.find(cur, ARGV[1], 1, true) then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def call_lease_key(user_id: str, conversation_id: str) -> str:
    return f"realtime:call:lock:{user_id}:{conversation_id}"


def call_stop_key(call_id: str) -> str:
    return f"realtime:call:stop:{call_id}"


def acquire_call_lease(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    call_id: str,
    worker_id: str,
    provider: str,
    model: str,
    started_at: float,
    ttl_seconds: int = CALL_LEASE_TTL_SECONDS,
) -> bool:
    """Atomically acquire a cross-process Redis TTL lease for one conversation."""
    if r is None:
        return True
    payload = json.dumps(
        {
            "call_id": call_id,
            "worker_id": worker_id,
            "pid": os.getpid(),
            "provider": provider,
            "model": model,
            "started_at": started_at,
            "heartbeat_at": time.time(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    ok = r.set(call_lease_key(user_id, conversation_id), payload, nx=True, ex=int(ttl_seconds))
    return bool(ok)


def refresh_call_lease(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    call_id: str,
    worker_id: str,
    provider: str,
    model: str,
    started_at: float,
    ttl_seconds: int = CALL_LEASE_TTL_SECONDS,
) -> bool:
    """Extend the Redis TTL lease iff it is still owned by ``call_id``."""
    if r is None:
        return True
    needle = f'"call_id":"{call_id}"'
    payload = json.dumps(
        {
            "call_id": call_id,
            "worker_id": worker_id,
            "pid": os.getpid(),
            "provider": provider,
            "model": model,
            "started_at": started_at,
            "heartbeat_at": time.time(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    res = r.eval(
        _LUA_REFRESH_LEASE,
        1,
        call_lease_key(user_id, conversation_id),
        needle,
        payload,
        str(int(ttl_seconds)),
    )
    return bool(res)


def release_call_lease(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    call_id: str,
) -> bool:
    """Release the Redis lease iff it is still owned by ``call_id``."""
    if r is None:
        return False
    needle = f'"call_id":"{call_id}"'
    res = r.eval(
        _LUA_RELEASE_LEASE,
        1,
        call_lease_key(user_id, conversation_id),
        needle,
    )
    return bool(res)


def read_call_lease(
    r: Any,
    user_id: str,
    conversation_id: str,
) -> Optional[Dict[str, Any]]:
    """Read an unexpired cross-process call lease, or ``None`` if absent/corrupt."""
    if r is None:
        return None
    raw = r.get(call_lease_key(user_id, conversation_id))
    if not raw:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    d = cast(Dict[str, Any], parsed)
    if not isinstance(d.get("call_id"), str) or not str(d["call_id"]).strip():
        return None
    return d


def signal_call_stop(
    r: Any,
    call_id: str,
    *,
    reason: str = "cancelled",
) -> None:
    """Publish a short-lived stop signal so another worker hosting ``call_id`` ends it."""
    if r is None or not call_id:
        return
    r.set(call_stop_key(call_id), reason, ex=CALL_STOP_SIGNAL_TTL_SECONDS)


def read_call_stop_signal(r: Any, call_id: str) -> Optional[str]:
    if r is None or not call_id:
        return None
    raw = r.get(call_stop_key(call_id))
    if not raw:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


# ── Atomic SQLite message identity lookup & mutation ─────────────────────────


def run_in_immediate_tx(fn: Callable[[sqlite3.Connection], _T]) -> _T:
    """Execute ``fn(conn)`` inside a SQLite ``BEGIN IMMEDIATE`` transaction."""
    with transaction(immediate=True) as conn:
        return fn(conn)


def _row_matches_realtime_ext_id(
    msg_id: str,
    metadata_json: Any,
    target_ext: str,
) -> bool:
    if msg_id.startswith("task-event-"):
        return False
    if msg_id == target_ext:
        return True
    if isinstance(metadata_json, str) and metadata_json:
        try:
            meta = json.loads(metadata_json)
        except (TypeError, ValueError):
            return False
        if isinstance(meta, dict):
            rt = cast(Dict[str, Any], meta).get("realtime")
            if isinstance(rt, dict) and cast(Dict[str, Any], rt).get("external_id") == target_ext:
                return True
    return False


def locate_canonical_target_in_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    user_id: str,
    target_ext: str,
    hint_msg_id: Optional[str] = None,
) -> Optional[Tuple[int, str]]:
    """Locate ``(logical_index, canonical_msg_id)`` for ``target_ext`` inside an
    active ``BEGIN IMMEDIATE`` SQLite transaction.

    Strictly verifies message identity against ``metadata_json.realtime.external_id``
    or ``msg_id`` and NEVER matches ``task-event-*`` or unrelated concurrent inserts.
    """
    if hint_msg_id and not hint_msg_id.startswith("task-event-"):
        candidate_id = hint_msg_id
        succ = message_data.current_successor(conversation_id, hint_msg_id, owner_id=user_id)
        if isinstance(succ, str) and succ:
            candidate_id = succ
        pos = message_data.canonical_logical_index_of_msg_id(
            conversation_id,
            candidate_id,
            owner_id=user_id,
            connection=conn,
        )
        if pos is not None:
            row = conn.execute(
                "SELECT msg_id, metadata_json FROM messages "
                "WHERE conversation_id=? AND user_id=? AND msg_id=? AND is_canonical=1",
                (conversation_id, user_id, candidate_id),
            ).fetchone()
            if row is not None and _row_matches_realtime_ext_id(
                str(row["msg_id"]), row["metadata_json"], target_ext
            ):
                return (pos[0], str(row["msg_id"]))

    # Authoritative scan inside the same BEGIN IMMEDIATE lock (plaintext columns only)
    rows = conn.execute(
        "SELECT msg_id, metadata_json FROM messages "
        "WHERE conversation_id=? AND user_id=? AND is_canonical=1 "
        "ORDER BY msg_index ASC",
        (conversation_id, user_id),
    ).fetchall()
    for logical_idx, row in enumerate(rows):
        mid = str(row["msg_id"] or "")
        if _row_matches_realtime_ext_id(mid, row["metadata_json"], target_ext):
            return (logical_idx, mid)
    return None


def resolve_appended_msg_id_in_tx(
    conn: sqlite3.Connection,
    *,
    conversation_id: str,
    user_id: str,
    assigned_msg_id: str,
    target_ext: Optional[str],
) -> Optional[str]:
    """Confirm the persisted canonical ``_msg_id`` strictly by identity (never by index arithmetic)."""
    if assigned_msg_id:
        pos = message_data.canonical_logical_index_of_msg_id(
            conversation_id,
            assigned_msg_id,
            owner_id=user_id,
            connection=conn,
        )
        if pos is not None:
            return assigned_msg_id
    if target_ext:
        found = locate_canonical_target_in_tx(
            conn,
            conversation_id=conversation_id,
            user_id=user_id,
            target_ext=target_ext,
        )
        if found is not None:
            return found[1]
    return None


__all__ = [
    "CALL_LEASE_HEARTBEAT_SECONDS",
    "CALL_LEASE_TTL_SECONDS",
    "CALL_STOP_POLL_INTERVAL_SECONDS",
    "CALL_STOP_SIGNAL_TTL_SECONDS",
    "REMOTE_STOP_POLL_SECONDS",
    "REMOTE_STOP_WAIT_SECONDS",
    "acquire_call_lease",
    "call_lease_key",
    "call_stop_key",
    "locate_canonical_target_in_tx",
    "read_call_lease",
    "read_call_stop_signal",
    "refresh_call_lease",
    "release_call_lease",
    "resolve_appended_msg_id_in_tx",
    "run_in_immediate_tx",
    "signal_call_stop",
]
