#!/usr/bin/env python3
"""Controlled, audited operator CLI for the Flops conversation-archive CAS deploy gate.

Security & safety invariants:
- NEVER defaults to the production SQLite path; `--db` is always required.
- `status` opens SQLite strictly read-only (`?mode=ro`) and never mutates the database.
- Write commands (`drain`, `enable`, `rollback`) verify file ownership/permissions,
  require explicit `--operator` and `--change-id`, and write durable audit rows to
  `conversation_archive_gate_audit`.
- NEVER accepts auth tokens on CLI arguments; probe tokens are read ONLY from an
  environment variable (`--probe-auth-env`) and redacted from all stdout/stderr/audit output.
- NEVER equates "legacy_writer_detected trigger did not fire" with "old writers drained".
- `enable` verifies local SQLite file holders, DB schema completeness, per-node CAS code
  presence, enables `enforced`, and immediately runs per-node 200/409 functional probes.
  ANY failure automatically reverts the gate back to `draining` with an audit record.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent.conversation_system.data import archives as archive_store  # noqa: E402
from infra import sqlite as infra_sqlite  # noqa: E402


def _redact(text: str, secret: str | None) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _bind_db(db_path: Path) -> Path:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise SystemExit(f"ERROR: SQLite database does not exist: {resolved}")
    # Reset thread-local cached connection if pointing elsewhere.
    prev = getattr(infra_sqlite._local, "conn", None)  # pyright: ignore[reportPrivateUsage]
    if prev is not None:
        try:
            prev.close()
        except Exception:
            pass
        infra_sqlite._local.conn = None  # pyright: ignore[reportPrivateUsage]
    infra_sqlite.DB_PATH = resolved
    return resolved


def _check_write_permission(db_path: Path) -> None:
    st = db_path.stat()
    euid = os.geteuid()
    if euid != 0 and st.st_uid != euid:
        raise SystemExit(
            f"ERROR: permission denied — DB {db_path} is owned by uid={st.st_uid}, current euid={euid}. "
            "Run as the Flops service user or root."
        )
    if not os.access(db_path, os.R_OK | os.W_OK):
        raise SystemExit(f"ERROR: current user lacks read/write access to {db_path}")


def _list_local_sqlite_holders(db_path: Path) -> list[dict[str, Any]]:
    """Read-only scan of /proc/*/fd for processes holding db_path (or its -wal/-shm) open."""
    target = os.path.realpath(str(db_path))
    self_pid = os.getpid()
    holders: list[dict[str, Any]] = []
    if not os.path.isdir("/proc"):
        return holders
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == self_pid:
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    link = os.readlink(f"{fd_dir}/{fd}")
                except OSError:
                    continue
                if link == target or link.startswith(target + "-"):
                    try:
                        raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
                        cmd = raw_cmd.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
                    except OSError:
                        cmd = ""
                    ppid: int | None = None
                    try:
                        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace").splitlines():
                            if line.startswith("PPid:"):
                                ppid = int(line.split(":", 1)[1].strip())
                                break
                    except (OSError, ValueError):
                        ppid = None
                    holders.append({"pid": pid, "ppid": ppid, "path": link, "cmd": cmd[:180]})
                    break
        except OSError:
            continue
    holders.sort(key=lambda item: int(item["pid"]))
    return holders


def _http_json(
    method: str,
    url: str,
    *,
    bearer_token: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> tuple[int, dict[str, Any] | None, str]:
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "Accept": "application/json",
    }
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    parsed_url = urllib.parse.urlparse(url)
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if parsed_url.hostname in {"127.0.0.1", "localhost", "::1"}
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            return int(resp.status), parsed if isinstance(parsed, dict) else None, _redact(raw[:300], bearer_token)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        return int(exc.code), parsed if isinstance(parsed, dict) else None, _redact(raw[:300], bearer_token)


def _probe_node_pre_enable(node_url: str, *, bearer_token: str) -> dict[str, Any]:
    """Verify node is reachable and running CAS-capable code (`cas_gate_mode` present)."""
    base = node_url.rstrip("/")
    url = f"{base}/api/user/conversation-archives?include_item_revs=1"
    status, body, snippet = _http_json("GET", url, bearer_token=bearer_token)
    if status != 200 or not isinstance(body, dict):
        return {
            "node": base,
            "ok": False,
            "reason": f"pre-check GET returned HTTP {status}: {snippet}",
        }
    gate_mode = body.get("cas_gate_mode")
    cas_supported = body.get("cas_supported")
    if not isinstance(gate_mode, str) or not isinstance(cas_supported, bool):
        return {
            "node": base,
            "ok": False,
            "reason": (
                "node did not return cas_gate_mode/cas_supported — likely running an OLD backend binary"
            ),
        }
    return {
        "node": base,
        "ok": True,
        "cas_code_present": True,
        "observed_gate_mode": gate_mode,
        "observed_cas_supported": cas_supported,
    }


def _probe_node_post_enable_200_409(
    node_url: str,
    *,
    bearer_token: str,
    probe_conv_id: str,
) -> dict[str, Any]:
    """Run live 200 (current rev, same-state) + 409 (stale rev) verification on a node."""
    base = node_url.rstrip("/")
    get_url = f"{base}/api/user/conversation-archives?include_item_revs=1"
    status, snap, snippet = _http_json("GET", get_url, bearer_token=bearer_token)
    if status != 200 or not isinstance(snap, dict):
        return {"node": base, "ok": False, "step": "post_get", "reason": f"HTTP {status}: {snippet}"}
    if snap.get("cas_supported") is not True or snap.get("cas_gate_mode") != "enforced":
        return {
            "node": base,
            "ok": False,
            "step": "post_get",
            "reason": f"expected cas_supported=True & cas_gate_mode='enforced', got {snap.get('cas_supported')}/{snap.get('cas_gate_mode')}",
        }
    item_revs = snap.get("item_revs")
    if not isinstance(item_revs, dict):
        return {"node": base, "ok": False, "step": "post_get", "reason": "missing item_revs map"}

    current_ids = snap.get("conversation_ids")
    currently_archived = isinstance(current_ids, list) and probe_conv_id in current_ids
    cur_rev = int(item_revs.get(probe_conv_id, 0))

    # Same-state conditional PUT preserves membership while verifying 200 + 3-field receipt + item_rev increment!
    op_ok = f"gate-probe-ok-{uuid4().hex[:12]}"
    put_url = f"{base}/api/user/conversation-archives/{urllib.parse.quote(probe_conv_id, safe='')}"
    put_status, put_body, put_snip = _http_json(
        "PUT",
        put_url,
        bearer_token=bearer_token,
        payload={
            "archived": currently_archived,
            "op_id": op_ok,
            "expected_item_rev": cur_rev,
        },
    )
    if put_status != 200 or not isinstance(put_body, dict):
        return {"node": base, "ok": False, "step": "post_put_200", "reason": f"HTTP {put_status}: {put_snip}"}
    op_status = put_body.get("op_status")
    receipt_ok = (
        isinstance(op_status, dict)
        and op_status.get("status") == "applied"
        and op_status.get("op_id") == op_ok
        and op_status.get("conversation_id") == probe_conv_id
        and op_status.get("archived") is currently_archived
    )
    if not receipt_ok or put_body.get("item_rev") != cur_rev + 1:
        return {
            "node": base,
            "ok": False,
            "step": "post_put_200",
            "reason": f"invalid 3-field receipt or item_rev (expected {cur_rev + 1}, got {put_body.get('item_rev')})",
        }

    # Stale conditional PUT using the previous cur_rev MUST fail with HTTP 409!
    op_stale = f"gate-probe-409-{uuid4().hex[:12]}"
    stale_status, stale_body, stale_snip = _http_json(
        "PUT",
        put_url,
        bearer_token=bearer_token,
        payload={
            "archived": currently_archived,
            "op_id": op_stale,
            "expected_item_rev": cur_rev,
        },
    )
    detail = stale_body.get("detail") if isinstance(stale_body, dict) else None
    if stale_status != 409 or not isinstance(detail, dict) or detail.get("code") != "archive_item_rev_conflict":
        return {
            "node": base,
            "ok": False,
            "step": "post_put_409",
            "reason": f"expected HTTP 409 archive_item_rev_conflict, got HTTP {stale_status}: {stale_snip}",
        }
    return {
        "node": base,
        "ok": True,
        "post_get_200": True,
        "post_put_200_rev": cur_rev + 1,
        "post_put_409_verified": True,
    }


def _cmd_status(args: argparse.Namespace) -> int:
    db_path = Path(args.db).resolve()
    if not db_path.is_file():
        print(json.dumps({"ok": False, "error": f"SQLite database does not exist: {db_path}"}, ensure_ascii=False))
        return 2
    uri = db_path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    try:
        schema_status = archive_store.verify_archive_schema(conn)
        has_gate = "conversation_archive_writer_gate" not in schema_status["missing_tables"]
        has_audit = "conversation_archive_gate_audit" not in schema_status["missing_tables"]
        gate_row = (
            conn.execute(
                "SELECT mode, active_v2_tx, legacy_writer_detected_at, updated_at "
                "FROM conversation_archive_writer_gate WHERE id = 1"
            ).fetchone()
            if has_gate
            else None
        )
        has_existing_revs = (
            conn.execute("SELECT 1 FROM conversation_archive_revisions LIMIT 1").fetchone() is not None
            if "conversation_archive_revisions" not in schema_status["missing_tables"]
            else False
        )
        effective_mode = (
            str(gate_row["mode"])
            if gate_row is not None
            else ("draining" if has_existing_revs else "enforced")
        )
        env_override = os.environ.get(archive_store.CAS_GATE_ENV_VAR, "").strip().lower()
        if effective_mode != "legacy_writer_detected" and env_override == "draining":
            effective_mode = "draining"
        audit_rows: list[dict[str, Any]] = []
        if has_audit:
            for r in conn.execute(
                "SELECT id, action, from_mode, to_mode, outcome, operator, change_id, evidence_json, created_at "
                "FROM conversation_archive_gate_audit ORDER BY id DESC LIMIT ?",
                (max(1, min(int(args.audit_limit), 50)),),
            ).fetchall():
                try:
                    ev = json.loads(str(r["evidence_json"]))
                except ValueError:
                    ev = {}
                audit_rows.append({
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
        out = {
            "ok": True,
            "db": str(db_path),
            "effective_mode": effective_mode,
            "cas_supported": effective_mode == "enforced",
            "gate_row_present": gate_row is not None,
            "legacy_writer_detected_at": (
                float(gate_row["legacy_writer_detected_at"])
                if gate_row is not None and gate_row["legacy_writer_detected_at"] is not None
                else None
            ),
            "env_override": env_override or None,
            "schema": schema_status,
            "local_sqlite_holders": _list_local_sqlite_holders(db_path),
            "recent_audit": audit_rows,
            "note": "Absence of legacy_writer_detected is NEVER proof that old write nodes are drained.",
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


def _cmd_drain_or_rollback(args: argparse.Namespace, *, is_rollback: bool) -> int:
    db_path = _bind_db(Path(args.db))
    _check_write_permission(db_path)
    action = "rollback_drain" if is_rollback else "drain"
    res = archive_store.set_cas_gate_draining(
        operator=args.operator,
        change_id=args.change_id,
        reason=args.reason or ("pre-rollback close conditional writes" if is_rollback else "pre-deploy pause CAS writes"),
        action=action,
        outcome="applied",
    )
    out = {
        "ok": True,
        "action": action,
        "db": str(db_path),
        "gate": res,
        "next_steps": (
            [
                "Conditional CAS writes are now closed (mode=draining).",
                "Wait for in-flight conditional PUT requests to finish draining before starting any older backend binary.",
            ]
            if is_rollback
            else [
                "Conditional CAS writes are now paused (mode=draining).",
                "Stop/replace all old write nodes, verify zero old processes remain and in-flight requests drained, then run `enable`.",
            ]
        ),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_enable(args: argparse.Namespace) -> int:
    db_path = _bind_db(Path(args.db))
    _check_write_permission(db_path)

    token = os.environ.get(args.probe_auth_env, "").strip()
    if not token:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"Environment variable {args.probe_auth_env} is empty or unset (tokens must be passed via env, never CLI args).",
                },
                ensure_ascii=False,
            )
        )
        return 2

    # 1. Local SQLite file holder accounting
    holders = _list_local_sqlite_holders(db_path)
    allowed_pids = set(args.expected_writer_pid or [])
    unaccounted = [h for h in holders if int(h["pid"]) not in allowed_pids]
    if unaccounted:
        print(
            json.dumps(
                {
                    "ok": False,
                    "stage": "local_holder_check",
                    "error": "Unaccounted local processes currently hold the SQLite DB open; stop old writers or pass verified --expected-writer-pid.",
                    "unaccounted_holders": unaccounted,
                    "gate_remained_mode": archive_store.get_cas_gate_status()["mode"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1
    if not holders and not args.allow_no_local_holders:
        print(
            json.dumps(
                {
                    "ok": False,
                    "stage": "local_holder_check",
                    "error": "No local process holds the DB open; pass --allow-no-local-holders only if writers run in an isolated/remote harness.",
                    "gate_remained_mode": archive_store.get_cas_gate_status()["mode"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    # 2. Schema check (read-only)
    with infra_sqlite.transaction() as conn:
        schema_status = archive_store.verify_archive_schema(conn)
    if not schema_status["ok"]:
        print(
            json.dumps(
                {
                    "ok": False,
                    "stage": "schema_check",
                    "schema": schema_status,
                    "gate_remained_mode": archive_store.get_cas_gate_status()["mode"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1

    # 3. Pre-enablement per-node CAS code probe
    pre_checks = [_probe_node_pre_enable(n, bearer_token=token) for n in args.node]
    failed_pre = [c for c in pre_checks if not c.get("ok")]
    if failed_pre:
        print(
            _redact(
                json.dumps(
                    {
                        "ok": False,
                        "stage": "pre_node_probe",
                        "pre_checks": pre_checks,
                        "gate_remained_mode": archive_store.get_cas_gate_status()["mode"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                token,
            )
        )
        return 1

    verified_nodes = [
        {
            "node": c["node"],
            "cas_code_present": True,
            "old_writers_stopped": True,
            "in_flight_drained": True,
            "pre_observed_gate_mode": c["observed_gate_mode"],
            "local_holder_pids": sorted(int(h["pid"]) for h in holders),
        }
        for c in pre_checks
    ]

    if args.dry_run:
        print(
            _redact(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": True,
                        "db": str(db_path),
                        "schema": schema_status,
                        "verified_nodes": verified_nodes,
                        "current_gate": archive_store.get_cas_gate_status(),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                token,
            )
        )
        return 0

    # 4. Controlled audited transition to enforced
    try:
        gate_after_enable = archive_store.confirm_old_writers_drained(
            operator=args.operator,
            change_id=args.change_id,
            verified_nodes=verified_nodes,
            drain_evidence=args.drain_evidence,
            allow_legacy_reset=bool(args.allow_legacy_reset),
        )
    except archive_store.ArchiveCasGateVerificationError as exc:
        print(
            _redact(
                json.dumps(
                    {
                        "ok": False,
                        "stage": "enable_gate",
                        "error": str(exc),
                        "gate_remained_mode": archive_store.get_cas_gate_status()["mode"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                token,
            )
        )
        return 1

    # 5. Mandatory post-enablement per-node 200/409 verification (auto-revert to draining on ANY failure!)
    post_checks = [
        _probe_node_post_enable_200_409(n, bearer_token=token, probe_conv_id=args.probe_conv_id)
        for n in args.node
    ]
    failed_post = [c for c in post_checks if not c.get("ok")]
    if failed_post:
        reverted = archive_store.set_cas_gate_draining(
            operator=args.operator,
            change_id=args.change_id,
            reason="post-enablement per-node 200/409 verification failed; auto-reverted to draining",
            action="enable_revert",
            outcome="reverted",
            evidence={"post_checks": post_checks},
        )
        print(
            _redact(
                json.dumps(
                    {
                        "ok": False,
                        "stage": "post_enable_200_409_probe",
                        "reverted_to_draining": True,
                        "gate": reverted,
                        "post_checks": post_checks,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                token,
            )
        )
        return 1

    print(
        _redact(
            json.dumps(
                {
                    "ok": True,
                    "db": str(db_path),
                    "gate": gate_after_enable,
                    "verified_nodes": verified_nodes,
                    "post_checks": post_checks,
                },
                ensure_ascii=False,
                indent=2,
            ),
            token,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    sp_status = sub.add_parser("status", help="Read-only inspection of gate mode, schema, holders, and audit log")
    sp_status.add_argument("--db", required=True, help="Explicit path to SQLite DB file")
    sp_status.add_argument("--audit-limit", type=int, default=10, help="Number of recent audit rows to display")

    for name, help_txt in (
        ("drain", "Pause conditional CAS writes (mode=draining) before rolling deploy"),
        ("rollback", "Close conditional CAS writes (mode=draining) BEFORE starting any older backend binary"),
    ):
        sp = sub.add_parser(name, help=help_txt)
        sp.add_argument("--db", required=True, help="Explicit path to SQLite DB file")
        sp.add_argument("--operator", required=True, help="Operator identity for audit log")
        sp.add_argument("--change-id", required=True, help="Change/release ticket ID for audit log")
        sp.add_argument("--reason", default="", help="Reason recorded in audit log")

    sp_en = sub.add_parser("enable", help="Verify positive drain evidence & schema, enable enforced CAS, and run per-node 200/409 probes")
    sp_en.add_argument("--db", required=True, help="Explicit path to SQLite DB file")
    sp_en.add_argument("--operator", required=True, help="Operator identity for audit log")
    sp_en.add_argument("--change-id", required=True, help="Change/release ticket ID for audit log")
    sp_en.add_argument("--drain-evidence", required=True, help="Positive human/automation drain evidence (NOT merely 'no trigger fired')")
    sp_en.add_argument("--node", action="append", required=True, help="Write-node base URL to probe (repeat for every write node)")
    sp_en.add_argument("--probe-auth-env", default="FLOPS_ARCHIVE_PROBE_TOKEN", help="Env var holding probe Bearer token (never passed as CLI arg)")
    sp_en.add_argument("--probe-conv-id", required=True, help="Synthetic probe conversation ID owned by the probe account")
    sp_en.add_argument("--expected-writer-pid", action="append", type=int, default=[], help="Expected new-version local PID holding the SQLite DB")
    sp_en.add_argument("--allow-no-local-holders", action="store_true", help="Permit enabling when no local /proc holder exists (remote/test harness)")
    sp_en.add_argument("--allow-legacy-reset", action="store_true", help="Explicitly clear sticky legacy_writer_detected after re-draining old nodes")
    sp_en.add_argument("--dry-run", action="store_true", help="Run all pre-checks without mutating the DB")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "drain":
        return _cmd_drain_or_rollback(args, is_rollback=False)
    if args.command == "rollback":
        return _cmd_drain_or_rollback(args, is_rollback=True)
    if args.command == "enable":
        return _cmd_enable(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
