"""FlowBase Agent tools.

Exposes FlowBase to the LLM tool system as a ``/tools/flowbase`` package. Each
``TOOL_FB_*`` dict is a litellm tool schema; the matching ``*_handler`` coroutine
reaches FlowBase's backend (which lives in flowdoc-server, like paper) over HTTP
via ``tools.flowbase.client`` — the ``base_url`` / ``auth_header`` for that call
are injected by the dispatch branch, exactly like the paper tools.

Naming: ``flowbase_<entity>_<verb>`` — entity ∈ base / table / table_rows /
dashboard. Discovery of a Base is the FlowDoc tree's job (``doc_get_tree``); the
id an agent gets from the tree (the ``flowbase`` node id) is accepted directly by
these tools — no separate ``base_id`` lookup needed. To list one Base's contents:

  * ``flowbase_content_list`` — list everything inside a Base (accepts its base_id
    or its FlowDoc tree node id).

Wiring (mirrors the flowdoc package, see ``Flops/server.py``):
  * import the ``TOOL_FB_*`` dicts + handlers at server top
  * ``register_tool("/tools/flowdoc/base", name, TOOL_FB_X, x_handler)`` in
    ``init_tool_registry()``
  * one ``elif function_name.startswith("flowbase_")`` branch in ``execute_tool``
    that injects request context: ``owner_user_id`` (=user_id), and
    ``base_url`` / ``auth_header`` (FlowDoc pointer node on base create; subdoc
    name enrichment in content_list).

Every handler shares one signature — ``(*, args, owner_user_id, base_url=None,
auth_header=None)`` — so the dispatch branch can call any of them uniformly.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple, cast

from typing_extensions import override

from agent.tools.flowbase import bundler, client

logger = logging.getLogger(__name__)

# Optional external JS syntax checker. When ``node`` isn't on PATH (some deploys),
# JS validation is skipped rather than blocking writes — see ``_validate_app_source``.
_NODE_BIN = shutil.which("node")

# Read-time series transforms a dashboard component may declare. Mirrors the keys
# of ``flowbase_system.series.SERIES_TRANSFORMS`` (which now lives in flowdoc-server);
# kept here only for fail-fast validation — the server re-validates authoritatively.
_SERIES_TRANSFORM_FNS = frozenset({"streak", "growth_rate", "running_total", "cumulative_goal"})


# ── shared helpers ──────────────────────────────────────────────────────────

async def _require_owned_base(
    base_id: str, owner_user_id: str, base_url: Optional[str], auth_header: Optional[str]
) -> Dict[str, Any]:
    """Load a Base the caller owns, else raise a ValueError surfaced to the LLM.
    (Ownership is enforced server-side; a 404 here means missing or not owned.)"""
    if not base_id:
        raise ValueError("base_id is required")
    base = await client.get_base(base_url, auth_header, base_id)
    if not base:
        raise ValueError(f"base not found or not owned: {base_id!r}")
    return base


async def _require_table(
    base_id: str, table_id: str, base_url: Optional[str], auth_header: Optional[str]
) -> Dict[str, Any]:
    if not table_id:
        raise ValueError("table_id is required")
    tbl = await client.get_table(base_url, auth_header, base_id, table_id)
    if not tbl:
        raise ValueError(f"table not found: {table_id!r}")
    return tbl


async def _require_dashboard(
    base_id: str, dashboard_id: str, base_url: Optional[str], auth_header: Optional[str]
) -> Dict[str, Any]:
    if not dashboard_id:
        raise ValueError("dashboard_id is required")
    dash = await client.get_dashboard(base_url, auth_header, base_id, dashboard_id)
    if not dash:
        raise ValueError(f"dashboard not found: {dashboard_id!r}")
    return dash


async def _require_app(
    base_id: str, app_id: str, base_url: Optional[str], auth_header: Optional[str]
) -> Dict[str, Any]:
    if not app_id:
        raise ValueError("app_id is required")
    app = await client.get_app(base_url, auth_header, base_id, app_id)
    if not app:
        raise ValueError(f"app not found: {app_id!r}")
    return app


def _normalize_order_by(args: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Accept ``order_by`` as a string field, ``"field desc"``, or
    ``{"field":..,"direction":..}``; fall back to the separate ``order`` arg.
    Returns ``(sort_field, order)``."""
    ob = args.get("order_by")
    order = str(args.get("order") or "asc")
    if isinstance(ob, dict):
        ob_dict = cast(Dict[str, Any], ob)
        return (ob_dict.get("field"), str(ob_dict.get("direction") or ob_dict.get("order") or order))
    if isinstance(ob, str) and ob.strip():
        parts = ob.strip().split()
        if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
            return (parts[0], parts[1])
        return (ob.strip(), order)
    return (args.get("sort"), order)


# ── dashboard component / layout helpers ─────────────────────────────────────
# The Agent passes components in a flat, ergonomic shape (group_by/aggregate/…
# at top level); we normalize to the stored ``{id, type, title, table_id,
# chart_type, query:{...}}`` shape that resolve_component_query + the frontend
# expect. Grid coordinates are computed here — the Agent never sends x/y/w/h.

# per-type grid footprint on a 12-column grid (w × h)
_COMPONENT_SIZE: Dict[str, Tuple[int, int]] = {
    "metric": (2, 2),
    "chart": (6, 4),
    "pivot": (12, 6),
    "view": (6, 5),
}
_GRID_COLS = 12
_Q_KEYS = ("group_by", "aggregate", "filters", "having", "sort", "order", "order_by", "limit", "offset", "fields")


def _normalize_component(c: Dict[str, Any], idx: int) -> Dict[str, Any]:
    """Coerce one Agent-supplied component into the stored component shape.
    Accepts either a nested ``query`` object or flat query keys."""
    cid = str(c.get("id") or f"c{idx + 1}")
    q = c.get("query")
    if not isinstance(q, dict):
        q = {k: c[k] for k in _Q_KEYS if c.get(k) is not None}
    out: Dict[str, Any] = {
        "id": cid,
        "type": str(c.get("type") or "chart"),
        "title": str(c.get("title") or ""),
        "table_id": c.get("table_id"),
        "query": q,
    }
    if c.get("chart_type"):
        out["chart_type"] = str(c["chart_type"])
    # 空缺数据画法（补齐时间轴后 null 点怎么画）——纯前端渲染选项，透传存储，
    # 保持 Agent 与前端 UI 配置能力对齐。
    if c.get("null_connect") in ("zero", "skip", "break"):
        out["null_connect"] = c["null_connect"]
    # 折线图是否平滑曲线（line_smooth: true=false=直线，默认平滑曲线）
    if isinstance(c.get("line_smooth"), bool):
        out["line_smooth"] = c["line_smooth"]
    # optional read-time series transform (streak / growth_rate / running_total /
    # cumulative_goal). Stored verbatim in config; resolve_component_query applies
    # it after the query. Fail fast on an unknown fn so the Agent gets a clear error.
    transform = c.get("transform")
    if isinstance(transform, dict) and transform:
        transform = cast(Dict[str, Any], transform)
        fn = str(transform.get("fn") or "").strip().lower()
        if fn not in _SERIES_TRANSFORM_FNS:
            raise ValueError(
                f"unknown transform fn: {transform.get('fn')!r} "
                f"(supported: {', '.join(sorted(_SERIES_TRANSFORM_FNS))})"
            )
        out["transform"] = transform
    return out


def _auto_layout(components: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Shelf-pack components left→right on a 12-col grid, wrapping to a new row
    when the next component doesn't fit. Returns ``[{i,x,y,w,h}]``."""
    layout: List[Dict[str, Any]] = []
    x = y = row_h = 0
    for c in components:
        ctype = str(c.get("type") or "")
        w, h = _COMPONENT_SIZE.get(ctype, (3, 3))
        w = min(w, _GRID_COLS)
        if x + w > _GRID_COLS:
            x = 0
            y += row_h
            row_h = 0
        layout.append({"i": c["id"], "x": x, "y": y, "w": w, "h": h})
        x += w
        row_h = max(row_h, h)
    return layout


# ── base handlers ────────────────────────────────────────────────────────────

async def flowbase_base_create_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None
) -> Dict[str, Any]:
    """Create a Base + best-effort FlowDoc pointer node. Tables/dashboards are
    added afterwards via their own tools."""
    title = str(args.get("title") or args.get("name") or "").strip()
    description = str(args.get("description") or "")
    parent_id = args.get("parent_id")
    # The server creates the Base and its flowbase tree node (in-process) in one call.
    result = await client.create_base(base_url, auth_header, title, description, parent_id)
    base: Dict[str, Any] = result.get("base") or {}
    node_id = result.get("flowdoc_item_id")
    return {"success": True, "base_id": base.get("id"), "flowdoc_node_id": node_id, "base": base}


