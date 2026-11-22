"""Accept an owned archived summary as a new, explicitly unverified baseline."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any

from flops_agent.crypto.aes import aes_gcm_decrypt
from flops_agent.engine import stable_compaction as stable
from infra.sqlite import get_conn, transaction

from . import compress
from .context_policy import IDENTITY_FIELD
from .data import context_policy as persistence
from .data import hybrid_store
from .message_crypto import ENCRYPTED_FIELDS
from .message_metadata import format_message_metadata

REASON = "user_trusted_legacy_summary"
STATE_PATH = "$." + stable.STATE_KEY
_READ = """
SELECT encrypted, model, active_context_summary_id AS active,
       json_extract(meta_json, :path) AS state,
       json_extract(meta_json, '$.context_projection_snapshot') AS snapshot,
       json_extract(meta_json, '$.active_chat_v2_run_id') AS active_run,
       (SELECT id FROM compactions WHERE conversation_id=c.id
        ORDER BY created_at DESC,id DESC LIMIT 1) AS latest_archive,
       EXISTS (SELECT 1 FROM context_compaction_tasks
               WHERE conversation_id=c.id AND outcome='running') AS compacting
  FROM conversations c WHERE id=:cid AND user_id=:owner
"""


def is_owned(owner: str, cid: str) -> bool:
    return get_conn().execute(
        "SELECT 1 FROM conversations WHERE id=? AND user_id=?", (cid, owner),
    ).fetchone() is not None


def _read(owner: str, cid: str) -> sqlite3.Row | None:
    return get_conn().execute(_READ, {"owner": owner, "cid": cid, "path": STATE_PATH}).fetchone()


def _write(conn: sqlite3.Connection, owner: str, cid: str, active: str | None, state: dict[str, Any] | None) -> None:
    conn.execute(
        """UPDATE conversations SET active_context_summary_id=?,
               meta_json=CASE WHEN ? IS NULL THEN json_remove(COALESCE(meta_json,'{}'),?)
                              ELSE json_set(COALESCE(meta_json,'{}'),?,json(?)) END
           WHERE id=? AND user_id=?""",
        (active, True if state is not None else None, STATE_PATH, STATE_PATH, json.dumps(state), cid, owner),
    )


def _refresh_cache(cid: str) -> None:
    try:
        hybrid_store.invalidate_conversation_meta_cache(cid)
    except Exception:
        # Context requests restore the authoritative state from SQLite.
        pass


class HistoryUnavailable(ValueError):
    """Fixed diagnostic for a failed authorized history read."""


def _messages(stored_messages: list[dict[str, Any]], key: bytes | None,
              encrypted: bool) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    authenticated_ciphertext = False
    for stored in stored_messages:
        message = hybrid_store._strip_for_api(stored)  # pyright: ignore[reportPrivateUsage]
        for plain, cipher in ENCRYPTED_FIELDS:
            ciphertext = message.pop(cipher, None)
            if ciphertext is None:
                continue
            if key is None:
                raise HistoryUnavailable("client_unlock_required")
            try:
                message[plain] = json.loads(aes_gcm_decrypt(base64.b64decode(ciphertext, validate=True), key))
            except Exception:
                raise HistoryUnavailable("history_decryption_failed") from None
            authenticated_ciphertext = True
        messages.append(hybrid_store.fill_empty_assistant_placeholder(message) if encrypted else message)
    if encrypted and not authenticated_ciphertext:
        raise HistoryUnavailable("history_key_unverifiable")
    return messages


def accept(owner: str, cid: str, *, key: bytes | None = None, apply: bool = False,
           expected_summary_id: str | None = None) -> dict[str, Any]:
    # Keep ownership and all canonical reads on one SQLite snapshot.
    with transaction():
        row = _read(owner, cid)
        if row is None:
            return {"status": "missing_or_not_owned"}
        if row["encrypted"] and key is None:
            return {"status": "client_unlock_required"}
        if row["active_run"] or row["compacting"]:
            return {"status": "active_work"}
        state: dict[str, Any] = json.loads(row["state"]) if row["state"] else {}
        trust: dict[str, Any] | None = state.get("legacy_summary_trust")
        if trust:
            return {"status": "already_migrated", "source_verified": False,
                    "budget_status": trust.get("budget_status", "unknown")}
        if row["active"] and state.get("history_digest_version") in stable.VERIFIED_DIGEST_VERSIONS:
            return {"status": "existing_verified_generation"}
        if state and state.get("active_summary_id") != row["active"]:
            return {"status": "inconsistent_generation"}
        if state and not row["active"] and state.get("reason") not in {
            "legacy_adoption", "legacy_summary_source_unverified",
        }:
            return {"status": "ineligible_generation"}
        summary_id = row["active"] or row["latest_archive"]
        if expected_summary_id is not None and summary_id != expected_summary_id:
            return {"status": "summary_changed"}
        record = persistence.load_record(owner, cid, summary_id) if summary_id else None
        if record is None:
            return {"status": "missing_archive"}
        rows = persistence.canonical_rows(cid)
        if not 0 < record.covers_exclusive_end < len(rows):
            return {"status": "invalid_coverage"}
        stored_messages = hybrid_store.get_conv_messages(cid)
    try:
        messages = _messages(stored_messages, key, bool(row["encrypted"]))
    except HistoryUnavailable as exc:
        return {"status": str(exc)}
    if len(messages) != len(rows):
        return {"status": "concurrent_change"}
    snapshot: dict[str, Any] = json.loads(row["snapshot"]) if row["snapshot"] else {}
    window = int(snapshot.get("model_max_input_tokens") or 0)
    hard = int(snapshot.get("verbatim_hard_max_tokens") or 0)
    fixed = sum(int(snapshot.get(name) or 0) for name in ("primary_system_tokens", "tools_schema_tokens"))
    safety = int(hard * 0.895) if row["model"] and 0 < hard <= window and fixed > 0 else 0
    config, policy = compress.context_policy_config()
    try:
        baseline = stable.initial_state(
            config, policy, messages, None, format_metadata=format_message_metadata,
            window_usable=window, fixed_overhead_tokens=fixed, identity_field=IDENTITY_FIELD,
        )
        baseline["generation"] = int(state.get("generation", 0))
        candidate = stable.next_generation(
            config, policy, messages, baseline, record, format_metadata=format_message_metadata,
            target_tokens=safety or 1, fixed_overhead_tokens=fixed,
            reason=REASON, send_safety_tokens=2**63 - 1,
        )
    except stable.ProjectionFailure as exc:
        return {"status": str(exc)}
    estimate = candidate["committed_tokens"]
    budget_status = "unknown" if not safety else "over_budget" if estimate > safety else "within_snapshot_budget"
    report = {"status": "ready", "summary_id": summary_id, "source_verified": False,
              "budget_status": budget_status,
              "estimated_tokens": estimate if safety else None, "safety_tokens": safety or None}
    if not apply:
        return report
    candidate["legacy_summary_trust"] = {
        "summary_id": summary_id, "source_verified": False, "trusted_by": "user",
        "accepted_at": datetime.now(timezone.utc).isoformat(),
        "previous_state": state if row["state"] else None, "previous_active_summary_id": row["active"],
        "accepted_projection_id": candidate["projection_id"],
        "budget_status": budget_status,
        "accepted_rows_sha256": _rows_digest(rows),
    }
    with transaction(immediate=True) as conn:
        current = _read(owner, cid)
        if current is None or tuple(current) != tuple(row) or persistence.canonical_rows(cid) != rows:
            return {"status": "concurrent_change"}
        if persistence.load_record(owner, cid, summary_id) != record:
            return {"status": "concurrent_change"}
        _write(conn, owner, cid, summary_id, candidate)
    _refresh_cache(cid)
    return {**report, "status": "migrated"}


def _rows_digest(rows: tuple[int, ...]) -> str:
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def candidates(owner: str) -> list[dict[str, Any]]:
    return [dict(row) for row in get_conn().execute(
        """SELECT c.id AS conversation_id, c.encrypted
             FROM conversations c WHERE c.user_id=?
              AND EXISTS (SELECT 1 FROM compactions p WHERE p.conversation_id=c.id)
              AND json_type(c.meta_json, '$.context_projection_state_v1.legacy_summary_trust') IS NULL
              AND (c.active_context_summary_id IS NULL OR COALESCE(
                   json_extract(c.meta_json, '$.context_projection_state_v1.history_digest_version'), 0
              ) NOT IN (2,3))
            ORDER BY c.id""", (owner,),
    )]


def rollback(owner: str, cid: str, *, key: bytes | None = None,
             require_client_key: bool = False) -> dict[str, str]:
    """Undo an untouched archive adoption back to its saved pointer and state."""
    checked_row = None
    checked_rows = None
    if require_client_key:
        with transaction():
            row = _read(owner, cid)
            if row is None:
                return {"status": "missing_or_not_owned"}
            checked_row = tuple(row)
            if row["encrypted"]:
                if key is None:
                    return {"status": "client_unlock_required"}
                checked_rows = persistence.canonical_rows(cid)
                stored_messages = hybrid_store.get_conv_messages(cid)
            else:
                stored_messages = None
        if stored_messages is not None:
            try:
                _messages(stored_messages, key, True)
            except HistoryUnavailable as exc:
                return {"status": str(exc)}
    with transaction(immediate=True) as conn:
        row = _read(owner, cid)
        if row is None:
            return {"status": "missing_or_not_owned"}
        if row["active_run"] or row["compacting"]:
            return {"status": "active_work"}
        state: dict[str, Any] = json.loads(row["state"]) if row["state"] else {}
        trust: dict[str, Any] = state.get("legacy_summary_trust") or {}
        if (not trust.get("accepted_projection_id")
                or trust["accepted_projection_id"] != state.get("projection_id")
                or trust.get("summary_id") != row["active"]):
            return {"status": "rollback_generation_changed"}
        rows = persistence.canonical_rows(cid)
        if ((checked_row is not None and checked_row != tuple(row))
                or (checked_rows is not None and checked_rows != rows)):
            return {"status": "concurrent_change"}
        if trust.get("accepted_rows_sha256") != _rows_digest(rows):
            return {"status": "rollback_history_changed"}
        active = trust.get("previous_active_summary_id")
        if active and not persistence.load_record(owner, cid, active):
            return {"status": "missing_archive"}
        _write(conn, owner, cid, active, trust.get("previous_state"))
    _refresh_cache(cid)
    return {"status": "rolled_back"}
