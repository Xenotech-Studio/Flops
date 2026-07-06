"""FlowBase data-access layer over the isolated ``flowbase.db``.

Layout (all in one SQLite file, fully decoupled from flops.sqlite / Redis / Yjs):

  * System/metadata tables — ``flowbases``, ``flowbase_tables``,
    ``flowbase_views``, ``flowbase_changesets``, ``flowbase_catalog``.
  * Per-Table physical tables — ``records_{table_id}`` created on demand. Rows
    store sparse cells in a single JSON1 ``data`` column keyed by field id, so a
    schema change (add/rename/drop field) is metadata-only — no dynamic DDL on
    the hot path, and column names can't carry SQL.

Every id interpolated into SQL (``records_{table_id}``, ``$.field_001`` JSON
paths) is validated first (``db.safe_id`` / ``schema`` field-id regex). Every
filter/sort *value* is parameter-bound.
"""
from __future__ import annotations

import json
import threading
from datetime import date, timedelta
from typing import Any, Optional

from flowbase_system import formula as _formula
from flowbase_system import schema as _schema
from flowbase_system import series as _series
from flowbase_system.db import (
    get_conn,
    new_id,
    now_iso,
    records_table,
    safe_id,
    transaction,
)

# ── schema bootstrap ────────────────────────────────────────────────────────