async def flowbase_content_list_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None
) -> Dict[str, Any]:
    """List everything inside one Base — tables, dashboards and embedded subdocs —
    as a single mixed list ordered like the sidebar (``config.entry_order``).

    Each entry carries a ``kind`` whose value is the tool-name infix for its next
    action: ``table`` → ``flowbase_table_*`` / ``flowbase_table_rows_*`` (entry
    ships the field schema so rows can be built immediately); ``dashboard`` →
    ``flowbase_dashboard_*`` (slim overview; deep config via
    ``flowbase_dashboard_read``); ``app`` → ``flowbase_app_*`` (custom HTML/JS
    mini-app; ``source_preview`` is a truncated peek, full via ``flowbase_app_read``);
    ``subdoc`` → FlowDoc tools (not flowbase)."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    base_id = base["id"]

    base_cfg: Dict[str, Any] = base.get("config") or {}
    entry_order: List[Any] = base_cfg.get("entry_order") or []
    subdoc_ids: List[Any] = []
    for e in entry_order:
        if isinstance(e, dict):
            e = cast(Dict[str, Any], e)
            if e.get("kind") == "subdoc" and e.get("id"):
                subdoc_ids.append(e["id"])

    async def _gather_cancellable(*coros: Any) -> List[Any]:
        tasks: List[asyncio.Task[Any]] = [asyncio.create_task(c) for c in coros]
        try:
            return list(await asyncio.gather(*tasks))
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    subdoc_entries: List[Dict[str, Any]] = []
    subdocs_degraded = False
    if subdoc_ids and base_url and auth_header:
        from agent.tools.flowdoc.client import get_item

        async def _fetch_subdoc(sid: str) -> Dict[str, Any]:
            try:
                it = await get_item(base_url, auth_header, sid)
                return {
                    "kind": "subdoc", "id": sid,
                    "name": it.get("name") or it.get("title"),
                    "subtype": it.get("type"),
                }
            except Exception:
                return {"kind": "subdoc", "id": sid, "name": None}

        gathered = await _gather_cancellable(
            client.list_tables(base_url, auth_header, base_id),
            client.list_dashboards(base_url, auth_header, base_id),
            client.list_apps(base_url, auth_header, base_id),
            *[_fetch_subdoc(s) for s in subdoc_ids],
        )
        tables, dashboards, apps = gathered[0], gathered[1], gathered[2]
        subdoc_entries = list(gathered[3:])
        subdocs_degraded = any(e.get("name") is None for e in subdoc_entries)
    else:
        gathered = await _gather_cancellable(
            client.list_tables(base_url, auth_header, base_id),
            client.list_dashboards(base_url, auth_header, base_id),
            client.list_apps(base_url, auth_header, base_id),
        )
        tables, dashboards, apps = gathered[0], gathered[1], gathered[2]
        if subdoc_ids:
            subdoc_entries = [{"kind": "subdoc", "id": s, "name": None} for s in subdoc_ids]
            subdocs_degraded = True

    table_entries: List[Dict[str, Any]] = [
        {
            "kind": "table",
            "id": t["id"],
            "name": t["name"],
            "row_count": t["row_count"],
            "schema": t["schema"],
        }
        for t in tables
    ]
    dashboard_entries: List[Dict[str, Any]] = []
    for d in dashboards:
        d_cfg: Dict[str, Any] = d.get("config") or {}
        dashboard_entries.append({
            "kind": "dashboard",
            "id": d["id"],
            "name": d["name"],
            "component_count": len(d_cfg.get("components") or []),
        })
    app_entries: List[Dict[str, Any]] = []
    for a in apps:
        a_cfg: Dict[str, Any] = a.get("config") or {}
        app_entries.append({
            "kind": "app",
            "id": a["id"],
            "name": a["name"],
            "source_preview": (a_cfg.get("source") or "")[:200],
        })

    # order like the sidebar: by entry_order position, unregistered ones stable-appended
    order_pos: Dict[Any, int] = {}
    for i, e in enumerate(entry_order):
        if isinstance(e, dict):
            e = cast(Dict[str, Any], e)
            if e.get("kind") and e.get("id"):
                order_pos[(e["kind"], e["id"])] = i
    all_entries = table_entries + dashboard_entries + app_entries + subdoc_entries
    ordered = [
        e for _, e in sorted(
            enumerate(all_entries),
            key=lambda ie: (order_pos.get((ie[1]["kind"], ie[1]["id"]), float("inf")), ie[0]),
        )
    ]

    out = {
        "success": True,
        "base": {"id": base_id, "name": base["name"], "description": base["description"]},
        "entries": ordered,
    }
    if subdocs_degraded:
        out["subdocs_degraded"] = True
    return out


# ── table handlers ────────────────────────────────────────────────────────────

async def flowbase_table_create_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    tbl = await client.create_table(
        base_url, auth_header, base["id"], str(args.get("name") or args.get("title") or ""),
        args.get("schema") or args.get("fields") or [],
        owner_agent=args.get("owner_agent"), purpose=args.get("purpose"),
        source_task_id=args.get("source_task_id"),
    )
    return {"success": True, "table": tbl, "table_id": tbl["id"]}


async def flowbase_table_delete_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    table_id = str(args.get("table_id") or "")
    ok = await client.soft_delete_table(base_url, auth_header, base["id"], table_id)
    if not ok:
        raise ValueError(f"table not found: {table_id!r}")
    return {"success": True, "table_id": table_id}


async def flowbase_table_alter_schema_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Evolve a table's fields (add/rename/update/delete/reorder). Op-based, not a
    blind replace: rename keeps the column's row data + rewrites dependent
    formulas; delete refuses a field a formula still depends on."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    table_id = str(args.get("table_id") or "")
    await _require_table(base["id"], table_id, base_url, auth_header)
    ops = args.get("operations")
    tbl = await client.alter_schema(base_url, auth_header, base["id"], table_id, ops)
    return {"success": True, "table": tbl}


# ── row handlers ──────────────────────────────────────────────────────────────

async def flowbase_table_rows_insert_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    table_id = str(args.get("table_id") or "")
    await _require_table(base["id"], table_id, base_url, auth_header)
    rows = args.get("rows")
    if rows is None and isinstance(args.get("row"), dict):
        rows = [args["row"]]
    row_ids = await client.insert_rows(base_url, auth_header, base["id"], table_id, rows)
    return {"success": True, "row_ids": row_ids, "count": len(row_ids)}


async def flowbase_table_rows_query_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    table_id = str(args.get("table_id") or "")
    await _require_table(base["id"], table_id, base_url, auth_header)
    sort, order = _normalize_order_by(args)
    result = await client.query_rows(
        base_url, auth_header, base["id"], table_id,
        filters=args.get("filters") if args.get("filters") is not None else args.get("filter"),
        sort=sort, order=order,
        limit=int(args.get("limit", 100)) if args.get("limit") is not None else 100,
        offset=int(args.get("offset", 0)) if args.get("offset") is not None else 0,
        fields=args.get("fields"),
        group_by=args.get("group_by"), aggregate=args.get("aggregate"), having=args.get("having"),
    )
    return {"success": True, **result}


async def flowbase_table_rows_update_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    table_id = str(args.get("table_id") or "")
    await _require_table(base["id"], table_id, base_url, auth_header)
    row_id = str(args.get("row_id") or "")
    if not row_id:
        raise ValueError("row_id is required")
    data = args.get("data")
    if data is None:
        data = args.get("values")
    result = await client.update_row(base_url, auth_header, base["id"], table_id, row_id, data or {})
    return {"success": True, **result}


async def flowbase_table_rows_delete_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    table_id = str(args.get("table_id") or "")
    await _require_table(base["id"], table_id, base_url, auth_header)
    row_ids = args.get("row_ids")
    filters = args.get("filters") if args.get("filters") is not None else args.get("filter")
    n = await client.delete_rows(base_url, auth_header, base["id"], table_id, row_ids=row_ids, filters=filters)
    return {"success": True, "deleted": n}


# ── dashboard handlers ────────────────────────────────────────────────────────

async def flowbase_dashboard_create_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Create a dashboard; grid layout is auto-computed from component types."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    name = str(args.get("name") or args.get("title") or "").strip()
    raw: List[Any] = args.get("components") or []
    if not isinstance(raw, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— raw 来自 Agent 传入的 JSON 参数，运行时类型不受静态声明保证
        raise ValueError("components must be a list")
    comps = [
        _normalize_component(cast(Dict[str, Any], c), i)
        for i, c in enumerate(raw) if isinstance(c, dict)
    ]
    layout = _auto_layout(comps)
    dash = await client.create_dashboard(base_url, auth_header, base["id"], name, {"layout": layout, "components": comps})
    return {"success": True, "dashboard_id": dash["id"], "dashboard": dash}


async def flowbase_dashboard_read_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Return the dashboard config + each component's resolved aggregate/rows in
    one call (components resolved server-side in parallel), so the Agent needn't
    read the config then query each source table itself."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    dash = await _require_dashboard(base["id"], str(args.get("dashboard_id") or ""), base_url, auth_header)
    results = await client.query_dashboard(base_url, auth_header, base["id"], dash["id"])
    return {"success": True, "dashboard": dash, "results": results}


async def flowbase_dashboard_edit_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Rename and/or replace the dashboard's components (whole-config replace —
    a dashboard's components are self-contained state; layout is re-auto-packed)."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    dash = await _require_dashboard(base["id"], str(args.get("dashboard_id") or ""), base_url, auth_header)
    name = args.get("name")
    components = args.get("components")
    kwargs: Dict[str, Any] = {}
    if name is not None and str(name).strip():
        kwargs["name"] = str(name)
    if components is not None:
        if not isinstance(components, list):
            raise ValueError("components must be a list")
        components_list = cast(List[Any], components)
        comps = [
            _normalize_component(cast(Dict[str, Any], c), i)
            for i, c in enumerate(components_list) if isinstance(c, dict)
        ]
        cfg: Dict[str, Any] = dict(dash.get("config") or {})
        cfg["components"] = comps
        cfg["layout"] = _auto_layout(comps)
        kwargs["config"] = cfg
    if not kwargs:
        raise ValueError("provide name and/or components")
    updated = await client.patch_dashboard(base_url, auth_header, base["id"], dash["id"], **kwargs)
    return {"success": True, "dashboard": updated}


async def flowbase_dashboard_delete_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    dash_id = str(args.get("dashboard_id") or "")
    ok = await client.delete_dashboard(base_url, auth_header, base["id"], dash_id)
    if not ok:
        raise ValueError(f"dashboard not found: {dash_id!r}")
    return {"success": True, "dashboard_id": dash_id}


# ── app handlers ──────────────────────────────────────────────────────────────
# An app = a self-contained HTML+CSS+JS blob the Agent authors; the frontend runs
# it in a locked-down sandbox iframe and proxies data reads through a postMessage
# bridge (base-scoped, read-only by default). We store the source + a small policy
# blob in ``config``; ``_normalize_app`` sanitizes the Agent-supplied pieces.
#
# Two authoring models share the same stored shape:
#   * single-file — ``config.source`` is the HTML the Agent wrote directly;
#   * multi-file  — the Agent writes a ``config.sources`` file map (import/export
#     across .js files) and ``config.source`` is the esbuild-bundled, single-file
#     *derived* artifact. The runtime only ever reads ``config.source``, so it is
#     oblivious to which model produced it (``config.sources`` is authoring-only).
_APP_SOURCE_MAX = 2_000_000  # characters in the served product (not gzip bytes)
_REACT_APP_SOURCE_MAX = 800_000
_APP_RUNTIMES = ("html", "react-v1")


def _normalize_app_config(
    *, source: Any, sources: Any = None, runtime: Any = None, permissions: Any = None,
    tables_declared: Any = None, platform: Any = None, base: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Coerce Agent-supplied app fields into the stored ``config`` shape.
    ``source`` is the (possibly bundled) HTML document served at runtime; ``sources``
    is the optional authoring-time file map that produced it; ``permissions`` is a
    legacy policy blob. The product bridge instead limits writes to this app's
    ``tables_declared`` entries."""
    src = source if isinstance(source, str) else ""
    rt = str(runtime or "html").strip().lower()
    if rt not in _APP_RUNTIMES:
        raise ValueError(f"不支持的 app runtime：{rt!r}（可用：html、react-v1）")
    source_max = _REACT_APP_SOURCE_MAX if rt == "react-v1" else _APP_SOURCE_MAX
    if len(src) > source_max:
        raise ValueError(
            f"打包后产物过大（{len(src)} > {source_max} 字符，runtime={rt}）——请精简源码"
        )
    cfg: Dict[str, Any] = {"source": src, "sdk_version": 1}
    # authoring-time multi-file source map (opaque to the runtime; kept so future
    # edits can re-bundle from real files instead of the derived blob).
    if isinstance(sources, dict) and sources:
        cfg["sources"] = sources
    cfg["runtime"] = rt
    # target platform for the rendered app (drives safe-area / device shim). Default web.
    plat = str(platform or "web").strip().lower()
    cfg["platform"] = plat if plat in ("web", "mobile") else "web"
    # Keep the field for backwards-compatible readers. Runtime authorization is
    # the Base-local tables_declared allowlist, not this legacy flag.
    cfg["permissions"] = {"write": True}
    if isinstance(tables_declared, list):
        tables_declared_list = cast(List[Any], tables_declared)
        cfg["tables_declared"] = [str(t) for t in tables_declared_list if t]
    return cfg


