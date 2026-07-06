"""
FlowBase routes — lightweight tabular data store.

Two layers: FlowBase (container) → Table (data table). A FlowBase corresponds to
one ``flowbase`` node in the FlowDoc tree (storing only a ``base_id`` pointer);
the rows live in an isolated ``flowbase.db`` (SQLite), decoupled from FlowDoc's
Redis/Yjs. This router only *reads* FlowDoc (to create/delete the pointer node)
via the existing proxy client — it never touches FlowDoc's Redis/Yjs directly.

Endpoints (all under /api/flowbase):
  POST   /bases                                   create Base (+ FlowDoc node)
  GET    /bases                                   list my Bases
  GET    /bases/{base_id}                          Base detail
  DELETE /bases/{base_id}                          soft-delete Base (30d recover)
  POST   /bases/{base_id}/tables                   create Table (+ physical table)
  GET    /bases/{base_id}/tables                   list Tables
  GET    /bases/{base_id}/tables/{table_id}/schema get field defs
  PATCH  /bases/{base_id}/tables/{table_id}/schema alter fields
  DELETE /bases/{base_id}/tables/{table_id}        soft-delete Table
  GET    /bases/{base_id}/tables/{table_id}/views  list views
  POST   /bases/{base_id}/tables/{table_id}/views  create view (name+type only)
  GET    /bases/{base_id}/tables/{table_id}/views/{view_id}   view detail (+config)
  PATCH  /bases/{base_id}/tables/{table_id}/views/{view_id}   update view (name/config/order)
  DELETE /bases/{base_id}/tables/{table_id}/views/{view_id}   delete view (keep >=1)
  POST   /bases/{base_id}/tables/{table_id}/rows   insert rows
  GET    /bases/{base_id}/tables/{table_id}/rows   query rows (filter/sort/page)
  PATCH  /bases/{base_id}/tables/{table_id}/rows/{row_id}  update row
  DELETE /bases/{base_id}/tables/{table_id}/rows   batch delete rows
  GET    /bases/{base_id}/dashboards              list dashboards
  POST   /bases/{base_id}/dashboards              create dashboard
  GET    /bases/{base_id}/dashboards/{dash_id}     dashboard detail (+config)
  PATCH  /bases/{base_id}/dashboards/{dash_id}     update dashboard (name/config/order)
  DELETE /bases/{base_id}/dashboards/{dash_id}     soft-delete dashboard
  POST   /bases/{base_id}/dashboards/{dash_id}/query  resolve components (Phase 1)
  GET    /bases/{base_id}/apps                     list apps
  POST   /bases/{base_id}/apps                     create app
  GET    /bases/{base_id}/apps/{app_id}            app detail (+config.source)
  PUT    /bases/{base_id}/apps/{app_id}            update app (name/config/order)
  DELETE /bases/{base_id}/apps/{app_id}            soft-delete app
  GET    /catalog                                  catalog lookup
  POST   /hooks/flowdoc-deleted                    cascade from FlowDoc node delete
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

import app_state
from flowbase_system import store
from helpers.flowdoc_gate import _get_flowdoc_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/flowbase")
get_current_user_id = app_state.get_current_user_id


# ── helpers ─────────────────────────────────────────────────────────────────

def _require_base(base_id: str, user_id: str) -> dict:
    base = store.get_base(base_id, owner_user_id=user_id)
    if not base:
        raise HTTPException(status_code=404, detail="base not found")
    return base


def _require_table(base_id: str, table_id: str) -> dict:
    tbl = store.get_table(base_id, table_id)
    if not tbl:
        raise HTTPException(status_code=404, detail="table not found")
    return tbl


async def _read_json(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        body = None
    return body if isinstance(body, dict) else {}


async def _create_flowdoc_node(
    user_id: str, request: Request, base_id: str, name: str, parent_id: Optional[str]
) -> Optional[str]:
    """Best-effort: create a ``flowbase`` node in the user's FlowDoc tree holding
    the base_id pointer. Returns the FlowDoc item id, or None if unavailable —
    Base creation must not fail just because FlowDoc is down / rejects the type."""
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(user_id, "", flops_authorization=flops_auth or None)
    if not base_url or not auth_header:
        return None
    try:
        from tools.flowdoc.client import create_tree_item

        item = await create_tree_item(base_url, auth_header, name or "未命名 Base", "flowbase", parent_id)
        item_id = str(item.get("id") or "").strip() or None
        # write the base_id pointer into the node meta (like paper.pdf_url)
        if item_id:
            try:
                from tools.flowdoc.client import update_tree_item

                await update_tree_item(base_url, auth_header, item_id, meta={"base_id": base_id})
            except Exception:
                logger.warning("flowbase: could not set base_id meta on flowdoc node %s", item_id)
        return item_id
    except Exception as e:
        logger.warning("flowbase: flowdoc node creation skipped: %s", e)
        return None


# ── bases ───────────────────────────────────────────────────────────────────

@router.post("/bases")
async def create_base(request: Request, user_id: str = Depends(get_current_user_id)):
    """创建 Base，并尽力在 FlowDoc 树里创建对应 flowbase 节点（只存 base_id 指针）。
    Body: {name?, description?, parent_id?, skip_flowdoc_node?}"""
    body = await _read_json(request)
    name = str(body.get("name") or "").strip()
    description = str(body.get("description") or "")
    parent_id = body.get("parent_id")
    base = store.create_base(user_id, name, description)
    item_id = None
    if not body.get("skip_flowdoc_node"):
        item_id = await _create_flowdoc_node(user_id, request, base["id"], name, parent_id)
        if item_id:
            store.set_base_flowdoc_item(base["id"], item_id)
            base["flowdoc_item_id"] = item_id
    return {"success": True, "base": base, "flowdoc_item_id": item_id}


@router.get("/bases")
async def list_bases(user_id: str = Depends(get_current_user_id)):
    """列出当前用户的所有 Base（不含软删）。"""
    return {"success": True, "bases": store.list_bases(user_id)}


@router.get("/bases/{base_id}")
async def get_base(base_id: str, user_id: str = Depends(get_current_user_id)):
    """获取 Base 详情，附带其 Table 概览。"""
    base = _require_base(base_id, user_id)
    return {"success": True, "base": base, "tables": store.list_tables(base_id)}


@router.patch("/bases/{base_id}")
async def patch_base(base_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """更新 Base 配置（浅合并）。Body: {config: {...}}，例如侧栏 {entry_order:[{kind,id},...]}。"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    cfg = body.get("config")
    if cfg is None and isinstance(body.get("entry_order"), list):
        cfg = {"entry_order": body["entry_order"]}
    try:
        base = store.patch_base_config(base_id, cfg or {})
    except LookupError:
        raise HTTPException(status_code=404, detail="base not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "base": base}


@router.delete("/bases/{base_id}")
async def delete_base(base_id: str, user_id: str = Depends(get_current_user_id)):
    """软删 Base（标记 deleted_at，级联软删 Table，30 天内可恢复）。物理表暂留。"""
    _require_base(base_id, user_id)
    ok = store.soft_delete_base(base_id)
    return {"success": ok}


# ── tables ──────────────────────────────────────────────────────────────────

@router.post("/bases/{base_id}/tables")
async def create_table(base_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """在 Base 下建表，自动建物理表 records_{table_id}（JSON1 data 列）。
    Body: {name, schema?: [field...], owner_agent?, purpose?, source_task_id?}"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    try:
        tbl = store.create_table(
            base_id,
            str(body.get("name") or ""),
            body.get("schema") or body.get("fields") or [],
            owner_agent=body.get("owner_agent"),
            purpose=body.get("purpose"),
            source_task_id=body.get("source_task_id"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "table": tbl}


@router.get("/bases/{base_id}/tables")
async def list_tables(base_id: str, user_id: str = Depends(get_current_user_id)):
    """列出 Base 下所有 Table。"""
    _require_base(base_id, user_id)
    return {"success": True, "tables": store.list_tables(base_id)}


@router.get("/bases/{base_id}/tables/{table_id}/schema")
async def get_schema(base_id: str, table_id: str, user_id: str = Depends(get_current_user_id)):
    """获取 Table 字段定义。"""
    _require_base(base_id, user_id)
    tbl = _require_table(base_id, table_id)
    return {"success": True, "table_id": table_id, "name": tbl["name"], "schema": tbl["schema"]}


@router.patch("/bases/{base_id}/tables/{table_id}/schema")
async def patch_schema(base_id: str, table_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """增删改字段。Body: {operations: [{op:add|rename|update|delete, ...}]}"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    ops = body.get("operations")
    try:
        tbl = store.alter_schema(base_id, table_id, ops)
    except LookupError:
        raise HTTPException(status_code=404, detail="table not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "table": tbl}


@router.post("/bases/{base_id}/tables/{table_id}/schema/copy-field")
async def copy_field(base_id: str, table_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """复制字段（schema + 单元格数据），插在源字段右侧。Body: {field_id}。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    field_id = body.get("field_id")
    try:
        tbl = store.copy_field(base_id, table_id, field_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="table not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "table": tbl}


@router.patch("/bases/{base_id}/tables/{table_id}")
async def rename_table(base_id: str, table_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """重命名 Table。Body: {name}。"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    try:
        tbl = store.patch_table(base_id, table_id, body.get("name"))
    except LookupError:
        raise HTTPException(status_code=404, detail="table not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "table": tbl}


@router.delete("/bases/{base_id}/tables/{table_id}")
async def delete_table(base_id: str, table_id: str, user_id: str = Depends(get_current_user_id)):
    """软删 Table（标记 deleted_at，30 天后由 GC DROP 物理表；本 Phase 不实现 GC）。"""
    _require_base(base_id, user_id)
    ok = store.soft_delete_table(base_id, table_id)
    if not ok:
        raise HTTPException(status_code=404, detail="table not found")
    return {"success": True}


# ── views ───────────────────────────────────────────────────────────────────
# A view = pure "how to look at the data" config (filter/sort/group/field
# visibility/layout), never data. All views of a Table read the same rows.

@router.get("/bases/{base_id}/tables/{table_id}/views")
async def list_views(base_id: str, table_id: str, user_id: str = Depends(get_current_user_id)):
    """列出该 Table 的所有视图（按 sort_order 排序）。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    return {"success": True, "views": store.list_views(base_id, table_id)}


@router.get("/bases/{base_id}/tables/{table_id}/views/{view_id}")
async def get_view(base_id: str, table_id: str, view_id: str, user_id: str = Depends(get_current_user_id)):
    """获取单个视图详情（含 config）。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    view = store.get_view(base_id, table_id, view_id)
    if not view:
        raise HTTPException(status_code=404, detail="view not found")
    return {"success": True, "view": view}


@router.post("/bases/{base_id}/tables/{table_id}/views")
async def create_view(base_id: str, table_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """新建视图。Body: {name?, view_type?}（type 亦可）。仅收 name+type，config 后续 PATCH。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    name = str(body.get("name") or "")
    view_type = str(body.get("view_type") or body.get("type") or "grid")
    try:
        view = store.create_view(base_id, table_id, name, view_type)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "view": view}


@router.patch("/bases/{base_id}/tables/{table_id}/views/{view_id}")
async def update_view(base_id: str, table_id: str, view_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """更新视图。Body: {name?, config?: {...}, sort_order?}。config 为完整替换。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    try:
        view = store.update_view(
            base_id, table_id, view_id,
            name=body.get("name"),
            config=body.get("config"),
            sort_order=body.get("sort_order"),
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="view not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "view": view}


@router.delete("/bases/{base_id}/tables/{table_id}/views/{view_id}")
async def delete_view(base_id: str, table_id: str, view_id: str, user_id: str = Depends(get_current_user_id)):
    """删除视图（至少保留一个；删最后一个返回 400）。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    try:
        store.delete_view(base_id, table_id, view_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="view not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True}


# ── rows ────────────────────────────────────────────────────────────────────

@router.post("/bases/{base_id}/tables/{table_id}/rows")
async def insert_rows(base_id: str, table_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """插入行。Body: {rows: [{field_id: value, ...}, ...]}（或单个 {row: {...}}）。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    rows = body.get("rows")
    if rows is None and isinstance(body.get("row"), dict):
        rows = [body["row"]]
    try:
        row_ids = store.insert_rows(base_id, table_id, rows)
    except LookupError:
        raise HTTPException(status_code=404, detail="table not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "row_ids": row_ids, "count": len(row_ids)}


@router.get("/bases/{base_id}/tables/{table_id}/rows")
async def query_rows(
    base_id: str,
    table_id: str,
    user_id: str = Depends(get_current_user_id),
    filter: Optional[str] = Query(None, description="JSON list of {field, op, value}"),
    sort: Optional[str] = Query(None),
    order: str = Query("asc"),
    limit: int = Query(100),
    offset: int = Query(0),
    fields: Optional[str] = Query(None, description="comma-separated field ids to project"),
    group_by: Optional[str] = Query(None, description="comma-separated field ids to GROUP BY"),
    aggregate: Optional[str] = Query(None, description="JSON list of {field, function, alias?}"),
    having: Optional[str] = Query(None, description="JSON list of {alias, op, value}"),
):
    """查询行，支持筛选(filter JSON)/排序(sort+order)/分页(limit+offset)/字段投影(fields)。
    给定 group_by / aggregate 时转为只读分组聚合，返回 groups。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    filters = None
    if filter:
        try:
            filters = json.loads(filter)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="filter must be valid JSON")
    grp = [f.strip() for f in group_by.split(",") if f.strip()] if group_by else None
    agg = None
    if aggregate:
        try:
            agg = json.loads(aggregate)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="aggregate must be valid JSON")
    hav = None
    if having:
        try:
            hav = json.loads(having)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="having must be valid JSON")
    proj = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    try:
        result = store.query_rows(
            base_id, table_id, filters=filters, sort=sort, order=order, limit=limit, offset=offset,
            fields=proj, group_by=grp, aggregate=agg, having=hav,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="table not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, **result}


@router.patch("/bases/{base_id}/tables/{table_id}/rows/{row_id}")
async def update_row(
    base_id: str, table_id: str, row_id: str, request: Request, user_id: str = Depends(get_current_user_id)
):
    """更新行。Body: {values: {field_id: value, ...}}（value=null 清空该格；__row_order__ 可改排序）。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    values = body.get("values")
    if values is None:  # allow flat body too: {field_id: value, ...}
        values = {k: v for k, v in body.items() if k != "values"}
    try:
        result = store.update_row(base_id, table_id, row_id, values)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e) or "not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, **result}


@router.delete("/bases/{base_id}/tables/{table_id}/rows")
async def delete_rows(base_id: str, table_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """批量删除行（软删）。Body: {row_ids: [...]} 或 {filter: [{field,op,value}]}。"""
    _require_base(base_id, user_id)
    _require_table(base_id, table_id)
    body = await _read_json(request)
    row_ids = body.get("row_ids")
    filters = body.get("filter") if body.get("filter") is not None else body.get("filters")
    try:
        n = store.delete_rows(base_id, table_id, row_ids=row_ids, filters=filters)
    except LookupError:
        raise HTTPException(status_code=404, detail="table not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "deleted": n}


# ── dashboards ──────────────────────────────────────────────────────────────
# A dashboard = per-Base canvas of chart/metric/pivot/view components on a grid.
# Like views, it stores only "how to look at the data" (grid layout + component
# query specs) in its ``config`` blob — never row data.

def _require_dashboard(base_id: str, dash_id: str) -> dict:
    dash = store.get_dashboard(base_id, dash_id)
    if not dash:
        raise HTTPException(status_code=404, detail="dashboard not found")
    return dash


@router.get("/bases/{base_id}/dashboards")
async def list_dashboards(base_id: str, user_id: str = Depends(get_current_user_id)):
    """列出 Base 下所有仪表盘（按 sort_order 排序，不含软删）。"""
    _require_base(base_id, user_id)
    return {"success": True, "dashboards": store.list_dashboards(base_id)}


@router.post("/bases/{base_id}/dashboards")
async def create_dashboard(base_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """新建仪表盘。Body: {name?, config?: {layout, components}}。"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    try:
        dash = store.create_dashboard(base_id, str(body.get("name") or ""), body.get("config"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "dashboard": dash}


@router.get("/bases/{base_id}/dashboards/{dash_id}")
async def get_dashboard(base_id: str, dash_id: str, user_id: str = Depends(get_current_user_id)):
    """获取仪表盘详情（含 config：layout + components）。"""
    _require_base(base_id, user_id)
    dash = _require_dashboard(base_id, dash_id)
    return {"success": True, "dashboard": dash}


@router.patch("/bases/{base_id}/dashboards/{dash_id}")
async def update_dashboard(base_id: str, dash_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """更新仪表盘。Body: {name?, config?: {...}, sort_order?}。config 为完整替换。"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    try:
        dash = store.patch_dashboard(
            base_id, dash_id,
            name=body.get("name"),
            config=body.get("config"),
            sort_order=body.get("sort_order"),
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="dashboard not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "dashboard": dash}


@router.delete("/bases/{base_id}/dashboards/{dash_id}")
async def delete_dashboard(base_id: str, dash_id: str, user_id: str = Depends(get_current_user_id)):
    """软删仪表盘（标记 deleted_at）。"""
    _require_base(base_id, user_id)
    ok = store.delete_dashboard(base_id, dash_id)
    if not ok:
        raise HTTPException(status_code=404, detail="dashboard not found")
    return {"success": True}


# ── dashboard query layer (parallel component resolution + short TTL cache) ────
# A dashboard's charts each fold a Table into a small aggregation. Re-fetching the
# same fold on every render / tab-focus is wasteful, so resolved component results
# are memoized for a few seconds keyed by (base_id, component-query). Components of
# one /query call are resolved concurrently on the threadpool — each aggregate is a
# blocking SQLite read, and each worker thread gets its own connection (thread-local
# in db.get_conn), so N charts cost ~1 chart of wall-time instead of N.
_DASH_CACHE: dict[str, tuple[float, Any]] = {}
_DASH_CACHE_TTL = 10.0          # seconds — short: dashboards want near-live numbers
_DASH_CACHE_MAX = 512           # cap entries; evict oldest when exceeded
_DASH_COMPONENTS_MAX = 60       # refuse pathological dashboards in one /query call


def _component_cache_key(base_id: str, component: dict) -> str:
    payload = {
        "base_id": base_id,
        "table_id": component.get("table_id"),
        "query": component.get("query") or {},
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _cache_get(key: str) -> Any:
    hit = _DASH_CACHE.get(key)
    if hit is None:
        return None
    ts, val = hit
    if (time.monotonic() - ts) > _DASH_CACHE_TTL:
        _DASH_CACHE.pop(key, None)
        return None
    return val


def _cache_put(key: str, val: Any) -> None:
    if len(_DASH_CACHE) >= _DASH_CACHE_MAX:
        # drop the oldest ~10% by insertion timestamp to bound memory
        for k in sorted(_DASH_CACHE, key=lambda k: _DASH_CACHE[k][0])[: _DASH_CACHE_MAX // 10 + 1]:
            _DASH_CACHE.pop(k, None)
    _DASH_CACHE[key] = (time.monotonic(), val)


def _resolve_component_cached(base_id: str, component: dict) -> dict:
    """Resolve one component, serving from the short TTL cache when warm. Runs on a
    worker thread (blocking SQLite). Errors are returned inline per-component so one
    bad chart never fails the whole dashboard."""
    cid = component.get("id")
    try:
        key = _component_cache_key(base_id, component)
    except (TypeError, ValueError):
        key = None
    if key is not None:
        cached = _cache_get(key)
        if cached is not None:
            return {"id": cid, "cached": True, **cached}
    try:
        result = store.resolve_component_query(base_id, component)
    except LookupError as e:
        return {"id": cid, "error": str(e) or "table not found", "error_kind": "not_found"}
    except ValueError as e:
        return {"id": cid, "error": str(e), "error_kind": "bad_request"}
    except Exception as e:  # never let one component wedge the batch
        logger.warning("flowbase: dashboard component %s resolve failed: %s", cid, e)
        return {"id": cid, "error": "component resolve failed", "error_kind": "internal"}
    if key is not None:
        _cache_put(key, result)
    return {"id": cid, "cached": False, **result}


@router.post("/bases/{base_id}/dashboards/{dash_id}/query")
async def query_dashboard(base_id: str, dash_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """并行解析仪表盘各组件的只读聚合查询，带 10s TTL 缓存。

    Body 可选 ``{components: [...]}`` 用于编辑态实时预览（未落库的组件规格）；
    缺省则读取已存仪表盘 config.components。返回 ``{results: {component_id: {...}}}``，
    单个组件出错以 ``{error}`` 内联返回，不影响其它组件。"""
    _require_base(base_id, user_id)
    dash = _require_dashboard(base_id, dash_id)
    body = await _read_json(request)
    comps = body.get("components")
    if not isinstance(comps, list):
        comps = (dash.get("config") or {}).get("components") or []
    comps = [c for c in comps if isinstance(c, dict)]
    if len(comps) > _DASH_COMPONENTS_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"too many components in one query (>{_DASH_COMPONENTS_MAX})",
        )
    resolved = await asyncio.gather(
        *(asyncio.to_thread(_resolve_component_cached, base_id, c) for c in comps)
    )
    results = {r["id"]: r for r in resolved if r.get("id") is not None}
    return {"success": True, "results": results}


# ── apps ──────────────────────────────────────────────────────────────────────
# An app = per-Base custom mini-application. The Agent authors a self-contained
# HTML+CSS+JS blob (stored in ``config.source``); the frontend renders it inside a
# locked-down opaque-origin sandbox iframe and proxies all data access through a
# parent-page postMessage RPC bridge. This router only stores/serves the blob —
# the runtime policy (read-only, base-scoped) lives in the frontend bridge, which
# calls the existing row/dashboard endpoints on the iframe's behalf.

def _require_app(base_id: str, app_id: str) -> dict:
    app = store.get_app(base_id, app_id)
    if not app:
        raise HTTPException(status_code=404, detail="app not found")
    return app


@router.get("/bases/{base_id}/apps")
async def list_apps(base_id: str, user_id: str = Depends(get_current_user_id)):
    """列出 Base 下所有 app（按 sort_order 排序，不含软删）。"""
    _require_base(base_id, user_id)
    return {"success": True, "apps": store.list_apps(base_id)}


@router.post("/bases/{base_id}/apps")
async def create_app(base_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """新建 app。Body: {name?, config?: {source, runtime?, permissions?, tables_declared?}}。"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    try:
        app = store.create_app(base_id, str(body.get("name") or ""), body.get("config"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "app": app}


@router.get("/bases/{base_id}/apps/{app_id}")
async def get_app(base_id: str, app_id: str, user_id: str = Depends(get_current_user_id)):
    """获取 app 详情（含 config：source + permissions 等）。"""
    _require_base(base_id, user_id)
    app = _require_app(base_id, app_id)
    return {"success": True, "app": app}


@router.put("/bases/{base_id}/apps/{app_id}")
async def update_app(base_id: str, app_id: str, request: Request, user_id: str = Depends(get_current_user_id)):
    """更新 app。Body: {name?, config?: {...}, sort_order?}。config 为完整替换。"""
    _require_base(base_id, user_id)
    body = await _read_json(request)
    try:
        app = store.update_app(
            base_id, app_id,
            name=body.get("name"),
            config=body.get("config"),
            sort_order=body.get("sort_order"),
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="app not found")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "app": app}


@router.delete("/bases/{base_id}/apps/{app_id}")
async def delete_app(base_id: str, app_id: str, user_id: str = Depends(get_current_user_id)):
    """软删 app（标记 deleted_at）。"""
    _require_base(base_id, user_id)
    ok = store.delete_app(base_id, app_id)
    if not ok:
        raise HTTPException(status_code=404, detail="app not found")
    return {"success": True}


# ── catalog ─────────────────────────────────────────────────────────────────

@router.get("/catalog")
async def get_catalog(
    user_id: str = Depends(get_current_user_id),
    base_id: Optional[str] = Query(None),
    owner_agent: Optional[str] = Query(None),
    purpose: Optional[str] = Query(None),
    source_task_id: Optional[str] = Query(None),
    limit: int = Query(200),
):
    """目录查询：按 owner_agent / purpose / source_task_id / base_id 过滤。base_id 给定时校验归属。"""
    if base_id:
        _require_base(base_id, user_id)
    entries = store.query_catalog(
        base_id=base_id, owner_agent=owner_agent, purpose=purpose,
        source_task_id=source_task_id, limit=limit,
    )
    if not base_id:
        # scope to the caller's own bases when not narrowed to one base
        my_bases = {b["id"] for b in store.list_bases(user_id)}
        entries = [e for e in entries if e["base_id"] in my_bases]
    return {"success": True, "catalog": entries}


# ── FlowDoc cascade hook ────────────────────────────────────────────────────

@router.post("/hooks/flowdoc-deleted")
async def flowdoc_deleted_hook(request: Request, user_id: str = Depends(get_current_user_id)):
    """FlowDoc 删除 flowbase 节点后回调此端点，级联软删对应 Base。
    Body: {flowdoc_item_id} 或 {base_id}."""
    body = await _read_json(request)
    base = None
    if body.get("base_id"):
        base = store.get_base(str(body["base_id"]), owner_user_id=user_id)
    elif body.get("flowdoc_item_id"):
        cand = store.get_base_by_flowdoc_item(str(body["flowdoc_item_id"]))
        if cand and cand["owner_user_id"] == user_id:
            base = cand
    if not base:
        return {"success": False, "error": "base not found"}
    ok = store.soft_delete_base(base["id"])
    return {"success": ok, "base_id": base["id"]}