_SYSTEM_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS flowbases (
        id                TEXT PRIMARY KEY,
        name              TEXT NOT NULL,
        description       TEXT,
        owner_user_id     TEXT NOT NULL,
        flowdoc_item_id   TEXT,
        status            TEXT NOT NULL DEFAULT 'active',
        config_json       TEXT NOT NULL DEFAULT '{}',
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        deleted_at        TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fb_owner ON flowbases(owner_user_id, deleted_at)",
    "CREATE INDEX IF NOT EXISTS idx_fb_flowdoc ON flowbases(flowdoc_item_id)",
    """
    CREATE TABLE IF NOT EXISTS flowbase_tables (
        id           TEXT PRIMARY KEY,
        base_id      TEXT NOT NULL,
        name         TEXT NOT NULL,
        schema_json  TEXT NOT NULL DEFAULT '[]',
        row_count    INTEGER NOT NULL DEFAULT 0,
        status       TEXT NOT NULL DEFAULT 'active',
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        deleted_at   TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fbt_base ON flowbase_tables(base_id, deleted_at)",
    """
    CREATE TABLE IF NOT EXISTS flowbase_views (
        id           TEXT PRIMARY KEY,
        base_id      TEXT NOT NULL,
        table_id     TEXT NOT NULL,
        name         TEXT NOT NULL,
        type         TEXT NOT NULL DEFAULT 'grid',
        config_json  TEXT NOT NULL DEFAULT '{}',
        is_default   INTEGER NOT NULL DEFAULT 0,
        sort_order   INTEGER NOT NULL DEFAULT 0,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fbv_table ON flowbase_views(base_id, table_id, sort_order)",
    """
    CREATE TABLE IF NOT EXISTS flowbase_dashboards (
        id           TEXT PRIMARY KEY,
        base_id      TEXT NOT NULL,
        name         TEXT NOT NULL,
        config_json  TEXT NOT NULL DEFAULT '{}',
        sort_order   INTEGER NOT NULL DEFAULT 0,
        status       TEXT NOT NULL DEFAULT 'active',
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        deleted_at   TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fbd_base ON flowbase_dashboards(base_id, deleted_at, sort_order)",
    """
    CREATE TABLE IF NOT EXISTS flowbase_apps (
        id           TEXT PRIMARY KEY,
        base_id      TEXT NOT NULL,
        name         TEXT NOT NULL,
        config_json  TEXT NOT NULL DEFAULT '{}',
        sort_order   INTEGER NOT NULL DEFAULT 0,
        status       TEXT NOT NULL DEFAULT 'active',
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        deleted_at   TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fba_base ON flowbase_apps(base_id, deleted_at, sort_order)",
    """
    CREATE TABLE IF NOT EXISTS flowbase_changesets (
        id              TEXT PRIMARY KEY,
        base_id         TEXT NOT NULL,
        table_id        TEXT,
        operation       TEXT NOT NULL,
        changeset_json  TEXT NOT NULL DEFAULT '{}',
        created_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fbc_base ON flowbase_changesets(base_id, created_at)",
    """
    CREATE TABLE IF NOT EXISTS flowbase_catalog (
        base_id           TEXT NOT NULL,
        table_id          TEXT NOT NULL,
        name              TEXT,
        owner_agent       TEXT,
        purpose           TEXT,
        source_task_id    TEXT,
        last_accessed_at  TEXT,
        row_count         INTEGER NOT NULL DEFAULT 0,
        status            TEXT NOT NULL DEFAULT 'active',
        PRIMARY KEY (base_id, table_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fbcat_agent ON flowbase_catalog(owner_agent)",
)

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent system-table bootstrap. Called at module import; safe to call
    again after pointing ``db.DB_PATH`` at a fresh file (tests)."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in _SYSTEM_SCHEMA:
            conn.execute(stmt)
        _migrate_bases(conn)
        _migrate_views(conn)
        _migrate_dashboards(conn)
        _schema_ready = True


def _migrate_bases(conn: Any) -> None:
    """Idempotent migration for ``flowbases``: add ``config_json`` to DBs created
    before Bases carried a config blob (holds e.g. the sidebar ``entry_order``)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(flowbases)").fetchall()}
    if "config_json" not in cols:
        conn.execute("ALTER TABLE flowbases ADD COLUMN config_json TEXT NOT NULL DEFAULT '{}'")


def _migrate_views(conn: Any) -> None:
    """Idempotent migration for the ``flowbase_views`` table:

      * add ``is_default`` / ``sort_order`` columns to DBs created before views
        carried layout metadata (``CREATE TABLE IF NOT EXISTS`` never alters an
        existing table);
      * backfill a default ``grid`` view for any live Table that has none, so
        every Table satisfies the "at least one view" invariant regardless of
        when it was created.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(flowbase_views)").fetchall()}
    if "is_default" not in cols:
        conn.execute("ALTER TABLE flowbase_views ADD COLUMN is_default INTEGER NOT NULL DEFAULT 0")
    if "sort_order" not in cols:
        conn.execute("ALTER TABLE flowbase_views ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
    # normalize any legacy 'table' type rows written before the grid/kanban/calendar rename
    conn.execute("UPDATE flowbase_views SET type = 'grid' WHERE type = 'table'")
    for t in conn.execute(
        "SELECT id, base_id FROM flowbase_tables WHERE deleted_at IS NULL"
    ).fetchall():
        has = conn.execute(
            "SELECT 1 FROM flowbase_views WHERE table_id = ? LIMIT 1", (t["id"],)
        ).fetchone()
        if not has:
            _insert_view(conn, t["base_id"], t["id"], "表格", "grid", is_default=True, sort_order=0)


def _migrate_dashboards(conn: Any) -> None:
    """Idempotent migration for ``flowbase_dashboards``. The table is created by
    ``_SYSTEM_SCHEMA`` via ``CREATE TABLE IF NOT EXISTS`` — which never *alters* an
    existing table — so any DB that already carries an earlier-shaped dashboards
    table needs its newer columns back-filled here. Each add is guarded by a
    ``PRAGMA table_info`` check so a re-run on an up-to-date DB is a no-op."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(flowbase_dashboards)").fetchall()}
    if not cols:
        return  # table absent → CREATE TABLE IF NOT EXISTS already made the full shape
    if "sort_order" not in cols:
        conn.execute("ALTER TABLE flowbase_dashboards ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
    if "status" not in cols:
        conn.execute("ALTER TABLE flowbase_dashboards ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
    if "deleted_at" not in cols:
        conn.execute("ALTER TABLE flowbase_dashboards ADD COLUMN deleted_at TEXT")
    if "config_json" not in cols:
        conn.execute("ALTER TABLE flowbase_dashboards ADD COLUMN config_json TEXT NOT NULL DEFAULT '{}'")


# ── shared helpers ──────────────────────────────────────────────────────────

_BUILTIN_ROW_COLS = ("row_id", "row_order", "created_at", "updated_at")
_FILTER_OPS = frozenset(
    {"eq", "ne", "gt", "gte", "lt", "lte", "contains", "startswith", "in", "is_null", "not_null"}
)
_ROWS_MAX = 1000  # max rows accepted in a single insert/query call

# ── anti-abuse quotas (Agent can create tables / insert rows unbounded) ──────
# A single Base may hold at most this many live Tables; a single Table at most
# this many live rows. Both are hard caps — crossing them raises a ValueError
# surfaced to the caller as a 400, never a silent truncation.
_TABLES_PER_BASE_MAX = 50
_ROWS_PER_TABLE_MAX = 100_000

# aggregation functions allowed in query-time group-by (read-only)
_AGG_FUNCS = frozenset({"sum", "avg", "count", "min", "max"})



def _base_row_to_dict(row: Any) -> dict[str, Any]:
    try:
        cfg = json.loads(row["config_json"] or "{}")
    except (json.JSONDecodeError, IndexError, KeyError):
        cfg = {}
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "owner_user_id": row["owner_user_id"],
        "flowdoc_item_id": row["flowdoc_item_id"],
        "status": row["status"],
        "config": cfg if isinstance(cfg, dict) else {},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }


def _table_row_to_dict(row: Any) -> dict[str, Any]:
    try:
        sch = json.loads(row["schema_json"] or "[]")
    except json.JSONDecodeError:
        sch = []
    return {
        "id": row["id"],
        "base_id": row["base_id"],
        "name": row["name"],
        "schema": sch if isinstance(sch, list) else [],
        "row_count": int(row["row_count"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }


def _log_changeset(conn: Any, base_id: str, table_id: Optional[str], operation: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO flowbase_changesets (id, base_id, table_id, operation, changeset_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (new_id(), base_id, table_id, operation, json.dumps(payload, ensure_ascii=False), now_iso()),
    )


# ── bases ───────────────────────────────────────────────────────────────────

def create_base(owner_user_id: str, name: str, description: str = "", flowdoc_item_id: Optional[str] = None) -> dict:
    if not owner_user_id:
        raise ValueError("owner_user_id required")
    base_id = new_id()
    ts = now_iso()
    with transaction() as conn:
        conn.execute(
            "INSERT INTO flowbases (id, name, description, owner_user_id, flowdoc_item_id, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
            (base_id, name.strip() or "未命名 Base", description or "", owner_user_id, flowdoc_item_id, ts, ts),
        )
        _log_changeset(conn, base_id, None, "create_base", {"name": name})
        row = conn.execute("SELECT * FROM flowbases WHERE id = ?", (base_id,)).fetchone()
    return _base_row_to_dict(row)


def set_base_flowdoc_item(base_id: str, flowdoc_item_id: Optional[str]) -> None:
    with transaction() as conn:
        conn.execute(
            "UPDATE flowbases SET flowdoc_item_id = ?, updated_at = ? WHERE id = ?",
            (flowdoc_item_id, now_iso(), base_id),
        )


def patch_base_config(base_id: str, updates: dict) -> dict:
    """Shallow-merge ``updates`` into the Base's ``config`` blob (used for the
    sidebar ``entry_order`` etc.). ``updates`` must be a JSON object."""
    if not isinstance(updates, dict):
        raise ValueError("config updates must be an object")
    ts = now_iso()
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM flowbases WHERE id = ? AND deleted_at IS NULL", (base_id,)
        ).fetchone()
        if not row:
            raise LookupError("base not found")
        try:
            cfg = json.loads(row["config_json"] or "{}")
            if not isinstance(cfg, dict):
                cfg = {}
        except json.JSONDecodeError:
            cfg = {}
        cfg.update(updates)
        conn.execute(
            "UPDATE flowbases SET config_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(cfg, ensure_ascii=False), ts, base_id),
        )
        out = conn.execute("SELECT * FROM flowbases WHERE id = ?", (base_id,)).fetchone()
    return _base_row_to_dict(out)


def list_bases(owner_user_id: str, include_deleted: bool = False) -> list[dict]:
    conn = get_conn()
    sql = "SELECT * FROM flowbases WHERE owner_user_id = ?"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    sql += " ORDER BY updated_at DESC"
    return [_base_row_to_dict(r) for r in conn.execute(sql, (owner_user_id,)).fetchall()]


def get_base(base_id: str, owner_user_id: Optional[str] = None, include_deleted: bool = False) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM flowbases WHERE id = ?", (base_id,)).fetchone()
    if not row:
        return None
    d = _base_row_to_dict(row)
    if owner_user_id is not None and d["owner_user_id"] != owner_user_id:
        return None
    if d["deleted_at"] and not include_deleted:
        return None
    return d


def get_base_by_flowdoc_item(flowdoc_item_id: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM flowbases WHERE flowdoc_item_id = ? AND deleted_at IS NULL", (flowdoc_item_id,)
    ).fetchone()
    return _base_row_to_dict(row) if row else None


def soft_delete_base(base_id: str) -> bool:
    """Soft-delete Base + cascade soft-delete its Tables (30-day recovery window;
    physical ``records_{}`` tables are retained until GC drops them)."""
    ts = now_iso()
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE flowbases SET deleted_at = ?, status = 'deleted', updated_at = ? WHERE id = ? AND deleted_at IS NULL",
            (ts, ts, base_id),
        )
        if cur.rowcount == 0:
            return False
        conn.execute(
            "UPDATE flowbase_tables SET deleted_at = ?, status = 'deleted', updated_at = ? "
            "WHERE base_id = ? AND deleted_at IS NULL",
            (ts, ts, base_id),
        )
        conn.execute("UPDATE flowbase_catalog SET status = 'deleted' WHERE base_id = ?", (base_id,))
        conn.execute("DELETE FROM flowbase_views WHERE base_id = ?", (base_id,))
        conn.execute(
            "UPDATE flowbase_dashboards SET deleted_at = ?, status = 'deleted', updated_at = ? "
            "WHERE base_id = ? AND deleted_at IS NULL",
            (ts, ts, base_id),
        )
        _log_changeset(conn, base_id, None, "soft_delete_base", {"deleted_at": ts})
    return True


# ── tables ──────────────────────────────────────────────────────────────────

def create_table(
    base_id: str,
    name: str,
    fields: Any = None,
    *,
    owner_agent: Optional[str] = None,
    purpose: Optional[str] = None,
    source_task_id: Optional[str] = None,
) -> dict:
    """Create a Table + its physical ``records_{table_id}`` (JSON1 data column)."""
    sch = _schema.validate_schema(fields)
    table_id = new_id()
    safe_id(table_id, kind="table_id")  # generated hex — assert before DDL
    phys = records_table(table_id)
    ts = now_iso()
    with transaction() as conn:
        n_tables = conn.execute(
            "SELECT COUNT(*) AS c FROM flowbase_tables WHERE base_id = ? AND deleted_at IS NULL",
            (base_id,),
        ).fetchone()["c"]
        if n_tables >= _TABLES_PER_BASE_MAX:
            raise ValueError(
                f"table quota exceeded: a Base may hold at most {_TABLES_PER_BASE_MAX} tables "
                f"(this Base already has {n_tables})"
            )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {phys} (
                row_id      TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
                base_id     TEXT NOT NULL,
                table_id    TEXT NOT NULL,
                data        TEXT NOT NULL DEFAULT '{{}}',
                row_order   INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
                deleted_at  TEXT
            )
            """
        )
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{phys}_live ON {phys}(deleted_at, row_order)")
        conn.execute(
            "INSERT INTO flowbase_tables (id, base_id, name, schema_json, row_count, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 0, 'active', ?, ?)",
            (table_id, base_id, name.strip() or "未命名表", json.dumps(sch, ensure_ascii=False), ts, ts),
        )
        conn.execute(
            "INSERT INTO flowbase_catalog (base_id, table_id, name, owner_agent, purpose, source_task_id, "
            "last_accessed_at, row_count, status) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'active')",
            (base_id, table_id, name, owner_agent, purpose, source_task_id, ts),
        )
        # every Table starts with one default grid view (matches Feishu's
        # ``default_view_name`` — a Table always has at least one view)
        _insert_view(conn, base_id, table_id, "表格", "grid", is_default=True, sort_order=0)
        _log_changeset(conn, base_id, table_id, "create_table", {"name": name, "schema": sch})
        row = conn.execute("SELECT * FROM flowbase_tables WHERE id = ?", (table_id,)).fetchone()
    return _table_row_to_dict(row)


def list_tables(base_id: str, include_deleted: bool = False) -> list[dict]:
    conn = get_conn()
    sql = "SELECT * FROM flowbase_tables WHERE base_id = ?"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    sql += " ORDER BY created_at ASC"
    return [_table_row_to_dict(r) for r in conn.execute(sql, (base_id,)).fetchall()]


def get_table(base_id: str, table_id: str, include_deleted: bool = False) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM flowbase_tables WHERE id = ? AND base_id = ?", (table_id, base_id)
    ).fetchone()
    if not row:
        return None
    d = _table_row_to_dict(row)
    if d["deleted_at"] and not include_deleted:
        return None
    return d


def patch_table(base_id: str, table_id: str, name: str) -> dict:
    """Rename a Table. ``name`` must be non-empty after trimming."""
    nm = str(name or "").strip()
    if not nm:
        raise ValueError("name cannot be empty")
    ts = now_iso()
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE flowbase_tables SET name = ?, updated_at = ? "
            "WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            (nm, ts, table_id, base_id),
        )
        if cur.rowcount == 0:
            raise LookupError("table not found")
        out = conn.execute("SELECT * FROM flowbase_tables WHERE id = ?", (table_id,)).fetchone()
    return _table_row_to_dict(out)


def alter_schema(base_id: str, table_id: str, operations: list[dict]) -> dict:
    """Apply add/rename/delete/update field operations. Metadata-only — the
    physical ``data`` JSON is left as-is (dropped fields' cells become orphan
    keys, ignored by reads). ``operations`` is a list of:

      {"op": "add",     "field": {name,type,options}, "index"?: int}
      {"op": "rename",  "field_id": "field_001", "name": "New"}
      {"op": "update",  "field_id": "field_001", "type"?: ..., "options"?: ...}
      {"op": "delete",  "field_id": "field_001"}
      {"op": "reorder", "field_ids": ["field_003", "field_001", ...]}

    ``add`` appends at the end unless ``index`` is given, in which case the new
    field is inserted at that position (0 = leftmost). ``reorder`` reorders the
    whole schema; ``field_ids`` must be a permutation of the existing field ids.
    """
    if not isinstance(operations, list) or not operations:
        raise ValueError("operations must be a non-empty list")
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM flowbase_tables WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            (table_id, base_id),
        ).fetchone()
        if not row:
            raise LookupError("table not found")
        sch: list[dict] = json.loads(row["schema_json"] or "[]")
        for op in operations:
            action = str(op.get("op") or "").strip()
            if action == "add":
                new_field = _schema.validate_field_def(op.get("field") or {}, existing=sch)
                idx = op.get("index")
                if idx is None:
                    sch.append(new_field)
                else:
                    try:
                        idx = int(idx)
                    except (TypeError, ValueError):
                        raise ValueError("index must be an integer")
                    sch.insert(max(0, min(idx, len(sch))), new_field)
            elif action == "reorder":
                order_ids = op.get("field_ids")
                if not isinstance(order_ids, list) or not order_ids:
                    raise ValueError("reorder requires a non-empty field_ids list")
                cur_ids = [f["id"] for f in sch]
                if sorted(order_ids) != sorted(cur_ids):
                    raise ValueError("reorder field_ids must be a permutation of existing fields")
                by_id = {f["id"]: f for f in sch}
                sch = [by_id[fid] for fid in order_ids]
            elif action in ("rename", "update"):
                fid = op.get("field_id")
                target = _schema.field_by_id(sch, fid)
                if target is None:
                    raise ValueError(f"field not found: {fid!r}")
                if "name" in op and op["name"] is not None:
                    new_name = str(op["name"]).strip()
                    if not new_name:
                        raise ValueError("name cannot be empty")
                    old_name = target["name"]
                    target["name"] = new_name
                    if new_name != old_name:
                        # keep formula expressions valid: they reference fields by
                        # display name in braces, so a rename must rewrite them.
                        _rewrite_formula_refs(sch, old_name, new_name)
                if op.get("type") is not None:
                    t = str(op["type"]).strip()
                    if t not in _schema.FIELD_TYPES:
                        raise ValueError(f"unsupported field type: {t!r}")
                    target["type"] = t
                if op.get("options") is not None:
                    if not isinstance(op["options"], dict):
                        raise ValueError("options must be an object")
                    target["options"] = op["options"]
            elif action == "delete":
                fid = op.get("field_id")
                if _schema.field_by_id(sch, fid) is None:
                    raise ValueError(f"field not found: {fid!r}")
                # block deletion of a field that a formula still depends on
                for f in sch:
                    if f.get("id") == fid or f.get("type") != "formula":
                        continue
                    if fid in ((f.get("options") or {}).get("depends_on") or []):
                        raise ValueError(
                            f"无法删除该字段：公式字段「{f['name']}」依赖它，请先删除或修改该公式"
                        )
                sch = [f for f in sch if f.get("id") != fid]
            else:
                raise ValueError(f"unsupported alter op: {action!r}")
        # reject duplicate display names produced by the batch
        names = [f["name"].lower() for f in sch]
        if len(names) != len(set(names)):
            raise ValueError("alter would create duplicate field names")
        # (re)derive formula depends_on / is_aggregate against the final field set
        # and reject dependency cycles (raises FormulaError -> ValueError subclass)
        _schema.finalize_formula_fields(sch)
        ts = now_iso()
        conn.execute(
            "UPDATE flowbase_tables SET schema_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(sch, ensure_ascii=False), ts, table_id),
        )
        # materialize formula columns for the new/changed definitions across the table
        if any(f.get("type") == "formula" for f in sch):
            _recompute_formulas(conn, base_id, table_id, sch, records_table(table_id), touched_row_ids=None)
        _log_changeset(conn, base_id, table_id, "alter_schema", {"operations": operations, "schema": sch})
        out = conn.execute("SELECT * FROM flowbase_tables WHERE id = ?", (table_id,)).fetchone()
    return _table_row_to_dict(out)