# ── app source validation (Tier-2: reject corrupt edits before they persist) ──
# Two cheap, high-signal, low-false-positive checks run before any app source is
# written (create / full-replace / incremental edit):
#   1. HTML: parsed <script>/<style> containers must close — the dominant
#      corruption mode of a bad edit is a truncated / cut tag block. Deliberately
#      narrow (raw JS/CSS text is ignored; no html/head/body requirement) so
#      valid HTML never trips it.
#   2. JS: every inline <script> body must parse. We shell out to ``node --check``
#      (a real JS parser) rather than Python's ``ast.parse`` (that parses *Python*
#      and would reject almost all valid JS). If ``node`` is unavailable the JS
#      check is skipped — failing open beats blocking a legitimate write.
# A failing check raises ValueError, which the dispatcher turns into
# ``{success: False, error: ...}`` and the write never happens.

# script types we treat as JS (others, e.g. application/json data islands, are skipped)
_JS_SCRIPT_TYPES = frozenset({
    "", "module", "text/javascript", "application/javascript",
    "text/ecmascript", "application/ecmascript", "text/babel", "text/jsx",
})


class _InlineScriptExtractor(HTMLParser):
    """Pull the bodies of inline (non-``src``, JS-typed) ``<script>`` tags out of an
    HTML document. HTMLParser handles script CDATA mode, so ``<`` inside JS is not
    mis-parsed as markup. ``unclosed`` flags a ``<script>`` that never closed."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: List[str] = []
        self._grab = False
        self._buf: List[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag != "script":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        typ = a.get("type", "").strip().lower()
        # external ref (has src) → no inline body; non-JS type → not our concern
        self._grab = ("src" not in a) and (typ in _JS_SCRIPT_TYPES)
        self._buf = []

    @override
    def handle_data(self, data: str) -> None:
        if self._grab:
            self._buf.append(data)

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._grab:
            self.scripts.append("".join(self._buf))
            self._grab = False

    @property
    def unclosed(self) -> bool:
        return self._grab


def _check_html_structure(source: str) -> None:
    """Validate real HTML containers, ignoring tag-like JS/CSS raw text."""
    bundler.check_html_structure(source)


async def _node_syntax_error(code: str, *, as_module: bool) -> Optional[str]:
    """Return None if ``node`` accepts ``code`` (in the given mode) OR node is
    unavailable / errored non-syntactically (fail open); else its error text."""
    if not _NODE_BIN:
        return None
    argv = [_NODE_BIN, "--check", "--input-type", "module" if as_module else "commonjs", "-"]
    try:
        returncode, err = await bundler.run_subprocess(
            argv, stdin=code.encode("utf-8"), timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None  # never block a write because the checker itself misbehaved
    if returncode == 0:
        return None
    return (err.decode("utf-8", "replace").strip() or "语法错误")[:400]


async def _validate_app_source(source: Any) -> None:
    """Structurally validate an app's HTML source before it is persisted.
    No-op for empty/non-string source (e.g. an edit that only touches permissions)."""
    if not isinstance(source, str) or not source.strip():
        return
    _check_html_structure(source)
    extractor = _InlineScriptExtractor()
    try:
        extractor.feed(source)
        extractor.close()
    except Exception:
        # HTMLParser is lenient and rarely raises; if it does, don't hard-fail the
        # write on the extractor — the tag-balance check above already caught the
        # high-signal corruption. Skip JS validation for this (odd) document.
        return
    if extractor.unclosed:
        raise ValueError("HTML 结构不完整：存在未闭合的 <script> 标签，已拒绝写入")
    for idx, code in enumerate(extractor.scripts, start=1):
        if not code.strip():
            continue
        # valid if EITHER module or classic(script) parse accepts it — maximizes
        # acceptance (import/export/top-level-await vs sloppy-mode) so we only
        # reject genuinely broken syntax, never a valid-but-wrong-mode snippet.
        err = await _node_syntax_error(code, as_module=True)
        if err is None:
            continue
        err_script = await _node_syntax_error(code, as_module=False)
        if err_script is None:
            continue
        raise ValueError(
            f"app 源码中第 {idx} 段 <script> 存在 JS 语法错误，已拒绝写入：{err_script}"
        )


# ── multi-file edit ops ───────────────────────────────────────────────────────
# A file-granular edit applies a list of ops onto the current ``sources`` map and
# returns the new map + the paths it touched. Each op names one ``path`` and picks
# exactly one verb: anchor (old_string+new_string, unique swap), full-write
# (content — creates the file if new), or delete. The map is re-bundled afterwards.

def _apply_file_edits(cur: Dict[str, Any], edits: List[Any]) -> Tuple[Dict[str, Any], List[str]]:
    m = dict(cur)
    changed: List[str] = []
    for i, op in enumerate(edits):
        if not isinstance(op, dict):
            raise ValueError(f"edits[{i}] 必须是对象 {{path, ...}}")
        op = cast(Dict[str, Any], op)
        rel = bundler.safe_relpath(op.get("path") or "")  # validates path safety
        is_delete = op.get("delete") is True or str(op.get("op") or "").lower() == "delete"
        content = op.get("content")
        old_s, new_s = op.get("old_string"), op.get("new_string")
        anchor = old_s is not None or new_s is not None
        if is_delete:
            if rel not in m:
                raise ValueError(f"edits[{i}]：要删除的文件不存在：{rel!r}")
            del m[rel]
        elif anchor:
            if content is not None:
                raise ValueError(f"edits[{i}]：content 不能与 old_string/new_string 同用")
            if old_s is None or new_s is None:
                raise ValueError(f"edits[{i}]：锚点编辑需同时提供 old_string 与 new_string")
            if not isinstance(old_s, str) or not isinstance(new_s, str):
                raise ValueError(f"edits[{i}]：old_string / new_string 必须是字符串")
            if old_s == "":
                raise ValueError(f"edits[{i}]：old_string 不能为空")
            if old_s == new_s:
                raise ValueError(f"edits[{i}]：new_string 不能与 old_string 相同")
            if rel not in m:
                raise ValueError(f"edits[{i}]：要编辑的文件不存在：{rel!r}")
            hits = m[rel].count(old_s)
            if hits == 0:
                raise ValueError(f"edits[{i}]（{rel}）：old_string 未找到——需与文件逐字符匹配")
            if hits > 1:
                raise ValueError(f"edits[{i}]（{rel}）：old_string 不唯一，命中 {hits} 处，请加上下文")
            m[rel] = m[rel].replace(old_s, new_s)
        elif content is not None:
            if not isinstance(content, str):
                raise ValueError(f"edits[{i}]：content 必须是字符串")
            m[rel] = content  # add or full-replace
        else:
            raise ValueError(
                f"edits[{i}]：需提供 content（整写/新增）或 old_string+new_string（锚点）或 delete=true"
            )
        changed.append(rel)
    return m, changed


async def flowbase_app_create_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Create an app. Two authoring inputs (pick one):
      * ``sources`` — a multi-file map (import/export across files); bundled to a
        single HTML document before it is stored + served;
      * ``source`` — a single self-contained HTML document, stored as-is.
    The runtime always renders the resulting single-file document in a sandboxed
    iframe, talking to data only through the controlled FlowBaseSDK bridge."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    name = str(args.get("name") or args.get("title") or "").strip()
    runtime = str(args.get("runtime") or "html").strip().lower()
    if runtime not in _APP_RUNTIMES:
        raise ValueError(f"不支持的 app runtime：{runtime!r}（可用：html、react-v1）")

    sources_arg = args.get("sources")
    if sources_arg is not None:
        src_map = bundler.normalize_sources(sources_arg, runtime=runtime)   # BundleError ⊂ ValueError
        bundled = await bundler.bundle_app(src_map, runtime=runtime, name=name)
    elif args.get("source") is not None:
        if runtime == "react-v1":
            raise ValueError("react-v1 必须使用 sources，并提供 main.jsx；不接受单文件 source")
        src_map = None
        bundled = args.get("source")
    else:
        raise ValueError("请提供 sources（多文件源码 map）或 source（单份 HTML）二者之一")

    cfg = _normalize_app_config(
        source=bundled,
        sources=src_map,
        runtime=runtime,
        permissions=args.get("permissions"),
        tables_declared=args.get("tables_declared"),
        platform=args.get("platform"),
        base=base,
    )
    await _validate_app_source(cfg["source"])
    app = await client.create_app(base_url, auth_header, base["id"], name, cfg)
    return {"success": True, "app_id": app["id"], "app": app}


async def flowbase_app_read_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Read an app plus the schema of every live Table in the Base (so the Agent has
    the field ids its code queries).

    Granularity depends on the app's authoring model:
      * single-file app — returns its ``config.source`` in full, as before;
      * multi-file app — by default returns only the **file tree** (path + byte
        size), *not* the (potentially large) file bodies or the derived bundle. Pass
        ``paths=[...]`` to get the full text of specific files."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    app = await _require_app(base["id"], str(args.get("app_id") or ""), base_url, auth_header)
    tables = [
        {"id": t["id"], "name": t["name"], "schema": t["schema"], "row_count": t["row_count"]}
        for t in await client.list_tables(base_url, auth_header, base["id"])
    ]

    cfg: Dict[str, Any] = app.get("config") or {}
    sources_val = cfg.get("sources")
    sources: Optional[Dict[str, Any]] = (
        cast(Dict[str, Any], sources_val) if isinstance(sources_val, dict) else None
    )
    if sources is None:
        # legacy single-file: hand back the whole app (source included) as before.
        return {"success": True, "app": app, "tables": tables}

    # multi-file: default to a slim tree view; strip the derived bundle + file
    # bodies from the echoed config so the read stays cheap.
    tree = [{"path": p, "bytes": len(c)} for p, c in sorted(sources.items())]
    slim_cfg = {k: v for k, v in cfg.items() if k not in ("source", "sources")}
    out: Dict[str, Any] = {
        "success": True,
        "multi_file": True,
        "app": {**app, "config": slim_cfg},
        "files": tree,
        "tables": tables,
    }
    paths = args.get("paths")
    if paths is not None:
        if not isinstance(paths, list):
            raise ValueError("paths 必须是字符串数组（要取全文的文件路径）")
        paths_any = cast(List[Any], paths)
        if not all(isinstance(p, str) for p in paths_any):
            raise ValueError("paths 必须是字符串数组（要取全文的文件路径）")
        paths_list = cast(List[str], paths_any)
        selected: Dict[str, Any] = {}
        for p in paths_list:
            rel = bundler.safe_relpath(p)
            if rel not in sources:
                raise ValueError(f"文件不存在：{p!r}（用不带 paths 的读取查看文件树）")
            selected[rel] = sources[rel]
        out["file_contents"] = selected
    else:
        out["hint"] = "多文件 app：默认只返回文件树；用 paths=[\"index.js\", …] 取指定文件全文。"
    return out


async def flowbase_app_edit_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    """Rename and/or update an app's source / permissions.

    The source-editing verbs depend on the app's authoring model:

    *Multi-file* (app has a ``sources`` map — or you migrate a single-file app to
    one by passing ``sources``):
      * ``sources`` — replace the whole file map;
      * ``edits`` — a list of file ops, each ``{path, ...}`` picking one verb:
        anchor ``{path, old_string, new_string}`` (unique swap in that file) /
        full-write ``{path, content}`` (creates the file if new) / delete
        ``{path, delete:true}``.
      The map is re-bundled to a single HTML document after the edits.

    *Single-file* (legacy — app has no ``sources``):
      * ``source`` — replace the whole HTML document; or
      * ``old_string`` + ``new_string`` — swap one exact, *unique* snippet.

    Either way the resulting document is validated (HTML script/style balance + JS
    syntax; multi-file also passes through esbuild) before it is written; a failure
    aborts the write and nothing is persisted. The two models can't be mixed in one
    call."""
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    app = await _require_app(base["id"], str(args.get("app_id") or ""), base_url, auth_header)
    cur: Dict[str, Any] = dict(app.get("config") or {})
    cur_sources_val = cur.get("sources")
    cur_sources: Optional[Dict[str, Any]] = (
        cast(Dict[str, Any], cur_sources_val) if isinstance(cur_sources_val, dict) else None
    )
    target_runtime = str(args.get("runtime") or cur.get("runtime") or "html").strip().lower()
    if target_runtime not in _APP_RUNTIMES:
        raise ValueError(f"不支持的 app runtime：{target_runtime!r}（可用：html、react-v1）")

    name = args.get("name")
    kwargs: Dict[str, Any] = {}
    if name is not None and str(name).strip():
        kwargs["name"] = str(name)

    sources_arg, edits_arg = args.get("sources"), args.get("edits")
    full_source = args.get("source")
    old_string, new_string = args.get("old_string"), args.get("new_string")
    multi_edit = sources_arg is not None or edits_arg is not None
    legacy_edit = full_source is not None or old_string is not None or new_string is not None
    if multi_edit and legacy_edit:
        raise ValueError("多文件编辑（sources/edits）不能与单文件编辑（source/old_string）在同一次调用混用")
    if legacy_edit and cur_sources is not None:
        raise ValueError("该 app 使用多文件源码：请用 edits/sources 编辑，而非 source/old_string+new_string")

    meta_touch = (
        args.get("permissions") is not None
        or args.get("platform") is not None
        or args.get("tables_declared") is not None
        or args.get("runtime") is not None
    )
    rebuild_react_title = target_runtime == "react-v1" and name is not None
    touches_config = multi_edit or legacy_edit or meta_touch or rebuild_react_title

    out_extra: Dict[str, Any] = {}
    new_source: Any = None      # derived HTML to write (None → keep stored)
    new_sources: Any = None     # authoring map to write (None → keep stored)

    if multi_edit:
        # build the new file map, then bundle it to the served single-file document.
        base_map: Dict[str, Any]
        if sources_arg is not None:
            if not isinstance(sources_arg, dict):
                raise ValueError("sources 必须是非空对象（文件路径 → 文件内容）")
            base_map = cast(Dict[str, Any], sources_arg)
        elif cur_sources is not None:
            base_map = dict(cur_sources)
        else:
            raise ValueError("该 app 尚无多文件源码：请先用 sources 传入完整文件结构，再用 edits 增量编辑")
        if edits_arg is not None:
            if not isinstance(edits_arg, list):
                raise ValueError("edits 必须是非空的文件操作列表")
            if not edits_arg:
                raise ValueError("edits 必须是非空的文件操作列表")
            edits_list = cast(List[Any], edits_arg)
            base_map, out_extra["files_changed"] = _apply_file_edits(base_map, edits_list)
        new_sources = bundler.normalize_sources(base_map, runtime=target_runtime)
        new_source = await bundler.bundle_app(
            new_sources, runtime=target_runtime,
            name=str(name).strip() if name is not None else str(app.get("name") or ""),
        )
    elif legacy_edit:
        incremental = old_string is not None or new_string is not None
        if incremental:
            if old_string is None or new_string is None:
                raise ValueError("增量编辑需同时提供 old_string 与 new_string")
            if not isinstance(old_string, str) or not isinstance(new_string, str):
                raise ValueError("old_string / new_string 必须是字符串")
            if old_string == "":
                raise ValueError("old_string 不能为空")
            if old_string == new_string:
                raise ValueError("new_string 不能与 old_string 相同（那样不会产生任何改动）")
            base_source = full_source if full_source is not None else cur.get("source")
            if not isinstance(base_source, str) or base_source == "":
                raise ValueError("当前 app 没有可供增量编辑的源码")
            hits = base_source.count(old_string)
            if hits == 0:
                raise ValueError("old_string 在源码中未找到——需与源码逐字符（含缩进/换行）完全匹配")
            if hits > 1:
                raise ValueError(
                    f"old_string 不唯一：命中 {hits} 处。请在 old_string 中加入更多上下文使其唯一后重试"
                )
            new_source = base_source.replace(old_string, new_string)
            out_extra["replaced_count"] = hits  # == 1 (uniqueness enforced above)
        else:
            new_source = full_source

    if touches_config:
        if new_source is None and cur_sources is not None and (
            args.get("runtime") is not None or rebuild_react_title
        ):
            new_sources = bundler.normalize_sources(cur_sources, runtime=target_runtime)
            new_source = await bundler.bundle_app(
                new_sources, runtime=target_runtime,
                name=str(name).strip() if name is not None else str(app.get("name") or ""),
            )
        if target_runtime == "react-v1" and new_source is None:
            if cur_sources is None:
                raise ValueError("切换到 react-v1 时必须提供包含 main.jsx 的 sources")
        if new_source is None:
            new_source = cur.get("source")
        if new_sources is None:
            new_sources = cur_sources
        # Tier-2: validate the resulting served document before writing; abort on failure.
        await _validate_app_source(new_source)
        cfg = _normalize_app_config(
            source=new_source,
            sources=new_sources,
            runtime=target_runtime,
            permissions=args["permissions"] if args.get("permissions") is not None else cur.get("permissions"),
            tables_declared=args.get("tables_declared") if args.get("tables_declared") is not None else cur.get("tables_declared"),
            platform=args["platform"] if args.get("platform") is not None else cur.get("platform"),
            base=base,
        )
        # 方案 A：_normalize_app_config 从零重建 config，只吐白名单字段——前端「小应用信息」面板写在
        # config 上的 icon / settings（如 settings.disableBackSwipe）不在白名单里。这里把它们从当前
        # config 显式带回，避免 Agent 改源码时把用户在面板里设的这些元数据抹掉。
        for _k in ("icon", "settings"):
            if _k in cur:
                cfg[_k] = cur[_k]
        kwargs["config"] = cfg

    if not kwargs:
        raise ValueError("provide name and/or runtime / sources/edits (multi-file) / source·old_string+new_string (single-file) / tables_declared / permissions / platform")
    updated = await client.update_app(base_url, auth_header, base["id"], app["id"], **kwargs)
    return {"success": True, "app": updated, **out_extra}


async def flowbase_app_delete_handler(
    *, args: Dict[str, Any], owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    base = await _require_owned_base(str(args.get("base_id") or ""), owner_user_id, base_url, auth_header)
    app_id = str(args.get("app_id") or "")
    ok = await client.delete_app(base_url, auth_header, base["id"], app_id)
    if not ok:
        raise ValueError(f"app not found: {app_id!r}")
    return {"success": True, "app_id": app_id}


# ── dispatch ────────────────────────────────────────────────────────────────

_HANDLERS = {
    "flowbase_base_create": flowbase_base_create_handler,
    "flowbase_content_list": flowbase_content_list_handler,
    "flowbase_table_create": flowbase_table_create_handler,
    "flowbase_table_delete": flowbase_table_delete_handler,
    "flowbase_table_alter_schema": flowbase_table_alter_schema_handler,
    "flowbase_table_rows_insert": flowbase_table_rows_insert_handler,
    "flowbase_table_rows_update": flowbase_table_rows_update_handler,
    "flowbase_table_rows_delete": flowbase_table_rows_delete_handler,
    "flowbase_table_rows_query": flowbase_table_rows_query_handler,
    "flowbase_dashboard_create": flowbase_dashboard_create_handler,
    "flowbase_dashboard_read": flowbase_dashboard_read_handler,
    "flowbase_dashboard_edit": flowbase_dashboard_edit_handler,
    "flowbase_dashboard_delete": flowbase_dashboard_delete_handler,
    "flowbase_app_create": flowbase_app_create_handler,
    "flowbase_app_read": flowbase_app_read_handler,
    "flowbase_app_edit": flowbase_app_edit_handler,
    "flowbase_app_delete": flowbase_app_delete_handler,
}


async def execute_flowbase_tool(
    function_name: str, args: Any, *, owner_user_id: str,
    base_url: Optional[str] = None, auth_header: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch a ``flowbase_*`` tool call. ``ValueError`` / ``LookupError`` from
    the store become ``{"success": False, "error": ...}`` so the LLM sees a clean
    message rather than a traceback."""
    handler = _HANDLERS.get(function_name)
    if handler is None:
        return {"success": False, "error": f"unknown flowbase tool: {function_name}"}
    call_args: Dict[str, Any] = cast(Dict[str, Any], args) if isinstance(args, dict) else {}
    try:
        return await handler(
            args=call_args, owner_user_id=owner_user_id, base_url=base_url, auth_header=auth_header
        )
    except (ValueError, LookupError) as e:
        return {"success": False, "error": str(e)}


