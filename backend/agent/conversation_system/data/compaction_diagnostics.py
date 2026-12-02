"""Content-free diagnostics for logical context-compaction tasks.

One row is one product-level compaction task.  Recursive summary requests and
provider retries never create extra denominator rows.  This table intentionally
stores no prompt, message, summary, exception text, API credential, or wire body.
Diagnostic write failures are handled by the orchestration layer and must never
change the compaction result.
"""
from __future__ import annotations

import json
import os
import stat
import sqlite3
import threading
import time
from typing import Any

from infra.paths import logs_dir
from infra.sqlite import get_conn, transaction


TABLE_NAME = "context_compaction_tasks"
SCHEMA_VERSION = 2

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS context_compaction_tasks (
        task_id             TEXT PRIMARY KEY,
        schema_version      INTEGER NOT NULL,
        conversation_id     TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        request_id          TEXT NOT NULL,
        trigger_kind        TEXT NOT NULL,
        trigger_reason      TEXT NOT NULL,
        model               TEXT NOT NULL,
        started_at          REAL NOT NULL,
        finished_at         REAL,
        outcome             TEXT NOT NULL,
        failure_reason      TEXT,
        initial_overflow    INTEGER NOT NULL DEFAULT 0,
        model_calls         INTEGER NOT NULL DEFAULT 0,
        segmented_calls     INTEGER NOT NULL DEFAULT 0,
        split_events        INTEGER NOT NULL DEFAULT 0,
        max_depth           INTEGER NOT NULL DEFAULT 0,
        diagnostics_json    TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_context_compaction_tasks_started ON context_compaction_tasks(started_at)",
    "CREATE INDEX IF NOT EXISTS idx_context_compaction_tasks_frequency ON context_compaction_tasks(trigger_kind, outcome, initial_overflow)",
    "CREATE INDEX IF NOT EXISTS idx_context_compaction_tasks_conv_id ON context_compaction_tasks(conversation_id)",
)

_schema_lock = threading.Lock()
_schema_ready = False


def init_schema() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with transaction(immediate=True) as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(context_compaction_tasks)")}
            if "diagnostics_json" not in columns:
                conn.execute("ALTER TABLE context_compaction_tasks ADD COLUMN diagnostics_json TEXT")
        _schema_ready = True


def start_task(
    *,
    task_id: str,
    conversation_id: str,
    request_id: str,
    trigger_kind: str,
    trigger_reason: str,
    model: str,
    started_at: float,
) -> None:
    init_schema()
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO context_compaction_tasks(
                task_id, schema_version, conversation_id, request_id,
                trigger_kind, trigger_reason, model, started_at, outcome
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(task_id) DO NOTHING
            """,
            (
                task_id,
                SCHEMA_VERSION,
                conversation_id,
                request_id,
                trigger_kind,
                trigger_reason,
                model,
                started_at,
                "running",
            ),
        )


def finish_task(
    *,
    task_id: str,
    conversation_id: str,
    request_id: str,
    trigger_kind: str,
    trigger_reason: str,
    model: str,
    started_at: float,
    outcome: str,
    failure_reason: str | None,
    initial_overflow: bool,
    model_calls: int,
    segmented_calls: int,
    split_events: int,
    max_depth: int,
    finished_at: float | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> None:
    """Finish one row, inserting it if the best-effort start write was lost."""
    init_schema()
    done_at = time.time() if finished_at is None else float(finished_at)
    values = (
        task_id,
        SCHEMA_VERSION,
        conversation_id,
        request_id,
        trigger_kind,
        trigger_reason,
        model,
        float(started_at),
        done_at,
        outcome,
        failure_reason,
        int(bool(initial_overflow)),
        max(0, int(model_calls)),
        max(0, int(segmented_calls)),
        max(0, int(split_events)),
        max(0, int(max_depth)),
        json.dumps(diagnostics, separators=(",", ":")) if diagnostics is not None else None,
    )
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO context_compaction_tasks(
                task_id, schema_version, conversation_id, request_id,
                trigger_kind, trigger_reason, model, started_at, finished_at,
                outcome, failure_reason, initial_overflow, model_calls,
                segmented_calls, split_events, max_depth, diagnostics_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(task_id) DO UPDATE SET
                schema_version=excluded.schema_version,
                finished_at=excluded.finished_at,
                outcome=excluded.outcome,
                failure_reason=excluded.failure_reason,
                initial_overflow=excluded.initial_overflow,
                model_calls=excluded.model_calls,
                segmented_calls=excluded.segmented_calls,
                split_events=excluded.split_events,
                max_depth=excluded.max_depth,
                diagnostics_json=excluded.diagnostics_json
            """,
            values,
        )



def append_failed_summary_log(report: dict[str, Any]) -> None:
    """Append an already encrypted diagnostic to the durable operator log."""
    payload = (json.dumps(report, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    path = logs_dir() / "failed-compaction-summaries.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise PermissionError("unsafe failed-compaction-summary log permissions")
        if os.write(fd, payload) != len(payload):
            raise OSError("short failed-compaction-summary log write")
    finally:
        os.close(fd)

def get_task(task_id: str) -> dict[str, Any] | None:
    """Read one content-free row; primarily used by isolated regression tests."""
    init_schema()
    row = get_conn().execute(
        "SELECT * FROM context_compaction_tasks WHERE task_id=?", (task_id,)
    ).fetchone()
    return dict(row) if isinstance(row, sqlite3.Row) else None


def get_request_task(conversation_id: str, request_id: str) -> dict[str, Any] | None:
    """Resolve one manual logical request without exposing any conversation data."""
    init_schema()
    row = get_conn().execute(
        """SELECT * FROM context_compaction_tasks
             WHERE conversation_id=? AND request_id=? AND trigger_kind='manual'
             ORDER BY started_at DESC, task_id DESC LIMIT 1""",
        (conversation_id, request_id),
    ).fetchone()
    return dict(row) if isinstance(row, sqlite3.Row) else None


def list_tasks(conversation_id: str) -> list[dict[str, Any]]:
    """Chronological task rows for one conversation, with no message content."""
    init_schema()
    rows = get_conn().execute(
        "SELECT * FROM context_compaction_tasks WHERE conversation_id=? ORDER BY started_at, task_id",
        (conversation_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def latest_manual_task(conversation_id: str) -> dict[str, Any] | None:
    """Return the latest completed-or-running manual task for status recovery.

    ``finished_at`` wins over ``started_at`` so a duplicate conflict that
    finishes while the original task is still running cannot permanently hide
    the original task's later terminal result.
    """
    init_schema()
    row = get_conn().execute(
        """
        SELECT * FROM context_compaction_tasks
         WHERE conversation_id=?
           AND trigger_kind='manual'
           AND trigger_reason='manual_compaction'
         ORDER BY COALESCE(finished_at, started_at) DESC,
                  started_at DESC,
                  task_id DESC
         LIMIT 1
        """,
        (conversation_id,),
    ).fetchone()
    return dict(row) if isinstance(row, sqlite3.Row) else None


init_schema()
