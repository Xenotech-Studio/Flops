"""Account-scoped archives, committed with the canonical conversation rows."""

import json
import os
import time
from sqlite3 import Connection
from typing import Any, Sequence, cast
from uuid import uuid4

from infra.sqlite import transaction

OP_TTL_SECONDS = 86400.0
MAX_OPS_PER_USER = 200
CAS_GATE_ENV_VAR = "FLOPS_ARCHIVE_CAS_GATE"
GATE_MODE_DRAINING = "draining"
GATE_MODE_ENFORCED = "enforced"
GATE_MODE_LEGACY_DETECTED = "legacy_writer_detected"

REQUIRED_SCHEMA_TABLES: tuple[str, ...] = (
    "conversation_archive_revisions",
    "conversation_archives",
    "conversation_archive_item_versions",
    "conversation_archive_ops",
    "conversation_archive_writer_gate",
    "conversation_archive_gate_audit",
)

REQUIRED_SCHEMA_TRIGGERS: tuple[str, ...] = (
    "conversation_archive_member_insert",
    "conversation_archive_member_delete",
    "conversation_archive_owner_change",
    "conversation_archive_item_ver_on_conv_delete",
    "conversation_archive_item_ver_on_owner_change",
    "conversation_archive_legacy_insert_guard",
    "conversation_archive_legacy_delete_guard",
)