# ── tool schemas (litellm function defs) ────────────────────────────────────

# Every base_id param also accepts the Base's FlowDoc tree node id (the id an
# agent gets from doc_get_tree). The server resolves node_id -> base_id via
# get_base_by_flowdoc_item, so an agent never has to translate it by hand.
_BASE_ID_DESC = "Base id，或该 Base 在 FlowDoc 树中的节点 id（item_id，来自 doc_get_tree）。"

_FIELD_DEF_DESC = (
    "字段定义列表，每项 {name, type, options?}。type ∈ text/long_text/number/checkbox/"
    "select/multi_select/date/datetime/url/email/link/formula。link 字段用 options.table_id "
    "指向同一 Base 内另一张表（值存被引用行的 row_id；该行被删时本格自动清空）。"
    "formula 字段用 options.formula_expression 写公式（如 '{成本} * {数量}'）：以 {字段名} "
    "引用其它字段，支持 + - * / 和括号，以及聚合函数 SUM/AVG/COUNT/MIN/MAX（聚合作用于整列、"
    "结果重复到每行）；公式值由系统预计算物化，只读、不能直接赋值。"
    "select/multi_select 可用 options.choices 列出可选项。字段 id 由系统分配（field_NNN），"
    "行数据以 field id 为键。"
)