def copy_field(base_id: str, table_id: str, field_id: str) -> dict:
    """Duplicate a field — schema *and* cell data — inserted right after the
    source field. The copy gets a fresh id, a unique ``"<name> 副本"`` name, and
    the source's type/options. Formula copies re-derive deps and are recomputed
    (their cell values are materialized, not copied)."""
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM flowbase_tables WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            (table_id, base_id),
        ).fetchone()
        if not row:
            raise LookupError("table not found")
        sch: list[dict] = json.loads(row["schema_json"] or "[]")
        src = _schema.field_by_id(sch, field_id)
        if src is None:
            raise ValueError(f"field not found: {field_id!r}")
        idx = next(i for i, f in enumerate(sch) if f["id"] == field_id)
        # unique display name: "<name> 副本", "<name> 副本2", ...
        existing = {f["name"] for f in sch}
        base_name = f"{src['name']} 副本"
        new_name, n = base_name, 2
        while new_name in existing:
            new_name, n = f"{base_name}{n}", n + 1
        new_field = _schema.validate_field_def(
            {
                "name": new_name,
                "type": src["type"],
                "options": json.loads(json.dumps(src.get("options") or {})),
            },
            existing=sch,
        )
        new_fid = new_field["id"]
        sch.insert(idx + 1, new_field)
        _schema.finalize_formula_fields(sch)
        ts = now_iso()
        conn.execute(
            "UPDATE flowbase_tables SET schema_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(sch, ensure_ascii=False), ts, table_id),
        )
        phys = records_table(table_id)
        # copy stored cell values (formula columns are materialized by recompute)
        if src["type"] != "formula":
            live = conn.execute(
                f"SELECT row_id, data FROM {phys} WHERE deleted_at IS NULL"
            ).fetchall()
            for r in live:
                data = json.loads(r["data"] or "{}")
                if field_id in data:
                    data[new_fid] = data[field_id]
                    conn.execute(
                        f"UPDATE {phys} SET data = ?, updated_at = ? WHERE row_id = ?",
                        (json.dumps(data, ensure_ascii=False), ts, r["row_id"]),
                    )
        if any(f.get("type") == "formula" for f in sch):
            _recompute_formulas(conn, base_id, table_id, sch, phys, touched_row_ids=None)
        _log_changeset(conn, base_id, table_id, "copy_field", {"src": field_id, "new": new_fid})
        out = conn.execute("SELECT * FROM flowbase_tables WHERE id = ?", (table_id,)).fetchone()
    return _table_row_to_dict(out)


def soft_delete_table(base_id: str, table_id: str) -> bool:
    """Soft-delete Table (mark deleted_at). Physical ``records_{}`` retained for
    the 30-day window; GC (out of Phase 0 scope) DROPs it after expiry."""
    ts = now_iso()
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE flowbase_tables SET deleted_at = ?, status = 'deleted', updated_at = ? "
            "WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            (ts, ts, table_id, base_id),
        )
        if cur.rowcount == 0:
            return False
        conn.execute(
            "UPDATE flowbase_catalog SET status = 'deleted' WHERE base_id = ? AND table_id = ?",
            (base_id, table_id),
        )
        conn.execute(
            "DELETE FROM flowbase_views WHERE base_id = ? AND table_id = ?", (base_id, table_id)
        )
        _log_changeset(conn, base_id, table_id, "soft_delete_table", {"deleted_at": ts})
    return True


# ── views ─────────────────────────────────────────────────────────────────────
# A view stores only the *way data is looked at* — filter / sort / grouping /
# field visibility / per-type layout — never the rows themselves. All views of a
# Table read the same physical ``records_{table_id}``, so editing data through one
# view is instantly reflected in every other. Config lives in the ``config_json``
# blob (Feishu-style ``property``): forward-compatible, so a new view type needs
# no schema migration. Every Table keeps at least one view (a default ``grid``);
# the last view of a Table cannot be deleted.
_VIEWS_PER_TABLE_MAX = 200  # matches Feishu Bitable's per-table view cap
_VIEW_TYPES = frozenset({"grid", "kanban", "calendar"})
_VIEW_DEFAULT_NAME = {"grid": "表格", "kanban": "看板", "calendar": "日历"}


def _view_row_to_dict(row: Any) -> dict[str, Any]:
    try:
        cfg = json.loads(row["config_json"] or "{}")
    except json.JSONDecodeError:
        cfg = {}
    return {
        "id": row["id"],
        "base_id": row["base_id"],
        "table_id": row["table_id"],
        "name": row["name"],
        "view_type": row["type"],
        "config": cfg if isinstance(cfg, dict) else {},
        "is_default": bool(row["is_default"]),
        "sort_order": int(row["sort_order"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _insert_view(
    conn: Any,
    base_id: str,
    table_id: str,
    name: str,
    view_type: str,
    *,
    is_default: bool = False,
    sort_order: int = 0,
    config: Optional[dict] = None,
) -> str:
    vid = new_id()
    ts = now_iso()
    conn.execute(
        "INSERT INTO flowbase_views (id, base_id, table_id, name, type, config_json, is_default, "
        "sort_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            vid,
            base_id,
            table_id,
            name,
            view_type,
            json.dumps(config or {}, ensure_ascii=False),
            1 if is_default else 0,
            int(sort_order),
            ts,
            ts,
        ),
    )
    return vid


def list_views(base_id: str, table_id: str) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM flowbase_views WHERE base_id = ? AND table_id = ? "
        "ORDER BY sort_order ASC, created_at ASC",
        (base_id, table_id),
    ).fetchall()
    return [_view_row_to_dict(r) for r in rows]


def get_view(base_id: str, table_id: str, view_id: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM flowbase_views WHERE id = ? AND base_id = ? AND table_id = ?",
        (view_id, base_id, table_id),
    ).fetchone()
    return _view_row_to_dict(row) if row else None


def create_view(base_id: str, table_id: str, name: str = "", view_type: str = "grid") -> dict:
    """Create a view (name + type only — config is written later via ``update_view``,
    matching Feishu's create-then-patch flow). Enforces the 200-per-table cap and
    assigns the next ``sort_order``."""
    vt = (view_type or "grid").strip().lower()
    if vt not in _VIEW_TYPES:
        raise ValueError(f"unsupported view type: {view_type!r}")
    nm = (name or "").strip() or _VIEW_DEFAULT_NAME.get(vt, "视图")
    with transaction() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM flowbase_views WHERE base_id = ? AND table_id = ?",
            (base_id, table_id),
        ).fetchone()["c"]
        if n >= _VIEWS_PER_TABLE_MAX:
            raise ValueError(
                f"view quota exceeded: a Table may hold at most {_VIEWS_PER_TABLE_MAX} views"
            )
        mx = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) AS m FROM flowbase_views "
            "WHERE base_id = ? AND table_id = ?",
            (base_id, table_id),
        ).fetchone()["m"]
        vid = _insert_view(
            conn, base_id, table_id, nm, vt, is_default=(n == 0), sort_order=int(mx) + 1
        )
        _log_changeset(conn, base_id, table_id, "create_view", {"view_id": vid, "type": vt})
        row = conn.execute("SELECT * FROM flowbase_views WHERE id = ?", (vid,)).fetchone()
    return _view_row_to_dict(row)


def update_view(
    base_id: str,
    table_id: str,
    view_id: str,
    *,
    name: Optional[str] = None,
    config: Optional[dict] = None,
    sort_order: Optional[int] = None,
) -> dict:
    """Patch a view's name / config / sort_order. ``config`` fully replaces the
    stored blob (callers send the merged object). Never touches row data."""
    sets: list[str] = []
    params: list = []
    if name is not None:
        nm = str(name).strip()
        if not nm:
            raise ValueError("view name cannot be empty")
        sets.append("name = ?")
        params.append(nm)
    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
        sets.append("config_json = ?")
        params.append(json.dumps(config, ensure_ascii=False))
    if sort_order is not None:
        try:
            so = int(sort_order)
        except (TypeError, ValueError):
            raise ValueError("sort_order must be an integer")
        sets.append("sort_order = ?")
        params.append(so)
    if not sets:
        view = get_view(base_id, table_id, view_id)
        if view is None:
            raise LookupError("view not found")
        return view
    sets.append("updated_at = ?")
    params.append(now_iso())
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE flowbase_views SET {', '.join(sets)} WHERE id = ? AND base_id = ? AND table_id = ?",
            tuple(params) + (view_id, base_id, table_id),
        )
        if cur.rowcount == 0:
            raise LookupError("view not found")
        row = conn.execute("SELECT * FROM flowbase_views WHERE id = ?", (view_id,)).fetchone()
    return _view_row_to_dict(row)


