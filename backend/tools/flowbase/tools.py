"""FlowBase Agent tools.

Exposes the FlowBase store (isolated ``flowbase.db``) to the LLM tool system as a
``/tools/flowbase`` package. Each ``TOOL_FB_*`` dict is a litellm tool schema;
the matching ``*_handler`` coroutine calls into ``flowbase_system.store``.

Wiring (mirrors the flowdoc package, see ``Flops/server.py``):
  * import the ``TOOL_FB_*`` dicts + handlers at server top
  * ``register_tool("/tools/flowbase", name, TOOL_FB_X, x_handler)`` in
    ``init_tool_registry()``
  * one ``elif function_name.startswith("flowbase_")`` branch in ``execute_tool``
    that injects request context: ``owner_user_id`` (=user_id), and
    ``base_url`` / ``auth_header`` (for the FlowDoc pointer node on create).

Every handler shares one signature — ``(*, args, owner_user_id, base_url=None,
auth_header=None)`` — so the dispatch branch can call any of them uniformly.
``args`` is the raw LLM argument dict; ``owner_user_id`` scopes all access.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from flowbase_system import store

logger = logging.getLogger(__name__)


# ── shared helpers ──────────────────────────────────────────────────────────

def _require_owned_base(base_id: str, owner_user_id: str) -> dict:
    """Load a Base the caller owns, else raise a ValueError surfaced to the LLM."""
    if not base_id:
        raise ValueError("base_id is required")
    base = store.get_base(base_id, owner_user_id=owner_user_id)
    if not base:
        raise ValueError(f"base not found or not owned: {base_id!r}")
    return base


def _require_table(base_id: str, table_id: str) -> dict:
    if not table_id:
        raise ValueError("table_id is required")
    tbl = store.get_table(base_id, table_id)
    if not tbl:
        raise ValueError(f"table not found: {table_id!r}")
    return tbl


async def _create_flowdoc_pointer_node(
    owner_user_id: str, base_id: str, name: str, parent_id: Optional[str],
    base_url: Optional[str], auth_header: Optional[str],
) -> Optional[str]:
    """Best-effort: create a ``flowbase`` node in the user's FlowDoc tree holding
    the base_id pointer (same behaviour as the HTTP router). Returns the FlowDoc
    item id, or None — Base creation must not fail because FlowDoc is unavailable."""
    if not base_url or not auth_header:
        return None
    try:
        from tools.flowdoc.client import create_tree_item, update_tree_item

        item = await create_tree_item(base_url, auth_header, name or "未命名 Base", "flowbase", parent_id)
        item_id = str(item.get("id") or "").strip() or None
        if item_id:
            try:
                await update_tree_item(base_url, auth_header, item_id, meta={"base_id": base_id})
            except Exception:
                logger.warning("flowbase tool: could not set base_id meta on flowdoc node %s", item_id)
        return item_id
    except Exception as e:
        logger.warning("flowbase tool: flowdoc node creation skipped: %s", e)
        return None


def _normalize_order_by(args: dict) -> tuple[Optional[str], str]:
    """Accept ``order_by`` as a string field, ``"field desc"``, or
    ``{"field":..,"direction":..}``; fall back to the separate ``order`` arg.
    Returns ``(sort_field, order)``."""
    ob = args.get("order_by")
    order = str(args.get("order") or "asc")
    if isinstance(ob, dict):
        return (ob.get("field"), str(ob.get("direction") or ob.get("order") or order))
    if isinstance(ob, str) and ob.strip():
        parts = ob.strip().split()
        if len(parts) == 2 and parts[1].lower() in ("asc", "desc"):
            return (parts[0], parts[1])
        return (ob.strip(), order)
    return (args.get("sort"), order)


# ── handlers ────────────────────────────────────────────────────────────────

async def flowbase_create_handler(
    *, args: dict, owner_user_id: str, base_url: Optional[str] = None, auth_header: Optional[str] = None
) -> dict:
    """Create a Base (+ best-effort FlowDoc pointer node). If ``schema`` is given,
    an initial Table is created inside the new Base with those field defs."""
    title = str(args.get("title") or args.get("name") or "").strip()
    description = str(args.get("description") or "")
    parent_id = args.get("parent_id")
    base = store.create_base(owner_user_id, title, description)
    node_id = await _create_flowdoc_pointer_node(
        owner_user_id, base["id"], title, parent_id, base_url, auth_header
    )
    if node_id:
        store.set_base_flowdoc_item(base["id"], node_id)
        base["flowdoc_item_id"] = node_id
    out = {"success": True, "base_id": base["id"], "flowdoc_node_id": node_id, "base": base}
    schema = args.get("schema") or args.get("fields")
    if schema:
        tbl = store.create_table(
            base["id"], title or "Table 1", schema,
            owner_agent=args.get("owner_agent"), purpose=args.get("purpose"),
            source_task_id=args.get("source_task_id"),
        )
        out["table_id"] = tbl["id"]
        out["table"] = tbl
    return out


async def flowbase_list_tables_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    return {"success": True, "base_id": base["id"], "tables": store.list_tables(base["id"])}


async def flowbase_add_table_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    tbl = store.create_table(
        base["id"], str(args.get("title") or args.get("name") or ""),
        args.get("schema") or args.get("fields") or [],
        owner_agent=args.get("owner_agent"), purpose=args.get("purpose"),
        source_task_id=args.get("source_task_id"),
    )
    return {"success": True, "table": tbl, "table_id": tbl["id"]}


async def flowbase_insert_rows_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    table_id = str(args.get("table_id") or "")
    _require_table(base["id"], table_id)
    rows = args.get("rows")
    if rows is None and isinstance(args.get("row"), dict):
        rows = [args["row"]]
    row_ids = store.insert_rows(base["id"], table_id, rows)
    return {"success": True, "row_ids": row_ids, "count": len(row_ids)}


async def flowbase_query_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    table_id = str(args.get("table_id") or "")
    _require_table(base["id"], table_id)
    sort, order = _normalize_order_by(args)
    group_by = args.get("group_by")
    result = store.query_rows(
        base["id"], table_id,
        filters=args.get("filters") if args.get("filters") is not None else args.get("filter"),
        sort=sort, order=order,
        limit=int(args.get("limit", 100)) if args.get("limit") is not None else 100,
        offset=int(args.get("offset", 0)) if args.get("offset") is not None else 0,
        fields=args.get("fields"),
        group_by=group_by, aggregate=args.get("aggregate"), having=args.get("having"),
    )
    return {"success": True, **result}


async def flowbase_update_row_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    table_id = str(args.get("table_id") or "")
    _require_table(base["id"], table_id)
    row_id = str(args.get("row_id") or "")
    if not row_id:
        raise ValueError("row_id is required")
    data = args.get("data")
    if data is None:
        data = args.get("values")
    result = store.update_row(base["id"], table_id, row_id, data or {})
    return {"success": True, **result}


async def flowbase_delete_rows_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    table_id = str(args.get("table_id") or "")
    _require_table(base["id"], table_id)
    row_ids = args.get("row_ids")
    filters = args.get("filters") if args.get("filters") is not None else args.get("filter")
    n = store.delete_rows(base["id"], table_id, row_ids=row_ids, filters=filters)
    return {"success": True, "deleted": n}


async def flowbase_catalog_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base_id = args.get("base_id")
    if base_id:
        _require_owned_base(str(base_id), owner_user_id)
    entries = store.query_catalog(
        base_id=base_id, owner_agent=args.get("owner_agent"), purpose=args.get("purpose"),
        source_task_id=args.get("source_task_id"),
        limit=int(args.get("limit", 200)) if args.get("limit") is not None else 200,
    )
    if not base_id:
        # scope to the caller's own bases when not narrowed to one base
        my_bases = {b["id"] for b in store.list_bases(owner_user_id)}
        entries = [e for e in entries if e["base_id"] in my_bases]
    return {"success": True, "catalog": entries}


async def flowbase_alter_schema_handler(*, args: dict, owner_user_id: str, **_ignored) -> dict:
    base = _require_owned_base(str(args.get("base_id") or ""), owner_user_id)
    table_id = str(args.get("table_id") or "")
    _require_table(base["id"], table_id)
    ops = args.get("operations")
    tbl = store.alter_schema(base["id"], table_id, ops)
    return {"success": True, "table": tbl}


# ── dispatch ────────────────────────────────────────────────────────────────

_HANDLERS = {
    "flowbase_create": flowbase_create_handler,
    "flowbase_list_tables": flowbase_list_tables_handler,
    "flowbase_add_table": flowbase_add_table_handler,
    "flowbase_insert_rows": flowbase_insert_rows_handler,
    "flowbase_query": flowbase_query_handler,
    "flowbase_update_row": flowbase_update_row_handler,
    "flowbase_delete_rows": flowbase_delete_rows_handler,
    "flowbase_catalog": flowbase_catalog_handler,
    "flowbase_alter_schema": flowbase_alter_schema_handler,
}


async def execute_flowbase_tool(
    function_name: str, args: Any, *, owner_user_id: str,
    base_url: Optional[str] = None, auth_header: Optional[str] = None,
) -> dict:
    """Dispatch a ``flowbase_*`` tool call. ``ValueError`` / ``LookupError`` from
    the store become ``{"success": False, "error": ...}`` so the LLM sees a clean
    message rather than a traceback."""
    handler = _HANDLERS.get(function_name)
    if handler is None:
        return {"success": False, "error": f"unknown flowbase tool: {function_name}"}
    if not isinstance(args, dict):
        args = {}
    try:
        return await handler(
            args=args, owner_user_id=owner_user_id, base_url=base_url, auth_header=auth_header
        )
    except (ValueError, LookupError) as e:
        return {"success": False, "error": str(e)}


# ── tool schemas (litellm function defs) ────────────────────────────────────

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

TOOL_FB_CREATE = {
    "type": "function",
    "function": {
        "name": "flowbase_create",
        "description": (
            "创建一个 FlowBase（轻量结构化数据库容器），并在 FlowDoc 树里挂一个 flowbase 指针节点。"
            "可选传 schema 直接建一张初始数据表。返回 base_id 与 flowdoc_node_id。"
            "适合做实验记录、对照表、结构化清单等需要按字段/行组织并可聚合查询的数据。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Base 名称（同时作为初始表名）。"},
                "description": {"type": "string", "description": "可选说明。"},
                "schema": {"type": "array", "items": {"type": "object"}, "description": "可选。给定则建初始表。" + _FIELD_DEF_DESC},
                "owner_agent": {"type": "string", "description": "可选。建初始表时记入目录：所属 agent 标识。"},
                "purpose": {"type": "string", "description": "可选。建初始表时记入目录：用途描述。"},
                "source_task_id": {"type": "string", "description": "可选。建初始表时记入目录：来源任务 id。"},
                "parent_id": {"type": "string", "description": "可选。FlowDoc 树中父节点 id。"},
            },
            "required": ["title"],
        },
    },
}

TOOL_FB_LIST_TABLES = {
    "type": "function",
    "function": {
        "name": "flowbase_list_tables",
        "description": "列出某 Base 下所有数据表（含字段 schema 与行数）。",
        "parameters": {
            "type": "object",
            "properties": {"base_id": {"type": "string", "description": "Base id。"}},
            "required": ["base_id"],
        },
    },
}

TOOL_FB_ADD_TABLE = {
    "type": "function",
    "function": {
        "name": "flowbase_add_table",
        "description": "在已有 Base 下新增一张数据表。返回 table_id。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": "Base id。"},
                "title": {"type": "string", "description": "表名。"},
                "schema": {"type": "array", "items": {"type": "object"}, "description": _FIELD_DEF_DESC},
                "owner_agent": {"type": "string", "description": "可选。目录：所属 agent。"},
                "purpose": {"type": "string", "description": "可选。目录：用途。"},
                "source_task_id": {"type": "string", "description": "可选。目录：来源任务 id。"},
            },
            "required": ["base_id", "title", "schema"],
        },
    },
}

TOOL_FB_INSERT_ROWS = {
    "type": "function",
    "function": {
        "name": "flowbase_insert_rows",
        "description": "向某表批量插入行。每行是 {field_id: value} 字典。返回新行的 row_ids。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": "Base id。"},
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

TOOL_FB_QUERY = {
    "type": "function",
    "function": {
        "name": "flowbase_query",
        "description": (
            "查询某表的行，支持筛选/排序/分页/字段投影，以及只读分组聚合。"
            "给定 group_by 或 aggregate 时返回 groups（分组聚合结果），否则返回 rows。"
            "聚合可做「按日期分组统计 PSNR 均值」这类实验对照。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": "Base id。"},
                "table_id": {"type": "string", "description": "表 id。"},
                "filters": {"type": "array", "items": {"type": "object"}, "description": _FILTER_DESC},
                "order_by": {"type": "string", "description": "排序字段 id，可写 \"field desc\"。"},
                "limit": {"type": "integer", "description": "返回上限（默认 100）。"},
                "offset": {"type": "integer", "description": "分页偏移（默认 0）。"},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "字段投影：只返回这些 field id。"},
                "group_by": {"type": "array", "items": {"type": "string"}, "description": "分组字段 id 列表（触发聚合模式）。"},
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

TOOL_FB_UPDATE_ROW = {
    "type": "function",
    "function": {
        "name": "flowbase_update_row",
        "description": "更新单行。data 为 {field_id: value}，value=null 清空该格。",
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": "Base id。"},
                "table_id": {"type": "string", "description": "表 id。"},
                "row_id": {"type": "string", "description": "行 id。"},
                "data": {"type": "object", "description": "要更新的字段 {field_id: value}；null 清空。"},
            },
            "required": ["base_id", "table_id", "row_id", "data"],
        },
    },
}

TOOL_FB_DELETE_ROWS = {
    "type": "function",
    "function": {
        "name": "flowbase_delete_rows",
        "description": (
            "批量软删行：传 row_ids 或 filters（二选一，空 filters 会被拒绝以防误删全表）。"
            "删除会级联清空其他表中指向被删行的 link 字段。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": "Base id。"},
                "table_id": {"type": "string", "description": "表 id。"},
                "row_ids": {"type": "array", "items": {"type": "string"}, "description": "要删的行 id 列表。"},
                "filters": {"type": "array", "items": {"type": "object"}, "description": _FILTER_DESC},
            },
            "required": ["base_id", "table_id"],
        },
    },
}

TOOL_FB_CATALOG = {
    "type": "function",
    "function": {
        "name": "flowbase_catalog",
        "description": (
            "目录查询：按 owner_agent / purpose / source_task_id / base_id 过滤已建的表，"
            "用于发现之前哪个 agent / 任务建了哪些表。不带 base_id 时只返回当前用户自己的表。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "owner_agent": {"type": "string", "description": "按所属 agent 过滤。"},
                "purpose": {"type": "string", "description": "按用途模糊匹配。"},
                "source_task_id": {"type": "string", "description": "按来源任务 id 过滤。"},
                "base_id": {"type": "string", "description": "限定某个 Base。"},
                "limit": {"type": "integer", "description": "返回上限（默认 200）。"},
            },
        },
    },
}

TOOL_FB_ALTER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "flowbase_alter_schema",
        "description": (
            "增删改表字段（元数据操作，不重排已存数据）。operations 为操作列表。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_id": {"type": "string", "description": "Base id。"},
                "table_id": {"type": "string", "description": "表 id。"},
                "operations": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "操作列表，每项之一：{op:add, field:{name,type,options?}} / "
                        "{op:rename, field_id, name} / {op:update, field_id, type?, options?} / "
                        "{op:delete, field_id}。"
                    ),
                },
            },
            "required": ["base_id", "table_id", "operations"],
        },
    },
}