_FILTER_DESC = (
    "筛选条件列表，每项 {field, op, value}。field 为字段 id 或内置列 "
    "(row_id/row_order/created_at/updated_at)；op ∈ eq/ne/gt/gte/lt/lte/contains/"
    "startswith/in/is_null/not_null。"
)

_COMPONENT_DESC = (
    "组件列表，每项 {type, table_id, title?, ...}。type=metric 单值指标卡（给单个 aggregate、"
    "不用 group_by）；type=chart 图表（chart_type ∈ bar/line/pie，用 group_by 做类目 + aggregate 做值）；"
    "type=pivot 透视表（group_by=[行字段id, 列字段id]，单个 aggregate）；type=view 原始行表"
    "（可选 fields 投影 + filters + limit）。group_by=字段 id 列表；"
    "aggregate=[{function(sum/avg/count/min/max), field, alias?}]；filters=[{field,op,value}]。\n"
    "时间轴补齐：把 group_by 写成对象 {fields:[日期字段id], granularity:'day'|'week'|'month', "
    "fill:true, range?:{from,to}} 即可按日/周/月分桶并补齐空缺日期——没有数据的日期也会留一个"
    "空位（聚合值为 null，代表「无数据」而非 0，折线图据此可跳过或断开）。折线/柱状按日期看趋势时建议开启。"
    "order_by=按某分组字段或聚合 alias 排序（如 'field_001' 升序 / 'field_001 desc' 降序，"
    "折线/柱状按日期字段排序常用）。坐标与尺寸由后端自动排版，无需传 layout。\n"
    "可选 transform={fn, key, value, predicate?}：对查询结果做读时时序加工（跨行/连续/累计类，"
    "先用 group_by 出一条按日期排序的序列，再折叠）。fn 取值："
    "streak=连续达标天数（截至今天的最长连续区间，key=日期分组字段、value=聚合 alias、"
    "predicate={op,value} 定义达标，默认 value>0）；growth_rate=环比增长率（序列最后两点，默认百分数）；"
    "running_total=累计（前缀和，出累计序列+总计）；cumulative_goal=累计达标次数（按 predicate 计数）。"
    "例：连续运动天数 = {type:'metric', group_by:['field_日期'], "
    "aggregate:[{function:'count',field:'*',alias:'cnt'}], order_by:'field_日期', "
    "transform:{fn:'streak', key:'field_日期', value:'cnt', predicate:{op:'gt',value:0}}}。"
)