def delete_view(base_id: str, table_id: str, view_id: str) -> bool:
    """Hard-delete a view. Refuses to delete a Table's last remaining view. If the
    deleted view was the default, promotes the first remaining view to default."""
    with transaction() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM flowbase_views WHERE base_id = ? AND table_id = ?",
            (base_id, table_id),
        ).fetchone()["c"]
        if n <= 1:
            raise ValueError("cannot delete the last view of a table")
        was_default = conn.execute(
            "SELECT is_default FROM flowbase_views WHERE id = ? AND base_id = ? AND table_id = ?",
            (view_id, base_id, table_id),
        ).fetchone()
        cur = conn.execute(
            "DELETE FROM flowbase_views WHERE id = ? AND base_id = ? AND table_id = ?",
            (view_id, base_id, table_id),
        )
        if cur.rowcount == 0:
            raise LookupError("view not found")
        if was_default and was_default["is_default"]:
            nxt = conn.execute(
                "SELECT id FROM flowbase_views WHERE base_id = ? AND table_id = ? "
                "ORDER BY sort_order ASC, created_at ASC LIMIT 1",
                (base_id, table_id),
            ).fetchone()
            if nxt:
                conn.execute("UPDATE flowbase_views SET is_default = 1 WHERE id = ?", (nxt["id"],))
        _log_changeset(conn, base_id, table_id, "delete_view", {"view_id": view_id})
    return True


# ── dashboards ──────────────────────────────────────────────────────────────
# A dashboard is a per-Base canvas of chart/metric/pivot/view components laid out
# on a grid. Like views, a dashboard stores only *how to look at the data* — its
# ``config`` blob holds the grid ``layout`` and the ``components`` list (each
# component names a source Table + a read-only aggregation query + render opts).
# No row data ever lives here; the query layer (Phase 1) resolves each component
# against ``aggregate_rows`` at read time. Forward-compatible: a new component
# type needs no schema migration.
_DASHBOARDS_PER_BASE_MAX = 50


def _dashboard_row_to_dict(row: Any) -> dict[str, Any]:
    try:
        cfg = json.loads(row["config_json"] or "{}")
    except json.JSONDecodeError:
        cfg = {}
    return {
        "id": row["id"],
        "base_id": row["base_id"],
        "name": row["name"],
        "config": cfg if isinstance(cfg, dict) else {},
        "sort_order": int(row["sort_order"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }


def create_dashboard(base_id: str, name: str = "", config: Optional[dict] = None) -> dict:
    """Create a dashboard under a Base. Enforces the per-Base cap and assigns the
    next ``sort_order``. ``config`` (optional) seeds the layout/components blob."""
    if config is not None and not isinstance(config, dict):
        raise ValueError("config must be an object")
    nm = (name or "").strip() or "未命名仪表盘"
    dash_id = new_id()
    ts = now_iso()
    with transaction() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM flowbase_dashboards WHERE base_id = ? AND deleted_at IS NULL",
            (base_id,),
        ).fetchone()["c"]
        if n >= _DASHBOARDS_PER_BASE_MAX:
            raise ValueError(
                f"dashboard quota exceeded: a Base may hold at most {_DASHBOARDS_PER_BASE_MAX} dashboards"
            )
        mx = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) AS m FROM flowbase_dashboards WHERE base_id = ?",
            (base_id,),
        ).fetchone()["m"]
        conn.execute(
            "INSERT INTO flowbase_dashboards (id, base_id, name, config_json, sort_order, status, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
            (dash_id, base_id, nm, json.dumps(config or {}, ensure_ascii=False), int(mx) + 1, ts, ts),
        )
        _log_changeset(conn, base_id, None, "create_dashboard", {"dashboard_id": dash_id, "name": nm})
        row = conn.execute("SELECT * FROM flowbase_dashboards WHERE id = ?", (dash_id,)).fetchone()
    return _dashboard_row_to_dict(row)


def list_dashboards(base_id: str, include_deleted: bool = False) -> list[dict]:
    conn = get_conn()
    sql = "SELECT * FROM flowbase_dashboards WHERE base_id = ?"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    sql += " ORDER BY sort_order ASC, created_at ASC"
    return [_dashboard_row_to_dict(r) for r in conn.execute(sql, (base_id,)).fetchall()]


def get_dashboard(base_id: str, dash_id: str, include_deleted: bool = False) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM flowbase_dashboards WHERE id = ? AND base_id = ?", (dash_id, base_id)
    ).fetchone()
    if not row:
        return None
    d = _dashboard_row_to_dict(row)
    if d["deleted_at"] and not include_deleted:
        return None
    return d


def patch_dashboard(
    base_id: str,
    dash_id: str,
    *,
    name: Optional[str] = None,
    config: Optional[dict] = None,
    sort_order: Optional[int] = None,
) -> dict:
    """Patch a dashboard's name / config / sort_order. ``config`` fully replaces
    the stored blob (callers send the merged object — same contract as views)."""
    sets: list[str] = []
    params: list = []
    if name is not None:
        nm = str(name).strip()
        if not nm:
            raise ValueError("dashboard name cannot be empty")
        sets.append("name = ?")
        params.append(nm)
    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
        sets.append("config_json = ?")
        params.append(json.dumps(config, ensure_ascii=False))
    if sort_order is not None:
        try:
            so = int(sort_order)
        except (TypeError, ValueError):
            raise ValueError("sort_order must be an integer")
        sets.append("sort_order = ?")
        params.append(so)
    if not sets:
        dash = get_dashboard(base_id, dash_id)
        if dash is None:
            raise LookupError("dashboard not found")
        return dash
    sets.append("updated_at = ?")
    params.append(now_iso())
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE flowbase_dashboards SET {', '.join(sets)} "
            f"WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            tuple(params) + (dash_id, base_id),
        )
        if cur.rowcount == 0:
            raise LookupError("dashboard not found")
        _log_changeset(conn, base_id, None, "patch_dashboard", {"dashboard_id": dash_id})
        row = conn.execute("SELECT * FROM flowbase_dashboards WHERE id = ?", (dash_id,)).fetchone()
    return _dashboard_row_to_dict(row)


def _split_order_by(order_by: Any, default_order: str = "asc") -> tuple[Optional[str], str]:
    """Parse a component's ``order_by`` — ``"field_001"``, ``"field_001 desc"``, or
    ``{"field":.., "direction":..}`` — into ``(field, order)``. Returns
    ``(None, default_order)`` when empty."""
    if isinstance(order_by, dict):
        return (order_by.get("field"), str(order_by.get("direction") or order_by.get("order") or default_order))
    if isinstance(order_by, str) and order_by.strip():
        parts = order_by.strip().split()
        if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
            return (parts[0], parts[1])
        return (order_by.strip(), default_order)
    return (None, default_order)


def resolve_component_query(base_id: str, component: dict) -> dict:
    """Resolve one dashboard component's read-only query against its source Table.

    A component carries ``{type, table_id, query:{...}}``. The ``query`` blob is
    dispatched by shape, not by ``type`` name (so a chart, metric and pivot all
    share this one path):

      * has ``group_by`` and/or ``aggregate`` → grouped aggregation
        (:func:`aggregate_rows`), returning ``{groups, group_by, aggregate}``.
      * otherwise (``view`` / ``table`` components) → a plain windowed row read
        (:func:`query_rows`), returning ``{rows, total, limit, offset}``.

    Raises ``LookupError`` if the Table is missing / soft-deleted, ``ValueError``
    on a malformed query spec — both surfaced by the caller as 404 / 400."""
    if not isinstance(component, dict):
        raise ValueError("component must be an object")
    table_id = str(component.get("table_id") or "")
    if not table_id:
        raise ValueError("component missing table_id")
    q = component.get("query") or {}
    if not isinstance(q, dict):
        raise ValueError("component query must be an object")
    # order_by ("field", "field desc", or {field,direction}) → sort field + dir,
    # honored in both the aggregated (chart) and raw-row (view) paths so grouped
    # chart data can read e.g. chronologically by a date group field.
    sort_field, order_dir = _split_order_by(q.get("order_by"), q.get("order", "asc"))
    group_by = q.get("group_by")
    aggregate = q.get("aggregate")
    if group_by or aggregate:
        result = aggregate_rows(
            base_id, table_id,
            filters=q.get("filters"),
            group_by=group_by,
            aggregate=aggregate,
            having=q.get("having"),
            order=order_dir,
            sort=sort_field,
            limit=q.get("limit", 1000),
        )
    else:
        result = query_rows(
            base_id, table_id,
            filters=q.get("filters"),
            sort=sort_field or q.get("sort"),
            order=order_dir,
            limit=q.get("limit", 100),
            offset=q.get("offset", 0),
            fields=q.get("fields"),
        )
    # optional read-time series transform (streak / growth_rate / …). Computed
    # here — not materialised — so time-relative folds (STREAK-to-today) use the
    # server's current date and never go stale. Absent transform → passthrough.
    transform = component.get("transform")
    if isinstance(transform, dict) and transform:
        result = _series.apply_transform(result, transform, today=date.today().isoformat())
    return result


def delete_dashboard(base_id: str, dash_id: str) -> bool:
    """Soft-delete a dashboard (mark ``deleted_at``). Returns False if not found
    / already deleted."""
    ts = now_iso()
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE flowbase_dashboards SET deleted_at = ?, status = 'deleted', updated_at = ? "
            "WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            (ts, ts, dash_id, base_id),
        )
        if cur.rowcount == 0:
            return False
        _log_changeset(conn, base_id, None, "delete_dashboard", {"dashboard_id": dash_id})
    return True


# ── apps ──────────────────────────────────────────────────────────────────────
# An app is a per-Base custom mini-application: the Agent authors a self-contained
# HTML+CSS+JS blob (stored in ``config.source``) that the frontend renders inside a
# locked-down opaque-origin sandbox iframe. The iframe can't reach the backend
# itself — all data access goes through a parent-page postMessage RPC bridge that
# is the sole policy-enforcement point (base_id locked, reads allowed, writes
# denied by default). ``config`` also carries ``permissions`` / ``tables_declared``
# / ``runtime`` metadata. Like dashboards, no row data ever lives here.
_APPS_PER_BASE_MAX = 50