_SENSITIVE_KEY_TOKENS = ("token", "secret", "password", "authorization", "cookie", "key", "bearer")

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS conversation_archive_revisions (
        user_id TEXT PRIMARY KEY,
        epoch TEXT NOT NULL,
        seq INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_archives (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL REFERENCES conversation_archive_revisions(user_id),
        archived_seq INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_archives_user_order
        ON conversation_archives(user_id, archived_seq DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_archive_item_versions (
        user_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        rev INTEGER NOT NULL,
        PRIMARY KEY (user_id, conversation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_archive_writer_gate (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        mode TEXT NOT NULL CHECK (mode IN ('draining', 'enforced', 'legacy_writer_detected')),
        active_v2_tx INTEGER NOT NULL DEFAULT 0,
        legacy_writer_detected_at REAL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_archive_gate_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        from_mode TEXT,
        to_mode TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('applied', 'rejected', 'reverted')),
        operator TEXT NOT NULL,
        change_id TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_archive_gate_audit_time
        ON conversation_archive_gate_audit(created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_archive_ops (
        user_id TEXT NOT NULL,
        op_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        archived INTEGER NOT NULL,
        result_epoch TEXT NOT NULL,
        result_seq INTEGER NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY (user_id, op_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_archive_ops_user_time
        ON conversation_archive_ops(user_id, created_at)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_member_insert
    AFTER INSERT ON conversation_archives
    BEGIN
        UPDATE conversation_archive_revisions SET seq = seq + 1 WHERE user_id = NEW.user_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_member_delete
    AFTER DELETE ON conversation_archives
    BEGIN
        UPDATE conversation_archive_revisions SET seq = seq + 1 WHERE user_id = OLD.user_id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_owner_change
    AFTER UPDATE OF user_id ON conversations
    WHEN OLD.user_id <> NEW.user_id
    BEGIN
        DELETE FROM conversation_archives WHERE conversation_id = OLD.id;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_item_ver_on_conv_delete
    AFTER DELETE ON conversations
    BEGIN
        INSERT INTO conversation_archive_item_versions (user_id, conversation_id, rev)
        VALUES (OLD.user_id, OLD.id, 1)
        ON CONFLICT(user_id, conversation_id) DO UPDATE SET rev = rev + 1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_item_ver_on_owner_change
    BEFORE UPDATE OF user_id ON conversations
    WHEN OLD.user_id <> NEW.user_id
    BEGIN
        INSERT INTO conversation_archive_item_versions (user_id, conversation_id, rev)
        VALUES (OLD.user_id, OLD.id, 1)
        ON CONFLICT(user_id, conversation_id) DO UPDATE SET rev = rev + 1;
        INSERT INTO conversation_archive_item_versions (user_id, conversation_id, rev)
        VALUES (NEW.user_id, OLD.id, 1)
        ON CONFLICT(user_id, conversation_id) DO UPDATE SET rev = rev + 1;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_legacy_insert_guard
    AFTER INSERT ON conversation_archives
    WHEN COALESCE((SELECT active_v2_tx FROM conversation_archive_writer_gate WHERE id = 1), 0) = 0
    BEGIN
        INSERT INTO conversation_archive_item_versions (user_id, conversation_id, rev)
        VALUES (NEW.user_id, NEW.conversation_id, 1)
        ON CONFLICT(user_id, conversation_id) DO UPDATE SET rev = rev + 1;
        INSERT INTO conversation_archive_writer_gate (id, mode, active_v2_tx, legacy_writer_detected_at, updated_at)
        VALUES (1, 'legacy_writer_detected', 0, CAST(strftime('%s', 'now') AS REAL), CAST(strftime('%s', 'now') AS REAL))
        ON CONFLICT(id) DO UPDATE SET
            mode = 'legacy_writer_detected',
            legacy_writer_detected_at = CAST(strftime('%s', 'now') AS REAL),
            updated_at = CAST(strftime('%s', 'now') AS REAL);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS conversation_archive_legacy_delete_guard
    AFTER DELETE ON conversation_archives
    WHEN COALESCE((SELECT active_v2_tx FROM conversation_archive_writer_gate WHERE id = 1), 0) = 0
         AND EXISTS (
             SELECT 1 FROM conversations
             WHERE id = OLD.conversation_id AND user_id = OLD.user_id
         )
    BEGIN
        INSERT INTO conversation_archive_item_versions (user_id, conversation_id, rev)
        VALUES (OLD.user_id, OLD.conversation_id, 1)
        ON CONFLICT(user_id, conversation_id) DO UPDATE SET rev = rev + 1;
        INSERT INTO conversation_archive_writer_gate (id, mode, active_v2_tx, legacy_writer_detected_at, updated_at)
        VALUES (1, 'legacy_writer_detected', 0, CAST(strftime('%s', 'now') AS REAL), CAST(strftime('%s', 'now') AS REAL))
        ON CONFLICT(id) DO UPDATE SET
            mode = 'legacy_writer_detected',
            legacy_writer_detected_at = CAST(strftime('%s', 'now') AS REAL),
            updated_at = CAST(strftime('%s', 'now') AS REAL);
    END
    """,
)

Revision = tuple[str, int]
_EMPTY: Revision = ("0", 0)


class ArchiveItemRevisionConflict(Exception):
    """Raised when a conditional PUT's expected_item_rev is older than the conversation's current rev."""

    def __init__(
        self,
        conversation_id: str,
        expected_item_rev: int,
        current_item_rev: int,
        snapshot_data: dict[str, Any],
    ) -> None:
        super().__init__(
            f"Archive item revision conflict for {conversation_id}: "
            f"expected {expected_item_rev}, current {current_item_rev}"
        )
        self.conversation_id = conversation_id
        self.expected_item_rev = expected_item_rev
        self.current_item_rev = current_item_rev
        self.snapshot = snapshot_data


class ArchiveCasGateNotEnforced(Exception):
    """Raised when a conditional CAS PUT arrives while old write nodes are not verified drained."""

    def __init__(self, mode: str, legacy_writer_detected_at: float | None = None) -> None:
        super().__init__(f"Archive CAS gate is not enforced (mode={mode})")
        self.mode = mode
        self.legacy_writer_detected_at = legacy_writer_detected_at


class ArchiveCasGateVerificationError(ValueError):
    """Raised when enabling the CAS gate fails mandatory positive verification checks."""


def _sanitize_audit_value(value: Any) -> Any:
    """Recursively strip credential-like keys before writing any audit evidence to SQLite."""
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        cleaned: dict[str, Any] = {}
        for k, v in mapping.items():
            ks = str(k)
            lower = ks.lower()
            if any(tok in lower for tok in _SENSITIVE_KEY_TOKENS):
                cleaned[ks] = "[REDACTED]"
            else:
                cleaned[ks] = _sanitize_audit_value(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        seq = cast(Sequence[object], value)
        return [_sanitize_audit_value(v) for v in seq]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _upgrade_owner_change_trigger_if_needed(conn: Connection) -> bool:
    """Replace legacy BEFORE UPDATE owner-change trigger with AFTER UPDATE.

    A BEFORE UPDATE trigger deletes from `conversation_archives` while `conversations`
    still holds `OLD.user_id`, which falsely triggers `conversation_archive_legacy_delete_guard`.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'conversation_archive_owner_change'"
    ).fetchone()
    if row is None or "BEFORE UPDATE" not in str(row["sql"] or "").upper():
        return False
    conn.execute("DROP TRIGGER IF EXISTS conversation_archive_owner_change")
    conn.execute(
        """
        CREATE TRIGGER conversation_archive_owner_change
        AFTER UPDATE OF user_id ON conversations
        WHEN OLD.user_id <> NEW.user_id
        BEGIN
            DELETE FROM conversation_archives WHERE conversation_id = OLD.id;
        END
        """
    )
    return True


def verify_archive_schema(conn: Connection) -> dict[str, Any]:
    """Verify all required archive CAS tables and triggers exist in the SQLite database."""
    rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')"
    ).fetchall()
    tables = {str(r["name"]) for r in rows if str(r["type"]) == "table"}
    triggers = {str(r["name"]) for r in rows if str(r["type"]) == "trigger"}
    missing_tables = [t for t in REQUIRED_SCHEMA_TABLES if t not in tables]
    missing_triggers = [tr for tr in REQUIRED_SCHEMA_TRIGGERS if tr not in triggers]
    return {
        "ok": not missing_tables and not missing_triggers,
        "missing_tables": missing_tables,
        "missing_triggers": missing_triggers,
    }


def _record_gate_audit(
    conn: Connection,
    *,
    action: str,
    from_mode: str | None,
    to_mode: str,
    outcome: str,
    operator: str,
    change_id: str,
    evidence: dict[str, Any],
    now: float,
) -> None:
    safe_evidence = _sanitize_audit_value(evidence)
    conn.execute(
        """INSERT INTO conversation_archive_gate_audit
               (action, from_mode, to_mode, outcome, operator, change_id, evidence_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            action,
            from_mode,
            to_mode,
            outcome,
            operator,
            change_id,
            json.dumps(safe_evidence, ensure_ascii=False, sort_keys=True),
            now,
        ),
    )


def _env_gate_override() -> str | None:
    raw = os.environ.get(CAS_GATE_ENV_VAR, "").strip().lower()
    if raw in (GATE_MODE_DRAINING, GATE_MODE_ENFORCED):
        return raw
    return None


def _ensure_gate_row(conn: Connection, *, allow_write: bool) -> dict[str, Any]:
    """Read or initialize the deployment gate row.

    - Upgrading an existing DB that already contains `conversation_archive_revisions` rows
      defaults to `draining` (fail-closed) unless explicitly confirmed via `FLOPS_ARCHIVE_CAS_GATE=enforced`
      after draining all old write nodes.
    - A fresh DB with zero pre-existing archive rows defaults to `enforced` unless `FLOPS_ARCHIVE_CAS_GATE=draining`.
    - If `legacy_writer_detected` was tripped in SQLite by an un-drained old writer, an env var
      CANNOT silently override it; `confirm_old_writers_drained()` must be called explicitly.
    """
    env_override = _env_gate_override()
    row = conn.execute(
        "SELECT mode, legacy_writer_detected_at, updated_at FROM conversation_archive_writer_gate WHERE id = 1"
    ).fetchone()
    if row is None:
        has_existing_archives = (
            conn.execute("SELECT 1 FROM conversation_archive_revisions LIMIT 1").fetchone() is not None
        )
        if env_override == GATE_MODE_DRAINING:
            mode = GATE_MODE_DRAINING
        elif env_override == GATE_MODE_ENFORCED:
            mode = GATE_MODE_ENFORCED
        elif has_existing_archives:
            mode = GATE_MODE_DRAINING
        else:
            mode = GATE_MODE_ENFORCED
        now = time.time()
        if allow_write:
            conn.execute(
                """INSERT INTO conversation_archive_writer_gate
                       (id, mode, active_v2_tx, legacy_writer_detected_at, updated_at)
                   VALUES (1, ?, 0, NULL, ?)
                   ON CONFLICT(id) DO NOTHING""",
                (mode, now),
            )
            row = conn.execute(
                "SELECT mode, legacy_writer_detected_at, updated_at FROM conversation_archive_writer_gate WHERE id = 1"
            ).fetchone()
        if row is None:
            return {
                "mode": mode,
                "cas_supported": mode == GATE_MODE_ENFORCED,
                "legacy_writer_detected_at": None,
                "updated_at": now,
            }

    db_mode = str(row["mode"])
    detected_at = float(row["legacy_writer_detected_at"]) if row["legacy_writer_detected_at"] is not None else None
    updated_at = float(row["updated_at"])
    # `legacy_writer_detected` is sticky until explicitly reset after draining old nodes.
    if db_mode == GATE_MODE_LEGACY_DETECTED:
        effective_mode = GATE_MODE_LEGACY_DETECTED
    elif env_override == GATE_MODE_DRAINING:
        effective_mode = GATE_MODE_DRAINING
    else:
        effective_mode = db_mode
    return {
        "mode": effective_mode,
        "cas_supported": effective_mode == GATE_MODE_ENFORCED,
        "legacy_writer_detected_at": detected_at,
        "updated_at": updated_at,
    }


def get_cas_gate_status() -> dict[str, Any]:
    """Return the current verifiable archive CAS deployment gate status."""
    with transaction() as conn:
        return _ensure_gate_row(conn, allow_write=False)


def set_cas_gate_draining(
    *,
    operator: str = "system",
    change_id: str = "manual-drain",
    reason: str = "",
    action: str = "drain",
    outcome: str = "applied",
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enter draining mode before a rolling deploy, rollback, or post-enablement verification failure."""
    op = operator.strip()
    cid = change_id.strip()
    if not op or not cid:
        raise ArchiveCasGateVerificationError("operator and change_id are required for gate audit")
    with transaction(immediate=True) as conn:
        now = time.time()
        prev = _ensure_gate_row(conn, allow_write=False)
        from_mode = str(prev["mode"])
        target_mode = (
            GATE_MODE_LEGACY_DETECTED
            if from_mode == GATE_MODE_LEGACY_DETECTED
            else GATE_MODE_DRAINING
        )
        conn.execute(
            """INSERT INTO conversation_archive_writer_gate
                   (id, mode, active_v2_tx, legacy_writer_detected_at, updated_at)
               VALUES (1, 'draining', 0, NULL, ?)
               ON CONFLICT(id) DO UPDATE SET
                   mode = CASE
                       WHEN mode = 'legacy_writer_detected' THEN 'legacy_writer_detected'
                       ELSE 'draining'
                   END,
                   active_v2_tx = 0,
                   updated_at = ?""",
            (now, now),
        )
        _record_gate_audit(
            conn,
            action=action,
            from_mode=from_mode,
            to_mode=target_mode,
            outcome=outcome,
            operator=op,
            change_id=cid,
            evidence={"reason": reason, **(evidence or {})},
            now=now,
        )
        return _ensure_gate_row(conn, allow_write=False)


def confirm_old_writers_drained(
    *,
    operator: str,
    change_id: str,
    verified_nodes: Sequence[dict[str, Any]],
    drain_evidence: str,
    allow_legacy_reset: bool = False,
) -> dict[str, Any]:
    """Enable enforced CAS mode ONLY with explicit audited positive verification evidence.

    NEVER equates "legacy_writer_detected trigger did not fire" with "old writers drained":
    old write nodes performing same-state writes fire ZERO SQLite triggers. Callers MUST supply
    positive per-node verification evidence (every write node running CAS-capable code, old
    writers stopped, and in-flight requests drained) plus a verified DB schema.

    If ANY check fails, records a `rejected` audit entry, keeps the gate in its existing
    non-enforced mode (`draining` / `legacy_writer_detected`), and raises
    `ArchiveCasGateVerificationError`.
    """
    op = operator.strip()
    cid = change_id.strip()
    drain_note = drain_evidence.strip()

    errors: list[str] = []
    if not op:
        errors.append("missing non-empty operator")
    if not cid:
        errors.append("missing non-empty change_id")
    if not drain_note:
        errors.append("missing positive drain_evidence (absence of trigger trip is NOT proof of drain)")

    nodes_list = list(verified_nodes) if verified_nodes else []
    if not nodes_list:
        errors.append("verified_nodes must list at least one positively verified write node")
    else:
        for idx, node in enumerate(nodes_list):
            nid = str(node.get("node", "")).strip()
            if not nid:
                errors.append(f"verified_nodes[{idx}] missing node identifier")
            if node.get("cas_code_present") is not True:
                errors.append(f"node {nid or idx}: cas_code_present must be True")
            if node.get("old_writers_stopped") is not True:
                errors.append(f"node {nid or idx}: old_writers_stopped must be True")
            if node.get("in_flight_drained") is not True:
                errors.append(f"node {nid or idx}: in_flight_drained must be True")

    rejected_msg: str | None = None
    gate_result: dict[str, Any] | None = None
    with transaction(immediate=True) as conn:
        now = time.time()
        schema_status = verify_archive_schema(conn)
        if not schema_status["ok"]:
            errors.append(
                f"incomplete archive schema: missing_tables={schema_status['missing_tables']}, "
                f"missing_triggers={schema_status['missing_triggers']}"
            )
        prev = _ensure_gate_row(conn, allow_write=True)
        from_mode = str(prev["mode"])
        if from_mode == GATE_MODE_LEGACY_DETECTED and not allow_legacy_reset:
            errors.append(
                "gate is in sticky legacy_writer_detected mode; re-drain all old write nodes and "
                "pass allow_legacy_reset=True with fresh positive evidence"
            )

        audit_evidence: dict[str, Any] = {
            "drain_evidence": drain_note,
            "verified_nodes": nodes_list,
            "schema_ok": schema_status["ok"],
            "allow_legacy_reset": allow_legacy_reset,
            "errors": errors,
        }
        if errors:
            if schema_status["ok"] or "conversation_archive_gate_audit" not in schema_status["missing_tables"]:
                _record_gate_audit(
                    conn,
                    action="enable",
                    from_mode=from_mode,
                    to_mode=from_mode,
                    outcome="rejected",
                    operator=op or "unknown",
                    change_id=cid or "unknown",
                    evidence=audit_evidence,
                    now=now,
                )
            rejected_msg = "; ".join(errors)
        else:
            owner_trigger_upgraded = _upgrade_owner_change_trigger_if_needed(conn)
            audit_evidence["owner_change_trigger_upgraded"] = owner_trigger_upgraded
            conn.execute(
                """INSERT INTO conversation_archive_writer_gate
                       (id, mode, active_v2_tx, legacy_writer_detected_at, updated_at)
                   VALUES (1, 'enforced', 0, NULL, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       mode = 'enforced',
                       active_v2_tx = 0,
                       legacy_writer_detected_at = NULL,
                       updated_at = ?""",
                (now, now),
            )
            _record_gate_audit(
                conn,
                action="enable",
                from_mode=from_mode,
                to_mode=GATE_MODE_ENFORCED,
                outcome="applied",
                operator=op,
                change_id=cid,
                evidence=audit_evidence,
                now=now,
            )
            gate_result = _ensure_gate_row(conn, allow_write=False)

    if rejected_msg is not None:
        raise ArchiveCasGateVerificationError(rejected_msg)
    assert gate_result is not None
    return gate_result


def read_gate_audit(limit: int = 20) -> list[dict[str, Any]]:
    """Read recent archive CAS gate audit records (read-only)."""
    capped = max(1, min(int(limit), 200))
    with transaction() as conn:
        rows = conn.execute(
            """SELECT id, action, from_mode, to_mode, outcome, operator, change_id, evidence_json, created_at
               FROM conversation_archive_gate_audit
               ORDER BY id DESC
               LIMIT ?""",
            (capped,),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            try:
                ev = json.loads(str(r["evidence_json"]))
            except ValueError:
                ev = {}
            result.append({
                "id": int(r["id"]),
                "action": str(r["action"]),
                "from_mode": str(r["from_mode"]) if r["from_mode"] is not None else None,
                "to_mode": str(r["to_mode"]),
                "outcome": str(r["outcome"]),
                "operator": str(r["operator"]),
                "change_id": str(r["change_id"]),
                "evidence": ev,
                "created_at": float(r["created_at"]),
            })
        return result


def _revision(conn: Connection, user_id: str) -> Revision:
    row = conn.execute(
        "SELECT epoch, seq FROM conversation_archive_revisions WHERE user_id = ?", (user_id,),
    ).fetchone()
    return (str(row["epoch"]), int(row["seq"])) if row is not None else _EMPTY


def _snapshot(conn: Connection, user_id: str, revision: Revision) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT conversation_id FROM conversation_archives WHERE user_id = ? ORDER BY archived_seq DESC",
        (user_id,),
    )
    epoch, seq = revision
    return {"conversation_ids": [str(row["conversation_id"]) for row in rows], "epoch": epoch, "seq": seq}


def _item_rev(conn: Connection, user_id: str, conversation_id: str) -> int:
    row = conn.execute(
        "SELECT rev FROM conversation_archive_item_versions WHERE user_id = ? AND conversation_id = ?",
        (user_id, conversation_id),
    ).fetchone()
    return int(row["rev"]) if row is not None else 0


def _item_revs(conn: Connection, user_id: str) -> dict[str, int]:
    """Return persistent monotonic revisions for the user's currently existing conversations.

    Deleted conversations retain their monotonic rev row in `conversation_archive_item_versions`
    so recreating the same ID NEVER resets `rev` to 0, while filtering out permanently deleted
    IDs from the GET response keeps payloads bounded to active conversations.
    """
    rows = conn.execute(
        """SELECT v.conversation_id, v.rev
           FROM conversation_archive_item_versions v
           JOIN conversations c ON c.id = v.conversation_id AND c.user_id = v.user_id
           WHERE v.user_id = ?""",
        (user_id,),
    )
    return {str(row["conversation_id"]): int(row["rev"]) for row in rows}


def _read_op_status(conn: Connection, user_id: str, op_id: str) -> dict[str, Any]:
    cutoff = time.time() - OP_TTL_SECONDS
    row = conn.execute(
        """SELECT conversation_id, archived, result_epoch, result_seq
           FROM conversation_archive_ops
           WHERE user_id = ? AND op_id = ? AND created_at >= ?""",
        (user_id, op_id, cutoff),
    ).fetchone()
    if row is None:
        return {
            "op_id": op_id,
            "status": "not_found",
            "retention_seconds": int(OP_TTL_SECONDS),
            "retention_max_ops": MAX_OPS_PER_USER,
        }
    return {
        "op_id": op_id,
        "status": "applied",
        "conversation_id": str(row["conversation_id"]),
        "archived": bool(row["archived"]),
        "epoch": str(row["result_epoch"]),
        "seq": int(row["result_seq"]),
        "retention_seconds": int(OP_TTL_SECONDS),
        "retention_max_ops": MAX_OPS_PER_USER,
    }


def _prune_old_ops(conn: Connection, user_id: str, now: float) -> None:
    conn.execute(
        "DELETE FROM conversation_archive_ops WHERE user_id = ? AND created_at < ?",
        (user_id, now - OP_TTL_SECONDS),
    )
    conn.execute(
        """DELETE FROM conversation_archive_ops
           WHERE user_id = ? AND op_id NOT IN (
               SELECT op_id FROM conversation_archive_ops
               WHERE user_id = ?
               ORDER BY created_at DESC, rowid DESC
               LIMIT ?
           )""",
        (user_id, user_id, MAX_OPS_PER_USER),
    )


def read(user_id: str, known: Revision | None = None) -> dict[str, Any] | None:
    with transaction() as conn:
        revision = _revision(conn, user_id)
        return None if revision == known else _snapshot(conn, user_id, revision)


def snapshot(
    user_id: str,
    op_id: str | None = None,
    include_item_revs: bool = False,
) -> dict[str, Any]:
    with transaction() as conn:
        snap = _snapshot(conn, user_id, _revision(conn, user_id))
        if include_item_revs or op_id is not None:
            gate = _ensure_gate_row(conn, allow_write=False)
            snap["cas_supported"] = bool(gate["cas_supported"])
            snap["cas_gate_mode"] = str(gate["mode"])
            if gate["cas_supported"]:
                snap["item_revs"] = _item_revs(conn, user_id)
        if op_id is not None:
            snap["op_status"] = _read_op_status(conn, user_id, op_id)
        return snap


def set_archived_with_snapshot(
    user_id: str,
    conversation_id: str,
    archived: bool,
    op_id: str | None = None,
    expected_item_rev: int | None = None,
) -> tuple[bool, dict[str, Any]] | None:
    """Atomically apply archive change and return (changed, snapshot) in ONE SQLite transaction.

    - Every owned PUT (including same-state writes) monotonically increments the conversation's
      persistent per-(user_id, conversation_id) revision in `conversation_archive_item_versions`.
    - Deleting a conversation ALSO increments its revision (NO ON DELETE CASCADE), so deleting
      and recreating the same conversation ID NEVER reuses an older `item_rev`.
    - When `expected_item_rev` is supplied:
      - If the deployment gate is NOT `enforced` (`draining` or `legacy_writer_detected`),
        raises `ArchiveCasGateNotEnforced` (HTTP 503) so mixed old/new writers can never silently
        pretend CAS is active.
      - If `expected_item_rev` differs from the conversation's current persistent `item_rev`
        (and `op_id` is not an in-window replay), raises `ArchiveItemRevisionConflict` (HTTP 409).
    - When both `op_id` and `expected_item_rev` are omitted (legacy clients), returns exact
      3-key `{conversation_ids, epoch, seq}` for full backward compatibility.
    """
    with transaction(immediate=True) as conn:
        gate = _ensure_gate_row(conn, allow_write=True)
        gate_enforced = bool(gate["cas_supported"])
        gate_mode = str(gate["mode"])

        now = time.time()
        if op_id is not None:
            conn.execute(
                "DELETE FROM conversation_archive_ops WHERE user_id = ? AND created_at < ?",
                (user_id, now - OP_TTL_SECONDS),
            )
            existing = conn.execute(
                """SELECT conversation_id, archived, result_epoch, result_seq
                   FROM conversation_archive_ops
                   WHERE user_id = ? AND op_id = ?""",
                (user_id, op_id),
            ).fetchone()
            if existing is not None:
                if str(existing["conversation_id"]) != conversation_id or bool(existing["archived"]) != archived:
                    raise ValueError("op_id reused with different conversation or archive state")
                snap = _snapshot(conn, user_id, _revision(conn, user_id))
                snap["cas_supported"] = gate_enforced
                snap["cas_gate_mode"] = gate_mode
                if gate_enforced:
                    snap["item_rev"] = _item_rev(conn, user_id, conversation_id)
                    snap["item_revs"] = _item_revs(conn, user_id)
                snap["op_status"] = {
                    "op_id": op_id,
                    "status": "applied",
                    "conversation_id": conversation_id,
                    "archived": archived,
                    "epoch": str(existing["result_epoch"]),
                    "seq": int(existing["result_seq"]),
                    "replayed": True,
                    "retention_seconds": int(OP_TTL_SECONDS),
                    "retention_max_ops": MAX_OPS_PER_USER,
                }
                return False, snap

        if expected_item_rev is not None and not gate_enforced:
            raise ArchiveCasGateNotEnforced(gate_mode, gate["legacy_writer_detected_at"])

        owned = (
            conn.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, user_id),
            ).fetchone()
            is not None
        )
        if archived and not owned:
            return None

        current_item_rev = _item_rev(conn, user_id, conversation_id)
        if expected_item_rev is not None and expected_item_rev != current_item_rev:
            conflict_snap = _snapshot(conn, user_id, _revision(conn, user_id))
            conflict_snap["cas_supported"] = gate_enforced
            conflict_snap["cas_gate_mode"] = gate_mode
            conflict_snap["item_revs"] = _item_revs(conn, user_id)
            raise ArchiveItemRevisionConflict(
                conversation_id=conversation_id,
                expected_item_rev=expected_item_rev,
                current_item_rev=current_item_rev,
                snapshot_data=conflict_snap,
            )

        # Mark this SQLite write lock as an active v2 writer transaction so passive legacy-writer
        # detection triggers only trip on old write nodes touching `conversation_archives` directly.
        conn.execute("UPDATE conversation_archive_writer_gate SET active_v2_tx = 1 WHERE id = 1")
        try:
            revision = _revision(conn, user_id)
            if archived:
                if revision == _EMPTY:
                    revision = (uuid4().hex, 0)
                    conn.execute(
                        "INSERT INTO conversation_archive_revisions (user_id, epoch, seq) VALUES (?, ?, ?)",
                        (user_id, *revision),
                    )
                change = conn.execute(
                    """INSERT INTO conversation_archives (conversation_id, user_id, archived_seq)
                       VALUES (?, ?, ?) ON CONFLICT(conversation_id) DO NOTHING""",
                    (conversation_id, user_id, revision[1] + 1),
                )
            else:
                change = conn.execute(
                    "DELETE FROM conversation_archives WHERE conversation_id = ? AND user_id = ?",
                    (conversation_id, user_id),
                )

            changed = change.rowcount > 0
            if owned:
                conn.execute(
                    """INSERT INTO conversation_archive_item_versions (user_id, conversation_id, rev)
                       VALUES (?, ?, 1)
                       ON CONFLICT(user_id, conversation_id) DO UPDATE SET rev = rev + 1""",
                    (user_id, conversation_id),
                )
                post_item_rev = current_item_rev + 1
            else:
                post_item_rev = current_item_rev

            post_revision = _revision(conn, user_id)
            snap = _snapshot(conn, user_id, post_revision)

            if op_id is not None:
                conn.execute(
                    """INSERT INTO conversation_archive_ops
                           (user_id, op_id, conversation_id, archived, result_epoch, result_seq, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (user_id, op_id, conversation_id, 1 if archived else 0, post_revision[0], post_revision[1], now),
                )
                _prune_old_ops(conn, user_id, now)
                snap["op_status"] = {
                    "op_id": op_id,
                    "status": "applied",
                    "conversation_id": conversation_id,
                    "archived": archived,
                    "epoch": post_revision[0],
                    "seq": post_revision[1],
                    "item_rev": post_item_rev,
                    "replayed": False,
                    "retention_seconds": int(OP_TTL_SECONDS),
                    "retention_max_ops": MAX_OPS_PER_USER,
                }

            if op_id is not None or expected_item_rev is not None:
                snap["cas_supported"] = gate_enforced
                snap["cas_gate_mode"] = gate_mode
                if gate_enforced:
                    snap["item_rev"] = post_item_rev
                    snap["item_revs"] = _item_revs(conn, user_id)

            return changed, snap
        finally:
            conn.execute("UPDATE conversation_archive_writer_gate SET active_v2_tx = 0 WHERE id = 1")


def set_archived(user_id: str, conversation_id: str, archived: bool) -> bool | None:
    """Return None for an unowned archive target, else whether membership changed."""
    res = set_archived_with_snapshot(user_id, conversation_id, archived)
    return None if res is None else res[0]