# base ------------------------------------------------------------------------
TOOL_FB_BASE_CREATE = {
    "type": "function",
    "function": {
        "name": "flowbase_base_create",
        "description": (
            "创建一个 FlowBase（轻量结构化数据库容器），并在 FlowDoc 树里挂一个 flowbase 指针节点。"
            "返回 base_id 与 flowdoc_node_id。之后用 flowbase_table_create 建表、flowbase_dashboard_create 建仪表盘。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Base 名称。"},
                "description": {"type": "string", "description": "可选说明。"},
                "parent_id": {
                    "type": "string",
                    "description": "可选。FlowDoc 树中父节点 id；不传或空字符串 \"\" 则创建在用户正式根目录下。用户要求创建的正式多维表格/Base 属交付物，应放入正式目录（遵从指定目录或结合上下文与 doc_get_tree 合理落位；真不清楚时用 ask_user_question 给出真实目录选项）；仅临时/过程性中间表或用户明确要求放「Flops草稿区」时才传 \"@drafts\"。",
                },
            },
            "required": ["title"],
        },
    },
}

# content list ----------------------------------------------------------------
TOOL_FB_CONTENT_LIST = {
    "type": "function",
    "function": {
        "name": "flowbase_content_list",
        "description": (
            "【单 Base 清单】列出**某个已知 Base** 里的全部条目（表 / 仪表盘 / 内嵌文档），"
            "按侧栏顺序混排返回。每个条目带 kind 字段，其值即下一步该用的工具前缀："
            "kind='table' → flowbase_table_* / flowbase_table_rows_*（条目直接带回该表的 field schema）；"
            "kind='dashboard' → flowbase_dashboard_*（只给 name+组件数概览，深读用 flowbase_dashboard_read）；"
            "kind='subdoc' → 用 FlowDoc 工具（非 flowbase）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"base_id": {"type": "string", "description": _BASE_ID_DESC}},
            "required": ["base_id"],
        },
    },
}

# table -----------------------------------------------------------------------
TOOL_FB_TABLE_CREATE = {
    "type": "function",
    "function": {
        "name": "flowbase_table_create",
        "description": "在已有 Base 下新增一张数据表（含初始字段）。返回 table_id 与带 field id 的 schema。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "name": {"type": "string", "description": "表名。"},
                "schema": {"type": "array", "items": {"type": "object"}, "description": _FIELD_DEF_DESC},
                "owner_agent": {"type": "string", "description": "可选。目录：所属 agent。"},
                "purpose": {"type": "string", "description": "可选。目录：用途。"},
                "source_task_id": {"type": "string", "description": "可选。目录：来源任务 id。"},
            },
            "required": ["base_id", "name", "schema"],
        },
    },
}

TOOL_FB_TABLE_DELETE = {
    "type": "function",
    "function": {
        "name": "flowbase_table_delete",
        "description": "软删一张表（物理表 30 天后由 GC 清理）。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "table_id": {"type": "string", "description": "表 id。"},
            },
            "required": ["base_id", "table_id"],
        },
    },
}

TOOL_FB_TABLE_ALTER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "flowbase_table_alter_schema",
        "description": (
            "增删改表字段（op 粒度，非整块替换）：rename 会保留该列所有行数据并自动改写依赖公式，"
            "delete 会拦截被公式依赖的字段。operations 为操作列表。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "table_id": {"type": "string", "description": "表 id。"},
                "operations": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "操作列表，每项之一：{op:add, field:{name,type,options?}, index?} / "
                        "{op:rename, field_id, name} / {op:update, field_id, type?, options?} / "
                        "{op:delete, field_id} / {op:reorder, field_ids:[...]}。"
                    ),
                },
            },
            "required": ["base_id", "table_id", "operations"],
        },
    },
}