def _app_row_to_dict(row: Any) -> dict[str, Any]:
    try:
        cfg = json.loads(row["config_json"] or "{}")
    except json.JSONDecodeError:
        cfg = {}
    return {
        "id": row["id"],
        "base_id": row["base_id"],
        "name": row["name"],
        "config": cfg if isinstance(cfg, dict) else {},
        "sort_order": int(row["sort_order"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }


def create_app(base_id: str, name: str = "", config: Optional[dict] = None) -> dict:
    """Create an app under a Base. Enforces the per-Base cap and assigns the next
    ``sort_order``. ``config`` holds ``{source, runtime?, permissions?, tables_declared?}``."""
    if config is not None and not isinstance(config, dict):
        raise ValueError("config must be an object")
    nm = (name or "").strip() or "未命名应用"
    app_id = new_id()
    ts = now_iso()
    with transaction() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM flowbase_apps WHERE base_id = ? AND deleted_at IS NULL",
            (base_id,),
        ).fetchone()["c"]
        if n >= _APPS_PER_BASE_MAX:
            raise ValueError(
                f"app quota exceeded: a Base may hold at most {_APPS_PER_BASE_MAX} apps"
            )
        mx = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) AS m FROM flowbase_apps WHERE base_id = ?",
            (base_id,),
        ).fetchone()["m"]
        conn.execute(
            "INSERT INTO flowbase_apps (id, base_id, name, config_json, sort_order, status, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
            (app_id, base_id, nm, json.dumps(config or {}, ensure_ascii=False), int(mx) + 1, ts, ts),
        )
        _log_changeset(conn, base_id, None, "create_app", {"app_id": app_id, "name": nm})
        row = conn.execute("SELECT * FROM flowbase_apps WHERE id = ?", (app_id,)).fetchone()
    return _app_row_to_dict(row)


def list_apps(base_id: str, include_deleted: bool = False) -> list[dict]:
    conn = get_conn()
    sql = "SELECT * FROM flowbase_apps WHERE base_id = ?"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    sql += " ORDER BY sort_order ASC, created_at ASC"
    return [_app_row_to_dict(r) for r in conn.execute(sql, (base_id,)).fetchall()]


def get_app(base_id: str, app_id: str, include_deleted: bool = False) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM flowbase_apps WHERE id = ? AND base_id = ?", (app_id, base_id)
    ).fetchone()
    if not row:
        return None
    a = _app_row_to_dict(row)
    if a["deleted_at"] and not include_deleted:
        return None
    return a


def update_app(
    base_id: str,
    app_id: str,
    *,
    name: Optional[str] = None,
    config: Optional[dict] = None,
    sort_order: Optional[int] = None,
) -> dict:
    """Patch an app's name / config / sort_order. ``config`` fully replaces the
    stored blob (callers send the merged object — same contract as dashboards)."""
    sets: list[str] = []
    params: list = []
    if name is not None:
        nm = str(name).strip()
        if not nm:
            raise ValueError("app name cannot be empty")
        sets.append("name = ?")
        params.append(nm)
    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
        sets.append("config_json = ?")
        params.append(json.dumps(config, ensure_ascii=False))
    if sort_order is not None:
        try:
            so = int(sort_order)
        except (TypeError, ValueError):
            raise ValueError("sort_order must be an integer")
        sets.append("sort_order = ?")
        params.append(so)
    if not sets:
        app = get_app(base_id, app_id)
        if app is None:
            raise LookupError("app not found")
        return app
    sets.append("updated_at = ?")
    params.append(now_iso())
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE flowbase_apps SET {', '.join(sets)} "
            f"WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            tuple(params) + (app_id, base_id),
        )
        if cur.rowcount == 0:
            raise LookupError("app not found")
        _log_changeset(conn, base_id, None, "update_app", {"app_id": app_id})
        row = conn.execute("SELECT * FROM flowbase_apps WHERE id = ?", (app_id,)).fetchone()
    return _app_row_to_dict(row)


def delete_app(base_id: str, app_id: str) -> bool:
    """Soft-delete an app (mark ``deleted_at``). Returns False if not found /
    already deleted."""
    ts = now_iso()
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE flowbase_apps SET deleted_at = ?, status = 'deleted', updated_at = ? "
            "WHERE id = ? AND base_id = ? AND deleted_at IS NULL",
            (ts, ts, app_id, base_id),
        )
        if cur.rowcount == 0:
            return False
        _log_changeset(conn, base_id, None, "delete_app", {"app_id": app_id})
    return True


# ── formula materialization ──────────────────────────────────────────────────
# Formula fields are stored as real cells in the row's ``data`` blob (materialized
# / precomputed), so reads / filters / sorts treat them like any other column. On
# every write we recompute affected formula cells in dependency (topological)
# order. Aggregate formulas (SUM/AVG/…) fold a whole column into one value that is
# repeated into every row, so any change to a depended column forces a full-table
# recompute — bounded by ``_FORMULA_SYNC_MAX`` above which the aggregate recompute
# is deferred (a warning is returned; scalar formulas still recompute).
_FORMULA_SYNC_MAX = 20000


def _load_live_rows(conn: Any, phys: str, row_ids: Optional[list[str]] = None) -> list[dict]:
    if row_ids is not None:
        if not row_ids:
            return []
        ph = ", ".join("?" for _ in row_ids)
        cur = conn.execute(
            f"SELECT row_id, data FROM {phys} WHERE deleted_at IS NULL AND row_id IN ({ph})",
            tuple(row_ids),
        )
    else:
        cur = conn.execute(
            f"SELECT row_id, data FROM {phys} WHERE deleted_at IS NULL ORDER BY row_order ASC"
        )
    out: list[dict] = []
    for r in cur.fetchall():
        try:
            d = json.loads(r["data"] or "{}")
        except json.JSONDecodeError:
            d = {}
        out.append({"row_id": r["row_id"], "data": d})
    return out


def _make_lookup_fn(conn: Any, base_id: str):
    """Build a cross-table ``LOOKUP`` resolver over the other tables in this base.

    Returns a callable ``(table_ref, target_field, matches) -> value|None`` where
    ``matches`` is a list of ``(match_field, value)`` pairs. Table and field refs
    resolve by display name *or* id against the live schema; the first matching
    row (by ``row_order``) supplies the target cell. Table/schema metadata is
    snapshotted once per build so a whole recompute pass shares it."""
    from flowbase_system.db import is_field_id

    tables: dict[str, dict] = {}
    for t in list_tables(base_id):
        entry = {"table_id": t["id"], "schema": t["schema"]}
        tables[t["name"]] = entry
        tables[t["id"]] = entry

    def _field_id(schema: list[dict], ref: str) -> Optional[str]:
        for f in schema:
            if f.get("id") == ref or f.get("name") == ref:
                return f.get("id")
        return None

    def lookup(table_ref: str, target_field: str, matches: list) -> Any:
        t = tables.get(table_ref)
        if not t:
            return None
        sch = t["schema"]
        tgt = _field_id(sch, target_field)
        if not tgt or not is_field_id(tgt):
            return None
        conds: list[str] = []
        params: list = []
        for mf, mv in matches:
            mfid = _field_id(sch, mf)
            if not mfid or not is_field_id(mfid):
                return None
            conds.append(f"json_extract(data, '$.{mfid}') = ?")
            params.append(mv)
        phys = records_table(t["table_id"])
        where = (" AND " + " AND ".join(conds)) if conds else ""
        r = conn.execute(
            f"SELECT data FROM {phys} WHERE deleted_at IS NULL{where} ORDER BY row_order ASC LIMIT 1",
            tuple(params),
        ).fetchone()
        if not r:
            return None
        try:
            d = json.loads(r["data"] or "{}")
        except json.JSONDecodeError:
            return None
        v = d.get(tgt)
        return None if v == "" else v

    return lookup


def _recompute_related_tables(conn: Any, base_id: str, changed_table_id: str) -> None:
    """After writing ``changed_table_id``, refresh formulas in the *other* tables
    of the same base that ``LOOKUP`` into it — their per-row values may now be
    stale. A broken/oversized dependent table is tolerated (warnings dropped)."""
    changed = get_table(base_id, changed_table_id)
    if not changed:
        return
    changed_name = changed["name"]
    for t in list_tables(base_id):
        if t["id"] == changed_table_id:
            continue
        sch = t["schema"]
        refs: set[str] = set()
        for f in sch:
            if f.get("type") == "formula":
                for nm in (f.get("options") or {}).get("external_tables") or []:
                    refs.add(nm)
        if changed_name in refs or changed_table_id in refs:
            _recompute_formulas(conn, base_id, t["id"], sch, records_table(t["id"]), touched_row_ids=None)


def _recompute_formulas(
    conn: Any, base_id: str, table_id: str, schema: list[dict], phys: str,
    touched_row_ids: Optional[list[str]] = None,
) -> list[str]:
    """Recompute + persist formula cells after a data change.

    ``touched_row_ids`` scopes the recompute to just those rows *when it is safe*
    — i.e. only for non-aggregate formulas, whose value depends solely on the
    row's own cells. Any aggregate formula forces a whole-table recompute (pass
    ``touched_row_ids=None`` from schema changes to force a full pass). Returns a
    list of human-readable warnings (deferred aggregates on oversized tables)."""
    try:
        order = _formula.topological_order(schema)  # formula fields, deps-first
    except _formula.FormulaError:
        # a broken formula shouldn't wedge the whole write path; skip materialization
        return []
    if not order:
        return []
    parsed_by_id: dict[str, dict] = {}
    for f in order:
        expr = (f.get("options") or {}).get("formula_expression")
        try:
            parsed_by_id[f["id"]] = _formula.parse_formula(expr, schema)
        except _formula.FormulaError:
            parsed_by_id[f["id"]] = None  # skip unparseable field, keep the rest working

    order = [f for f in order if parsed_by_id.get(f["id"])]
    if not order:
        return []
    has_agg = any(parsed_by_id[f["id"]]["is_aggregate"] for f in order)

    warnings: list[str] = []
    scope_ids: Optional[list[str]] = None
    if has_agg:
        cnt = conn.execute(f"SELECT COUNT(*) AS c FROM {phys} WHERE deleted_at IS NULL").fetchone()["c"]
        if cnt > _FORMULA_SYNC_MAX:
            warnings.append(
                f"该表有 {cnt} 行且含聚合公式，聚合值本次未同步重算（仅重算受影响行的普通公式），"
                f"将由后台稍后刷新"
            )
            order = [f for f in order if not parsed_by_id[f["id"]]["is_aggregate"]]
            scope_ids = list(touched_row_ids or [])
        # else: aggregates present but small table -> full recompute (scope stays None)
    elif touched_row_ids is not None:
        scope_ids = list(touched_row_ids)  # non-aggregate: per-row recompute is exact

    if not order:
        return warnings
    rows = _load_live_rows(conn, phys, scope_ids)
    if not rows:
        return warnings

    formula_ids = [f["id"] for f in order]

    def column_of(fid: str) -> list[Any]:
        return [r["data"].get(fid) for r in rows]

    # only build the (cross-table) LOOKUP resolver if some formula needs it
    needs_lookup = any(parsed_by_id[f["id"]].get("external_tables") for f in order)
    lookup_fn = _make_lookup_fn(conn, base_id) if needs_lookup else None

    before = {r["row_id"]: {fid: r["data"].get(fid) for fid in formula_ids} for r in rows}
    for f in order:  # topological: a formula's formula-deps are computed first
        parsed = parsed_by_id[f["id"]]
        fid = f["id"]
        for r in rows:
            val = _formula.evaluate_for_row(parsed, r["data"], column_of, lookup_fn)
            if val is None:
                r["data"].pop(fid, None)
            else:
                r["data"][fid] = val

    ts = now_iso()
    for r in rows:
        prev = before[r["row_id"]]
        if any(r["data"].get(fid) != prev.get(fid) for fid in formula_ids):
            conn.execute(
                f"UPDATE {phys} SET data = ?, updated_at = ? WHERE row_id = ?",
                (json.dumps(r["data"], ensure_ascii=False), ts, r["row_id"]),
            )
    return warnings


def _has_aggregate_formula(schema: list[dict]) -> bool:
    return any(
        f.get("type") == "formula" and (f.get("options") or {}).get("is_aggregate") for f in schema
    )


def _rewrite_formula_refs(schema: list[dict], old_name: str, new_name: str) -> None:
    """Rename ``{old_name}`` -> ``{new_name}`` inside every formula expression so a
    field rename keeps dependent formulas valid (they reference fields by display
    name in braces). Mutates ``schema`` in place."""
    needle = "{" + old_name + "}"
    repl = "{" + new_name + "}"
    for f in schema:
        if f.get("type") != "formula":
            continue
        opts = dict(f.get("options") or {})
        expr = opts.get("formula_expression")
        if isinstance(expr, str) and needle in expr:
            opts["formula_expression"] = expr.replace(needle, repl)
            f["options"] = opts


# ── records (rows) ──────────────────────────────────────────────────────────

def _col_expr(field_ref: str, schema: list[dict]) -> str:
    """SQL expression for a column reference in filter/sort. Built-in columns
    pass through; field ids become a JSON1 extract. The field id is regex-
    validated (``field_NNN``) so it is safe to interpolate into the JSON path."""
    if field_ref in _BUILTIN_ROW_COLS:
        return field_ref
    if not _schema.field_by_id(schema, field_ref):
        raise ValueError(f"unknown field: {field_ref!r}")
    from flowbase_system.db import is_field_id

    if not is_field_id(field_ref):
        raise ValueError(f"invalid field id: {field_ref!r}")
    return f"json_extract(data, '$.{field_ref}')"


def _build_where(filters: Any, schema: list[dict], params: list) -> str:
    """Return an extra WHERE fragment (leading ' AND ...') for a list of
    ``{field, op, value}`` filters. All values parameter-bound."""
    if not filters:
        return ""
    if not isinstance(filters, list):
        raise ValueError("filters must be a list")
    clauses: list[str] = []
    for f in filters:
        if not isinstance(f, dict):
            raise ValueError("each filter must be an object")
        field_ref = str(f.get("field") or "")
        op = str(f.get("op") or "eq").strip()
        if op not in _FILTER_OPS:
            raise ValueError(f"unsupported filter op: {op!r}")
        col = _col_expr(field_ref, schema)
        val = f.get("value")
        if op == "is_null":
            clauses.append(f"{col} IS NULL")
        elif op == "not_null":
            clauses.append(f"{col} IS NOT NULL")
        elif op == "in":
            if not isinstance(val, list) or not val:
                raise ValueError("'in' op requires a non-empty list value")
            placeholders = ", ".join("?" for _ in val)
            clauses.append(f"{col} IN ({placeholders})")
            params.extend(val)
        elif op in ("contains", "startswith"):
            # escape LIKE wildcards in the user value so they match literally
            lit = str(val).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{lit}%" if op == "contains" else f"{lit}%"
            clauses.append(f"{col} LIKE ? ESCAPE '\\'")
            params.append(like)
        else:
            sql_op = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
            clauses.append(f"{col} {sql_op} ?")
            params.append(val)
    return " AND " + " AND ".join(clauses) if clauses else ""