# rows ------------------------------------------------------------------------
TOOL_FB_ROWS_INSERT = {
    "type": "function",
    "function": {
        "name": "flowbase_table_rows_insert",
        "description": "向某表批量插入行。每行是 {field_id: value} 字典。返回新行的 row_ids。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "table_id": {"type": "string", "description": "表 id。"},
                "rows": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "行数组，每项 {field_id: value}。link 字段值填被引用行的 row_id。",
                },
            },
            "required": ["base_id", "table_id", "rows"],
        },
    },
}

TOOL_FB_ROWS_QUERY = {
    "type": "function",
    "function": {
        "name": "flowbase_table_rows_query",
        "description": (
            "查询某表的行，支持筛选/排序/分页/字段投影，以及只读分组聚合。"
            "给定 group_by 或 aggregate 时返回 groups（分组聚合结果），否则返回 rows。"
            "聚合可做「按日期分组统计 PSNR 均值」这类实验对照。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "table_id": {"type": "string", "description": "表 id。"},
                "filters": {"type": "array", "items": {"type": "object"}, "description": _FILTER_DESC},
                "order_by": {"type": "string", "description": "排序字段 id，可写 \"field desc\"。"},
                "limit": {"type": "integer", "description": "返回上限（默认 100）。"},
                "offset": {"type": "integer", "description": "分页偏移（默认 0）。"},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "字段投影：只返回这些 field id。"},
                "group_by": {
                    "description": (
                        "分组字段 id 列表（触发聚合模式）。也支持对象形式做时间轴补齐："
                        "{fields:[日期字段id], granularity:'day'|'week'|'month', fill:true, "
                        "range?:{from,to}}——把单个 date/datetime 字段按日/周/月分桶，fill=true 时"
                        "补齐区间内所有空桶（缺失桶的聚合值为 null，代表「无数据」而非 0）。"
                        "range 缺省时取数据的最早/最晚桶。granularity/fill 只能用于单个日期分组字段。"
                    ),
                    "anyOf": [
                        {"type": "array", "items": {"type": "string"}},
                        {
                            "type": "object",
                            "properties": {
                                "fields": {"type": "array", "items": {"type": "string"}},
                                "granularity": {"type": "string", "enum": ["day", "week", "month"]},
                                "fill": {"type": "boolean"},
                                "range": {"type": "object"},
                            },
                            "required": ["fields"],
                        },
                    ],
                },
                "aggregate": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "聚合列表，每项 {field, function, alias?}，function ∈ sum/avg/count/min/max。count 可省略 field。",
                },
                "having": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "对聚合结果再筛选，每项 {alias, op, value}，op ∈ eq/ne/gt/gte/lt/lte。",
                },
            },
            "required": ["base_id", "table_id"],
        },
    },
}

TOOL_FB_ROWS_UPDATE = {
    "type": "function",
    "function": {
        "name": "flowbase_table_rows_update",
        "description": "更新单行。data 为 {field_id: value}，value=null 清空该格。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "table_id": {"type": "string", "description": "表 id。"},
                "row_id": {"type": "string", "description": "行 id。"},
                "data": {"type": "object", "description": "要更新的字段 {field_id: value}；null 清空。"},
            },
            "required": ["base_id", "table_id", "row_id", "data"],
        },
    },
}

TOOL_FB_ROWS_DELETE = {
    "type": "function",
    "function": {
        "name": "flowbase_table_rows_delete",
        "description": (
            "批量软删行：传 row_ids 或 filters（二选一，空 filters 会被拒绝以防误删全表）。"
            "删除会级联清空其他表中指向被删行的 link 字段。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "table_id": {"type": "string", "description": "表 id。"},
                "row_ids": {"type": "array", "items": {"type": "string"}, "description": "要删的行 id 列表。"},
                "filters": {"type": "array", "items": {"type": "object"}, "description": _FILTER_DESC},
            },
            "required": ["base_id", "table_id"],
        },
    },
}

# dashboard -------------------------------------------------------------------
TOOL_FB_DASH_CREATE = {
    "type": "function",
    "function": {
        "name": "flowbase_dashboard_create",
        "description": (
            "在某 Base 下创建仪表盘（图表/指标看板）。只需描述各组件的数据来源与聚合，"
            "网格坐标由后端自动排版。返回 dashboard_id。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "name": {"type": "string", "description": "仪表盘名称。"},
                "components": {"type": "array", "items": {"type": "object"}, "description": _COMPONENT_DESC},
            },
            "required": ["base_id", "name"],
        },
    },
}

TOOL_FB_DASH_READ = {
    "type": "function",
    "function": {
        "name": "flowbase_dashboard_read",
        "description": (
            "读取仪表盘：一次返回其配置（components）与每个组件算好的聚合/行数据"
            "（results 按 component id 索引）。无需先读配置再逐表查数。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "dashboard_id": {"type": "string", "description": "仪表盘 id。"},
            },
            "required": ["base_id", "dashboard_id"],
        },
    },
}

TOOL_FB_DASH_EDIT = {
    "type": "function",
    "function": {
        "name": "flowbase_dashboard_edit",
        "description": (
            "编辑仪表盘：改名（name）和/或整块替换组件（components，重发完整数组即增删改）。"
            "网格坐标由后端重新自动排版。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "dashboard_id": {"type": "string", "description": "仪表盘 id。"},
                "name": {"type": "string", "description": "可选。新名称。"},
                "components": {"type": "array", "items": {"type": "object"}, "description": "可选。" + _COMPONENT_DESC},
            },
            "required": ["base_id", "dashboard_id"],
        },
    },
}

TOOL_FB_DASH_DELETE = {
    "type": "function",
    "function": {
        "name": "flowbase_dashboard_delete",
        "description": "软删一个仪表盘。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "dashboard_id": {"type": "string", "description": "仪表盘 id。"},
            },
            "required": ["base_id", "dashboard_id"],
        },
    },
}

# app -------------------------------------------------------------------------
_APP_SOURCE_DESC = (
    "app 的完整源码：一段**自包含的 HTML 文档**（含 <style>/<script>，不引外链、不发网络请求）。"
    "它运行在一个**opaque-origin 沙箱 iframe**里（sandbox=allow-scripts，无 same-origin，CSP 封死网络），"
    "**不能自己访问后端**——所有数据必须通过父页注入的受控桥 `window.FlowBaseSDK`（版本 1）。\n"
    "SDK 契约（全部返回 Promise；名字 name 用**表名/仪表盘名**，父页锁定在本 Base 内解析，找不到即报错）：\n"
    "  FlowBaseSDK.baseId → 本 app 所属 base_id（只读字符串）\n"
    "  FlowBaseSDK.table(name).list() → {schema, row_count}（拿字段 id）\n"
    "  FlowBaseSDK.table(name).query({filter, order_by, limit, offset, fields, group_by, aggregate, having}) "
    "→ {rows,total,...} 或（给了 group_by/aggregate 时）{groups:[{group, aggregates}],...}（同 flowbase_table_rows_query 的语义；"
    "聚合值在 groups[i].aggregates[alias]；filter 项 {field,op,value}）\n"
    "  FlowBaseSDK.table(name).getRow(rowId) → 单行 {row_id, ...data}\n"
    "  FlowBaseSDK.dashboard(name).list() → 本 Base 全部仪表盘概览\n"
    "  FlowBaseSDK.dashboard(name).results() → 该仪表盘 {config, results}（各组件算好的聚合）\n"
    "  FlowBaseSDK.table(name).insert(rows) → 批量插入（rows 为 {field_id:value} 数组）\n"
    "  FlowBaseSDK.table(name).update(rowId, values, {base_version?}) → 更新一行\n"
    "  FlowBaseSDK.table(name).delete(rowIds) → 按明确 row_id 批量删除\n"
    "写操作仅允许本 app 的 tables_declared 中声明的表（可填表名或表 id）；未声明表和跨 Base 一律拒绝。"
    "查询字段用 field id（先 list() 拿）。"
    "iframe 高度自动测量，无需手动设。用 SDK.baseId 而非硬编码 id。示例骨架：\n"
    "  <!doctype html><meta charset=utf-8><body><div id=out>加载中…</div>"
    "<script>FlowBaseSDK.table('健身记录').query({aggregate:[{function:'sum',field:'field_步数',alias:'s'}]})"
    ".then(r=>{out.textContent='总步数 '+(r.groups?.[0]?.aggregates?.s ?? r.rows?.[0]?.field_步数)}).catch(e=>out.textContent='err '+e.message)</script>"
)