def insert_rows(base_id: str, table_id: str, rows: list[dict]) -> list[str]:
    """Insert rows. Each item is a ``{field_id: value}`` cell map. Returns new
    row_ids in input order."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows must be a non-empty list")
    if len(rows) > _ROWS_MAX:
        raise ValueError(f"too many rows in one call (>{_ROWS_MAX})")
    tbl = get_table(base_id, table_id)
    if not tbl:
        raise LookupError("table not found")
    sch = tbl["schema"]
    phys = records_table(table_id)
    ts = now_iso()
    ids: list[str] = []
    with transaction() as conn:
        live = conn.execute(
            f"SELECT COUNT(*) AS c FROM {phys} WHERE deleted_at IS NULL"
        ).fetchone()["c"]
        if live + len(rows) > _ROWS_PER_TABLE_MAX:
            raise ValueError(
                f"row quota exceeded: a Table may hold at most {_ROWS_PER_TABLE_MAX} rows "
                f"(this Table has {live}, cannot add {len(rows)})"
            )
        base_order = conn.execute(
            f"SELECT COALESCE(MAX(row_order), 0) AS m FROM {phys}"
        ).fetchone()["m"]
        for i, raw in enumerate(rows):
            cells = _schema.coerce_row(sch, raw if isinstance(raw, dict) else {})
            rid = new_id()
            conn.execute(
                f"INSERT INTO {phys} (row_id, base_id, table_id, data, row_order, created_at, updated_at) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rid, base_id, table_id, json.dumps(cells, ensure_ascii=False), base_order + i + 1, ts, ts),
            )
            ids.append(rid)
        _recompute_formulas(conn, base_id, table_id, sch, phys, touched_row_ids=ids)
        _recompute_related_tables(conn, base_id, table_id)
        _bump_row_count(conn, base_id, table_id, phys)
        _log_changeset(conn, base_id, table_id, "insert_rows", {"count": len(ids), "row_ids": ids})
    return ids


def query_rows(
    base_id: str,
    table_id: str,
    *,
    filters: Any = None,
    sort: Optional[str] = None,
    order: str = "asc",
    limit: int = 100,
    offset: int = 0,
    fields: Optional[list[str]] = None,
    group_by: Any = None,
    aggregate: Any = None,
    having: Any = None,
) -> dict:
    """Query live rows with filter / sort / pagination / field projection.
    Returns ``{"rows": [...], "total": N, "limit", "offset"}``.

    When ``group_by`` and/or ``aggregate`` are given the call becomes a read-only
    grouped aggregation (see ``aggregate_rows``) and returns
    ``{"groups": [...], "group_by": [...], "aggregate": [...]}`` instead."""
    if group_by or aggregate:
        return aggregate_rows(
            base_id, table_id, filters=filters, group_by=group_by, aggregate=aggregate,
            having=having, order=order, sort=sort, limit=limit,
        )
    tbl = get_table(base_id, table_id)
    if not tbl:
        raise LookupError("table not found")
    sch = tbl["schema"]
    phys = records_table(table_id)
    try:
        limit = max(1, min(int(limit), _ROWS_MAX))
    except (TypeError, ValueError):
        limit = 100
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0

    where_params: list = []
    where = _build_where(filters, sch, where_params)

    order_sql = "ASC" if str(order).lower() != "desc" else "DESC"
    if sort:
        sort_expr = _col_expr(str(sort), sch)
    else:
        sort_expr = "row_order"
    conn = get_conn()

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM {phys} WHERE deleted_at IS NULL{where}", tuple(where_params)
    ).fetchone()["c"]

    sql = (
        f"SELECT row_id, data, row_order, created_at, updated_at FROM {phys} "
        f"WHERE deleted_at IS NULL{where} ORDER BY {sort_expr} {order_sql}, row_order ASC LIMIT ? OFFSET ?"
    )
    rows_out: list[dict] = []
    for r in conn.execute(sql, tuple(where_params) + (limit, offset)).fetchall():
        try:
            data = json.loads(r["data"] or "{}")
        except json.JSONDecodeError:
            data = {}
        if fields:
            data = {k: v for k, v in data.items() if k in fields}
        rows_out.append(
            {
                "row_id": r["row_id"],
                "data": data,
                "row_order": r["row_order"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )
    _touch_catalog(base_id, table_id)
    return {"rows": rows_out, "total": int(total), "limit": limit, "offset": offset}


def _agg_expr(spec: dict, schema: list[dict]) -> tuple[str, str]:
    """Build ``(sql_expr, alias)`` for one aggregate spec
    ``{field, function, alias?}``. ``count`` with no field / field='*' becomes
    ``COUNT(*)``; sum/avg cast the JSON cell to REAL; min/max keep the raw cell."""
    if not isinstance(spec, dict):
        raise ValueError("each aggregate must be an object")
    func = str(spec.get("function") or "").strip().lower()
    if func not in _AGG_FUNCS:
        raise ValueError(f"unsupported aggregate function: {func!r}")
    field_ref = spec.get("field")
    alias = str(spec.get("alias") or "").strip()
    if func == "count" and (not field_ref or field_ref == "*"):
        return "COUNT(*)", alias or "count"
    col = _col_expr(str(field_ref or ""), schema)
    if func == "count":
        expr = f"COUNT({col})"
    elif func in ("sum", "avg"):
        expr = f"{func.upper()}(CAST({col} AS REAL))"
    else:  # min / max — lexical for text, numeric for numbers
        expr = f"{func.upper()}({col})"
    return expr, alias or f"{func}_{field_ref}"


# ── time-axis densification (缺日补齐) ────────────────────────────────────────
# When ``group_by`` is the object form ``{fields, granularity, fill}`` we bucket
# the single date/datetime group field by day/week/month *in SQL* (so week/month
# roll-ups aggregate correctly — you cannot average sub-averages in Python) and,
# with ``fill``, emit a **gap-free** axis: every bucket between the range ends is
# present, missing ones carrying ``None`` aggregates. This runs inside
# ``aggregate_rows`` — i.e. *before* the read-time series transform — so folds
# like STREAK / running_total see a dense series and compute correctly across
# gaps. ``None`` (never 0) marks "no data"; the renderer decides how to draw it.
_GRANULARITIES = ("day", "week", "month")
_DENSIFY_MAX = 5000  # safety cap on generated buckets (e.g. month-grain over centuries)


def _normalize_group_by(group_by: Any) -> tuple[list[str], Optional[str], bool, Any]:
    """Split a ``group_by`` into ``(fields, granularity, fill, range)``.

    Legacy list / scalar form → ``(fields, None, False, None)`` (unchanged).
    Object form ``{fields, granularity?, fill?, range?}`` → densify params;
    ``granularity`` defaults to ``day``. Raises ``ValueError`` on a bad shape."""
    if isinstance(group_by, dict):
        fields = group_by.get("fields")
        if fields is None:
            fields = []
        if not isinstance(fields, list):
            fields = [fields]
        fields = [str(f) for f in fields]
        gran = str(group_by.get("granularity") or "day").strip().lower()
        if gran not in _GRANULARITIES:
            raise ValueError(f"unsupported granularity: {gran!r} (day/week/month)")
        fill = bool(group_by.get("fill"))
        return fields, gran, fill, group_by.get("range")
    if group_by is None:
        return [], None, False, None
    if not isinstance(group_by, list):
        group_by = [group_by]
    return [str(g) for g in group_by], None, False, None


def _bucket_expr(col: str, granularity: str) -> str:
    """SQL expression that truncates a date/datetime column ``col`` to the start
    key of its ``granularity`` bucket. Keys: day/week → ``YYYY-MM-DD`` (week =
    the Monday on/before), month → ``YYYY-MM``. Values are ``YYYY-MM-DD…`` strings
    (see schema), so ``substr`` / SQLite ``date`` modifiers apply directly."""
    if granularity == "day":
        return f"substr({col}, 1, 10)"
    if granularity == "month":
        return f"substr({col}, 1, 7)"
    # week — Monday on/before the date ('-6 days' then snap forward to Monday)
    return f"date(substr({col}, 1, 10), '-6 days', 'weekday 1')"


def _parse_bucket_key(key: str, granularity: str) -> Optional[date]:
    """Parse a bucket key back into the ``date`` that starts it (month → 1st)."""
    s = str(key).strip()
    try:
        return date.fromisoformat(s if granularity != "month" else f"{s}-01")
    except ValueError:
        return None


def _bucket_start(d: date, granularity: str) -> date:
    """Snap a date to the start of its bucket (week → Monday, month → 1st)."""
    if granularity == "week":
        return d - timedelta(days=d.weekday())
    if granularity == "month":
        return d.replace(day=1)
    return d


def _bucket_key(d: date, granularity: str) -> str:
    """Format a bucket-start date into its key (mirrors ``_bucket_expr``)."""
    return d.strftime("%Y-%m") if granularity == "month" else d.isoformat()


def _next_bucket(d: date, granularity: str) -> date:
    """Step to the next bucket start."""
    if granularity == "day":
        return d + timedelta(days=1)
    if granularity == "week":
        return d + timedelta(days=7)
    # month — roll over year at December
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def _iter_bucket_keys(start: date, end: date, granularity: str) -> list[str]:
    """Ordered (ascending) list of bucket keys from ``start`` to ``end`` inclusive,
    both snapped to bucket starts. Capped at ``_DENSIFY_MAX`` buckets."""
    cur = _bucket_start(start, granularity)
    last = _bucket_start(end, granularity)
    keys: list[str] = []
    while cur <= last and len(keys) < _DENSIFY_MAX:
        keys.append(_bucket_key(cur, granularity))
        cur = _next_bucket(cur, granularity)
    return keys


def _densify_groups(
    groups: list[dict], ref: str, aliases: list[str], granularity: str,
    fill_range: Any, order: str,
) -> list[dict]:
    """Left-join the sparse ``groups`` onto a gap-free bucket axis for group field
    ``ref``. Range = explicit ``{from,to}`` (bucket-snapped) else the min/max of
    present keys. Missing buckets get ``None`` for every aggregate alias. Returns
    ascending, or descending when ``order`` is ``desc``."""
    by_key = {str(g["group"].get(ref)): g for g in groups if g["group"].get(ref) is not None}
    # range endpoints — explicit range wins; else derive from the present keys
    start = end = None
    if isinstance(fill_range, dict):
        start = _parse_bucket_key(fill_range.get("from"), granularity) if fill_range.get("from") else None
        end = _parse_bucket_key(fill_range.get("to"), granularity) if fill_range.get("to") else None
    present = [d for d in (_parse_bucket_key(k, granularity) for k in by_key) if d is not None]
    if start is None:
        start = min(present) if present else None
    if end is None:
        end = max(present) if present else None
    if start is None or end is None or start > end:
        return groups  # nothing to fill (non-date keys / empty / bad range)
    null_aggs = {a: None for a in aliases}
    dense = [
        by_key[k] if k in by_key else {"group": {ref: k}, "aggregates": dict(null_aggs)}
        for k in _iter_bucket_keys(start, end, granularity)
    ]
    if str(order).lower() == "desc":
        dense.reverse()
    return dense


def aggregate_rows(
    base_id: str,
    table_id: str,
    *,
    filters: Any = None,
    group_by: Any = None,
    aggregate: Any = None,
    having: Any = None,
    order: str = "asc",
    sort: Optional[str] = None,
    limit: int = 1000,
) -> dict:
    """Read-only grouped aggregation over live rows.

      * ``group_by``  — list of field ids / built-in cols to GROUP BY. Also accepts
                        the object form ``{fields:[...], granularity:day|week|month,
                        fill:bool, range?:{from,to}}`` to bucket a single date/
                        datetime group field by day/week/month and (``fill``) emit
                        a gap-free time axis — missing buckets carry ``None``
                        aggregates. See :func:`_densify_groups`.
      * ``aggregate`` — list of ``{field, function(sum/avg/count/min/max), alias?}``.
      * ``having``    — list of ``{alias, op, value}`` filtering the grouped rows
                        (ops: eq/ne/gt/gte/lt/lte), applied via SQL HAVING.
      * ``sort``      — order groups by a specific **group field id** (e.g. a date
                        column, so a time-series chart reads left→right) or by an
                        **aggregate alias**. Unknown target is ignored. When absent
                        the default kicks in (first aggregate, else first group key).
      * ``order``     — sort direction (asc/desc) for ``sort`` / the default key.
                        ``limit`` caps returned groups.

    Returns ``{"groups": [{group:{...}, aggregates:{...}}], "group_by", "aggregate"}``."""
    tbl = get_table(base_id, table_id)
    if not tbl:
        raise LookupError("table not found")
    sch = tbl["schema"]
    phys = records_table(table_id)

    # group_by may be a plain list (legacy) or the densify object form. Normalise
    # to (fields, granularity, fill, range); granularity/fill only ever set for
    # the object form, so legacy callers are byte-for-byte unaffected.
    group_refs, granularity, fill, fill_range = _normalize_group_by(group_by)
    if (granularity is not None or fill) and len(group_refs) != 1:
        raise ValueError("granularity/fill requires exactly one group field (the time axis)")
    if granularity is not None:
        gf = _schema.field_by_id(sch, group_refs[0])
        gtype = gf.get("type") if gf else (group_refs[0] if group_refs[0] in _BUILTIN_ROW_COLS else None)
        if gtype not in ("date", "datetime", "created_at", "updated_at"):
            raise ValueError("granularity/fill requires a date or datetime group field")

    agg_specs = aggregate or []
    if agg_specs and not isinstance(agg_specs, list):
        raise ValueError("aggregate must be a list")
    if not group_refs and not agg_specs:
        raise ValueError("aggregation requires group_by and/or aggregate")

    # SELECT list: group columns first, then aggregate expressions
    select_parts: list[str] = []
    group_cols: list[str] = []
    for ref in group_refs:
        col = _col_expr(ref, sch)
        # object form: truncate the (single) date field to its day/week/month
        # bucket in SQL, so week/month aggregates roll up correctly and the
        # returned group key is already the bucket key.
        if granularity is not None:
            col = _bucket_expr(col, granularity)
        group_cols.append(col)
        select_parts.append(col)
    agg_aliases: list[str] = []
    agg_exprs_by_alias: dict[str, str] = {}
    for spec in agg_specs:
        expr, alias = _agg_expr(spec, sch)
        if alias in agg_exprs_by_alias:
            raise ValueError(f"duplicate aggregate alias: {alias!r}")
        agg_exprs_by_alias[alias] = expr
        agg_aliases.append(alias)
        select_parts.append(expr)

    params: list = []
    where = _build_where(filters, sch, params)
    sql = f"SELECT {', '.join(select_parts)} FROM {phys} WHERE deleted_at IS NULL{where}"
    if group_cols:
        sql += " GROUP BY " + ", ".join(group_cols)

    # HAVING over aggregate aliases (parameter-bound values)
    if having:
        if not isinstance(having, list):
            raise ValueError("having must be a list")
        hav_clauses: list[str] = []
        for h in having:
            if not isinstance(h, dict):
                raise ValueError("each having must be an object")
            alias = str(h.get("alias") or "")
            if alias not in agg_exprs_by_alias:
                raise ValueError(f"having references unknown aggregate alias: {alias!r}")
            hop = str(h.get("op") or "eq").strip()
            sql_op = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}.get(hop)
            if not sql_op:
                raise ValueError(f"unsupported having op: {hop!r}")
            hav_clauses.append(f"{agg_exprs_by_alias[alias]} {sql_op} ?")
            params.append(h.get("value"))
        if hav_clauses:
            sql += " HAVING " + " AND ".join(hav_clauses)

    # order groups: an explicit ``sort`` (a group field id or an aggregate alias)
    # wins — e.g. a chart grouped by date sorts by that date column so the x-axis
    # reads chronologically. Else default to first aggregate, else first group col.
    order_sql = "DESC" if str(order).lower() == "desc" else "ASC"
    sort_expr = None
    if sort:
        s = str(sort)
        if s in agg_exprs_by_alias:
            sort_expr = agg_exprs_by_alias[s]
        elif s in group_refs:
            sort_expr = group_cols[group_refs.index(s)]
        # unknown sort target → ignore, fall through to the default ordering below
    if sort_expr is None:
        if agg_aliases:
            sort_expr = agg_exprs_by_alias[agg_aliases[0]]
        elif group_cols:
            sort_expr = group_cols[0]
    if sort_expr:
        sql += f" ORDER BY {sort_expr} {order_sql}"
    try:
        lim = max(1, min(int(limit), _ROWS_MAX))
    except (TypeError, ValueError):
        lim = 1000
    sql += " LIMIT ?"
    params.append(lim)

    conn = get_conn()
    groups: list[dict] = []
    for r in conn.execute(sql, tuple(params)).fetchall():
        # positional read — SELECT order is group cols then aggregate exprs
        group_out = {ref: r[i] for i, ref in enumerate(group_refs)}
        agg_out = {alias: r[len(group_refs) + i] for i, alias in enumerate(agg_aliases)}
        groups.append({"group": group_out, "aggregates": agg_out})
    # densify: left-join onto a gap-free bucket axis (missing → None aggregates)
    if fill:
        groups = _densify_groups(groups, group_refs[0], agg_aliases, granularity, fill_range, order)
    _touch_catalog(base_id, table_id)
    return {"groups": groups, "group_by": group_refs, "aggregate": agg_aliases}


def update_row(base_id: str, table_id: str, row_id: str, values: dict) -> dict:
    """Merge ``{field_id: value}`` into a row's data (None clears a cell).
    ``row_order`` can be updated via the reserved ``__row_order__`` key."""
    tbl = get_table(base_id, table_id)
    if not tbl:
        raise LookupError("table not found")
    sch = tbl["schema"]
    phys = records_table(table_id)
    new_order = None
    if isinstance(values, dict) and "__row_order__" in values:
        try:
            new_order = int(values.pop("__row_order__"))
        except (TypeError, ValueError):
            raise ValueError("__row_order__ must be an integer")
    cells = _schema.coerce_row(sch, values or {})
    ts = now_iso()
    with transaction() as conn:
        row = conn.execute(
            f"SELECT data FROM {phys} WHERE row_id = ? AND deleted_at IS NULL", (row_id,)
        ).fetchone()
        if not row:
            raise LookupError("row not found")
        try:
            merged = json.loads(row["data"] or "{}")
        except json.JSONDecodeError:
            merged = {}
        for k, v in cells.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        if new_order is not None:
            conn.execute(
                f"UPDATE {phys} SET data = ?, row_order = ?, updated_at = ? WHERE row_id = ?",
                (json.dumps(merged, ensure_ascii=False), new_order, ts, row_id),
            )
        else:
            conn.execute(
                f"UPDATE {phys} SET data = ?, updated_at = ? WHERE row_id = ?",
                (json.dumps(merged, ensure_ascii=False), ts, row_id),
            )
        warnings = _recompute_formulas(conn, base_id, table_id, sch, phys, touched_row_ids=[row_id])
        _recompute_related_tables(conn, base_id, table_id)
        # re-read so the returned row reflects freshly materialized formula cells
        fresh = conn.execute(f"SELECT data FROM {phys} WHERE row_id = ?", (row_id,)).fetchone()
        if fresh:
            try:
                merged = json.loads(fresh["data"] or "{}")
            except json.JSONDecodeError:
                pass
        _log_changeset(conn, base_id, table_id, "update_row", {"row_id": row_id, "values": cells})
    out = {"row_id": row_id, "data": merged}
    if warnings:
        out["warnings"] = warnings
    return out


def delete_rows(
    base_id: str, table_id: str, *, row_ids: Optional[list[str]] = None, filters: Any = None
) -> int:
    """Soft-delete rows by explicit id list or by filter. Returns count deleted.
    Exactly one of ``row_ids`` / ``filters`` should be given."""
    tbl = get_table(base_id, table_id)
    if not tbl:
        raise LookupError("table not found")
    sch = tbl["schema"]
    phys = records_table(table_id)
    ts = now_iso()
    with transaction() as conn:
        if row_ids:
            if not isinstance(row_ids, list):
                raise ValueError("row_ids must be a list")
            placeholders = ", ".join("?" for _ in row_ids)
            # resolve exactly which live rows will be deleted (for link cascade)
            target_ids = [
                r["row_id"]
                for r in conn.execute(
                    f"SELECT row_id FROM {phys} WHERE deleted_at IS NULL AND row_id IN ({placeholders})",
                    tuple(row_ids),
                ).fetchall()
            ]
            cur = conn.execute(
                f"UPDATE {phys} SET deleted_at = ?, updated_at = ? "
                f"WHERE deleted_at IS NULL AND row_id IN ({placeholders})",
                tuple([ts, ts] + list(row_ids)),
            )
            deleted = cur.rowcount
        elif filters is not None:
            params: list = []
            where = _build_where(filters, sch, params)
            if not where:
                raise ValueError("empty filter would delete all rows; refusing")
            target_ids = [
                r["row_id"]
                for r in conn.execute(
                    f"SELECT row_id FROM {phys} WHERE deleted_at IS NULL{where}", tuple(params)
                ).fetchall()
            ]
            cur = conn.execute(
                f"UPDATE {phys} SET deleted_at = ?, updated_at = ? WHERE deleted_at IS NULL{where}",
                tuple([ts, ts] + params),
            )
            deleted = cur.rowcount
        else:
            raise ValueError("provide row_ids or filters")
        cleared = _cascade_clear_links(conn, base_id, table_id, target_ids, ts)
        # deleting rows changes any aggregate formula's whole-column result; scalar
        # formulas of surviving rows are unaffected, so only recompute when needed.
        if _has_aggregate_formula(sch):
            _recompute_formulas(conn, base_id, table_id, sch, phys, touched_row_ids=None)
        # a deleted row may have been the LOOKUP target of another table's formula
        _recompute_related_tables(conn, base_id, table_id)
        _bump_row_count(conn, base_id, table_id, phys)
        _log_changeset(
            conn, base_id, table_id, "delete_rows", {"count": deleted, "links_cleared": cleared}
        )
    return deleted


def _cascade_clear_links(
    conn: Any, base_id: str, referenced_table_id: str, deleted_row_ids: list[str], ts: str
) -> int:
    """Referential-integrity cascade (set-null): after soft-deleting rows from
    ``referenced_table_id``, clear every ``link`` cell in this Base that pointed
    at one of the deleted row_ids. Returns the number of cells cleared.

    Metadata-only on the referencing side: the field key is removed from the
    row's ``data`` JSON (``json_remove``). Field ids are ``field_NNN`` (regex-
    validated) so they are safe to interpolate into the JSON path."""
    if not deleted_row_ids:
        return 0
    from flowbase_system.db import is_field_id

    sib_tables = conn.execute(
        "SELECT id, schema_json FROM flowbase_tables WHERE base_id = ? AND deleted_at IS NULL",
        (base_id,),
    ).fetchall()
    cleared = 0
    placeholders = ", ".join("?" for _ in deleted_row_ids)
    for sib in sib_tables:
        try:
            sib_schema = json.loads(sib["schema_json"] or "[]")
        except json.JSONDecodeError:
            continue
        link_fields = [
            f["id"]
            for f in sib_schema
            if f.get("type") == "link"
            and (f.get("options") or {}).get("table_id") == referenced_table_id
            and is_field_id(f.get("id", ""))
        ]
        if not link_fields:
            continue
        sib_phys = records_table(sib["id"])
        for fid in link_fields:
            cur = conn.execute(
                f"UPDATE {sib_phys} SET data = json_remove(data, '$.{fid}'), updated_at = ? "
                f"WHERE deleted_at IS NULL AND json_extract(data, '$.{fid}') IN ({placeholders})",
                tuple([ts] + list(deleted_row_ids)),
            )
            cleared += cur.rowcount
    return cleared


def _bump_row_count(conn: Any, base_id: str, table_id: str, phys: str) -> None:
    n = conn.execute(f"SELECT COUNT(*) AS c FROM {phys} WHERE deleted_at IS NULL").fetchone()["c"]
    conn.execute("UPDATE flowbase_tables SET row_count = ? WHERE id = ?", (int(n), table_id))
    conn.execute(
        "UPDATE flowbase_catalog SET row_count = ? WHERE base_id = ? AND table_id = ?",
        (int(n), base_id, table_id),
    )


# ── catalog ─────────────────────────────────────────────────────────────────

def _touch_catalog(base_id: str, table_id: str) -> None:
    try:
        with transaction() as conn:
            conn.execute(
                "UPDATE flowbase_catalog SET last_accessed_at = ? WHERE base_id = ? AND table_id = ?",
                (now_iso(), base_id, table_id),
            )
    except Exception:
        pass


def query_catalog(
    *,
    base_id: Optional[str] = None,
    owner_agent: Optional[str] = None,
    purpose: Optional[str] = None,
    source_task_id: Optional[str] = None,
    include_deleted: bool = False,
    limit: int = 200,
) -> list[dict]:
    conn = get_conn()
    clauses = []
    params: list = []
    if base_id:
        clauses.append("base_id = ?")
        params.append(base_id)
    if owner_agent:
        clauses.append("owner_agent = ?")
        params.append(owner_agent)
    if purpose:
        clauses.append("purpose LIKE ?")
        params.append(f"%{purpose}%")
    if source_task_id:
        clauses.append("source_task_id = ?")
        params.append(source_task_id)
    if not include_deleted:
        clauses.append("status != 'deleted'")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    try:
        lim = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        lim = 200
    sql = f"SELECT * FROM flowbase_catalog{where} ORDER BY last_accessed_at DESC LIMIT ?"
    out = []
    for r in conn.execute(sql, tuple(params) + (lim,)).fetchall():
        out.append(
            {
                "base_id": r["base_id"],
                "table_id": r["table_id"],
                "name": r["name"],
                "owner_agent": r["owner_agent"],
                "purpose": r["purpose"],
                "source_task_id": r["source_task_id"],
                "last_accessed_at": r["last_accessed_at"],
                "row_count": int(r["row_count"]),
                "status": r["status"],
            }
        )
    return out