_APP_SOURCES_DESC = (
    "【多文件源码，import/export 首选】文件路径→文件内容的对象（map），让你把 app 拆成多个文件用 "
    "ESM `import`/`export` 组织，后端用 esbuild 打包成单份 HTML 再存储/渲染。\n"
    "runtime=html 时必须含 `index.html`，由它内引脚本/样式：`<script type=\"module\" src=\"./index.js\"></script>`、"
    "`<link rel=\"stylesheet\" href=\"./style.css\">`；被引用的本地文件（可再彼此 import，支持子目录如 './lib/util.js'）"
    "会被打包内联进 index.html。\n"
    "runtime=react-v1 时必须含 `main.jsx`，系统生成含 #root 的 HTML 外壳；支持 JSX/TSX、CSS/CSS Modules import、"
    "SVG/常见图片 data URL 内联，允许 bare import 仅限 react、react-dom、react-dom/client、react/jsx-runtime。"
    "其余 bare import（如 lodash）仍拒绝。html runtime 仍只支持相对 import。运行时约束与单文件一致（opaque 沙箱、CSP 封网、受控桥 FlowBaseSDK），"
    "数据仍只能经 SDK 访问。source 与 sources 二选一：给了 sources 就别再给 source。示例：\n"
    "  {\"index.html\": \"<!doctype html><meta charset=utf-8><body><div id=out></div>"
    "<script type=module src=./index.js></script>\", "
    "\"index.js\": \"import {load} from './data.js'; load();\", "
    "\"data.js\": \"export const load=()=>{/* 用 FlowBaseSDK 取数并渲染 */}\"}"
)

_APP_EDITS_DESC = (
    "【多文件 app 的文件级编辑】操作列表，每项 {path, ...} 针对一个文件、三选一动词：\n"
    "① 锚点替换 {path, old_string, new_string}：把该文件里**唯一且逐字符匹配**的片段换掉（小改首选，省 token；"
    "old_string 命中 0 或 >1 处会报错）；\n"
    "② 整写/新增 {path, content}：整体写入该文件内容，文件不存在即新增；\n"
    "③ 删除 {path, delete:true}。\n"
    "多个 op 按序作用于当前文件 map，全部应用后重新打包。只适用于多文件 app；单文件 app 用 source/old_string。"
)

_APP_PLATFORM_DESC = (
    "可选，目标平台：'web'（默认）或 'mobile'。决定渲染态的设备/安全区适配"
    "（mobile 下父页会注入真机安全区并默认给 app 自动内缩）。不确定就省略（按 web）。"
)

TOOL_FB_APP_CREATE = {
    "type": "function",
    "function": {
        "name": "flowbase_app_create",
        "description": (
            "在某 Base 下创建一个自定义**应用页面**（app）：你写自包含 HTML+CSS+JS，"
            "前端把它放进一个锁死的沙箱 iframe 渲染，数据经受控桥 FlowBaseSDK 代理（不能联网、只限本 Base；写仅限 tables_declared）。"
            "适合仪表盘做不出的定制交互界面。\n"
            "源码二选一：**sources**（多文件 map，用 ESM import/export 组织，后端 esbuild 打包成单份 HTML——逻辑稍复杂就用它）"
            "或 **source**（单份自包含 HTML）。建前先 flowbase_content_list / flowbase_table_rows_query 拿字段 id。返回 app_id。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "name": {"type": "string", "description": "应用名称。"},
                "sources": {"type": "object", "description": _APP_SOURCES_DESC},
                "source": {"type": "string", "description": "（与 sources 二选一）单文件模式：" + _APP_SOURCE_DESC},
                "runtime": {"type": "string", "enum": ["html", "react-v1"], "description": "可选，默认 html；react-v1 使用 main.jsx 和平台预置 React 19.2。"},
                "platform": {"type": "string", "enum": ["web", "mobile"], "description": _APP_PLATFORM_DESC},
                "permissions": {
                    "type": "object",
                    "description": "兼容旧调用的权限字段；写入由 tables_declared 白名单控制，write 值不再作为开关。",
                },
                "tables_declared": {
                    "type": "array", "items": {"type": "string"},
                    "description": "该 app 可写的表名/表 id 白名单；未声明的表保持只读。",
                },
            },
            "required": ["base_id", "name"],
        },
    },
}

TOOL_FB_APP_READ = {
    "type": "function",
    "function": {
        "name": "flowbase_app_read",
        "description": (
            "读取一个 app，并附带本 Base 全部表的 schema（tables，含 field id，便于据字段 id 改查询）。\n"
            "单文件 app：返回完整 source 源码。\n"
            "多文件 app：默认只返回**文件树**（files=[{path,bytes}]，省 token），不含文件正文与打包产物；"
            "要读具体文件全文时传 paths=[\"index.js\", \"data.js\"]，其内容在返回的 file_contents 里。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "app_id": {"type": "string", "description": "app id。"},
                "paths": {
                    "type": "array", "items": {"type": "string"},
                    "description": "可选（仅多文件 app）：要取全文的文件路径列表；省略则只返回文件树。",
                },
            },
            "required": ["base_id", "app_id"],
        },
    },
}

TOOL_FB_APP_EDIT = {
    "type": "function",
    "function": {
        "name": "flowbase_app_edit",
        "description": (
            "编辑一个 app：改名（name）、更新源码、和/或改可写表声明（tables_declared；permissions 仅兼容）。源码编辑方式取决于该 app 的组织形态"
            "（用 flowbase_app_read 可知：多文件 app 返回 files 文件树）：\n"
            "【多文件 app】用 edits（文件级操作，**小改首选**）或 sources（整份文件 map 替换），改完后端重新打包。\n"
            "【单文件 app】用 source（整块替换完整 HTML）或 old_string+new_string（替换唯一且逐字符匹配的片段，省 token）。\n"
            "也可给单文件 app 传 sources/edits 把它迁移成多文件。两种形态的编辑参数**不能在同一次调用混用**。\n"
            "写入前都会做结构校验（多文件还经 esbuild 打包校验；HTML <script>/<style> 配平 + 内联 JS 语法），"
            "校验不通过则拒绝写入、不落库。锚点编辑成功返回 replaced_count / files_changed。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "app_id": {"type": "string", "description": "app id。"},
                "name": {"type": "string", "description": "可选。新名称。"},
                "runtime": {"type": "string", "enum": ["html", "react-v1"], "description": "可选。切换构建 runtime；切换时源码必须满足目标入口约定。"},
                "edits": {
                    "type": "array", "items": {"type": "object"},
                    "description": "可选（多文件 app）：" + _APP_EDITS_DESC,
                },
                "sources": {"type": "object", "description": "可选（多文件 app）：整份替换文件 map。" + _APP_SOURCES_DESC},
                "source": {"type": "string", "description": "可选（单文件 app）：整块替换新的完整 HTML 源码。" + _APP_SOURCE_DESC},
                "old_string": {
                    "type": "string",
                    "description": (
                        "可选（单文件 app）：要被替换的旧片段，必须在当前源码中**唯一**且逐字符匹配"
                        "（含缩进、换行）。与 new_string 配对使用。"
                    ),
                },
                "new_string": {
                    "type": "string",
                    "description": "可选（单文件 app）：替换后的新片段。与 old_string 配对使用，且不能与 old_string 相同。",
                },
                "platform": {"type": "string", "enum": ["web", "mobile"], "description": _APP_PLATFORM_DESC},
                "permissions": {"type": "object", "description": "兼容旧调用；写权限由 tables_declared 白名单控制。"},
                "tables_declared": {
                    "type": "array", "items": {"type": "string"},
                    "description": "可选，替换该 app 可写表的表名/表 id 白名单。",
                },
            },
            "required": ["base_id", "app_id"],
        },
    },
}

TOOL_FB_APP_DELETE = {
    "type": "function",
    "function": {
        "name": "flowbase_app_delete",
        "description": "软删一个 app。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": _BASE_ID_DESC},
                "app_id": {"type": "string", "description": "app id。"},
            },
            "required": ["base_id", "app_id"],
        },
    },
}
