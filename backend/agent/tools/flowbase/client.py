"""FlowBase API client — HTTP layer for the FlowBase Agent tools.

FlowBase's backend lives in flowdoc-server (like paper); this module is the
Flops-side HTTP client the tools call, mirroring ``tools/flowdoc/client.py``.
Every function takes ``base_url`` + ``auth_header`` (resolved per-request from the
tool dispatch context) and talks to flowdoc-server's ``/api/base/*`` REST API,
unwrapping the ``{"success": True, ...}`` envelope so callers get plain data.

Errors: a non-2xx response raises ``ApiError`` carrying the upstream status +
detail. ``get_*`` helpers translate 404 into ``None`` (existence checks) rather
than raising, matching the ``store.get_*`` semantics they replace.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, cast

import httpx
from infra.device_attribution import origin_headers

def _load_flowdoc_api_base_url() -> str:
    try:
        # config.py 是 gitignored 的仓库根级本地覆盖文件，不在 pyright 的搜索路径里
        # （生产环境里存在）——两个 ignore 都是解析不到该模块的连带噪音。
        from config import FLOWDOC_API_BASE_URL as _cfg_url  # pyright: ignore[reportMissingImports, reportUnknownVariableType]
    except ImportError:
        return os.getenv("FLOWDOC_API_BASE_URL", "")
    return str(_cfg_url)  # pyright: ignore[reportUnknownArgumentType]


FLOWDOC_API_BASE_URL: str = _load_flowdoc_api_base_url()


class ApiError(ValueError):
    """A FlowBase API call returned a non-2xx status. Subclasses ``ValueError`` so
    the tool dispatch's ``except (ValueError, LookupError)`` surfaces a clean
    message to the LLM instead of a traceback."""

    def __init__(self, status: int, detail: Any):
        self.status = status
        self.detail = detail
        super().__init__(detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False))


def _headers(auth_header: Optional[str]) -> Dict[str, str]:
    h: Dict[str, str] = {"Content-Type": "application/json"}
    if auth_header and auth_header.strip():
        h["Authorization"] = auth_header.strip()
    return h


def _base(base_url: Optional[str]) -> str:
    b = (base_url or FLOWDOC_API_BASE_URL or "").strip()
    if not b:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    return f"{b.rstrip('/')}/api/base"


async def _call(
    method: str,
    base_url: Optional[str],
    auth_header: Optional[str],
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Any] = None,
    timeout: float = 90.0,
) -> Dict[str, Any]:
    """Issue one request to ``/api/base{path}`` and return the parsed JSON dict.
    Raises ``ApiError(status, detail)`` on any non-2xx response."""
    url = f"{_base(base_url)}{path}"
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.request(
            method, url, headers=_headers(auth_header),
            params=params, json=json_body, timeout=timeout,
        )
    data: Any = None
    try:
        data = r.json()
    except Exception:
        data = None
    if r.status_code >= 400:
        detail: Any = None
        if isinstance(data, dict):
            data_dict = cast(Dict[str, Any], data)
            detail = data_dict.get("detail")
        raise ApiError(r.status_code, detail if detail is not None else (r.text or f"HTTP {r.status_code}"))
    if isinstance(data, dict):
        data = cast(Dict[str, Any], data)
        return data
    return {}


# ── bases ─────────────────────────────────────────────────────────────────────

async def get_base(base_url: Optional[str], auth_header: Optional[str], base_id: str) -> Optional[Dict[str, Any]]:
    """GET /bases/{id} → the Base dict, or None if not found / not owned."""
    try:
        data = await _call("GET", base_url, auth_header, f"/bases/{base_id}")
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    return data.get("base")


async def list_bases(base_url: Optional[str], auth_header: Optional[str]) -> List[Any]:
    data = await _call("GET", base_url, auth_header, "/bases")
    return data.get("bases") or []


async def create_base(
    base_url: Optional[str], auth_header: Optional[str], name: str, description: str, parent_id: Any,
) -> Dict[str, Any]:
    """POST /bases → full envelope (``base`` + ``flowdoc_item_id``). The server
    creates the flowbase tree node in-process, so the tool needn't."""
    return await _call(
        "POST", base_url, auth_header, "/bases",
        json_body={"name": name, "description": description, "parent_id": parent_id},
    )


async def query_catalog(
    base_url: Optional[str], auth_header: Optional[str], *, base_id: Any = None, owner_agent: Any = None,
    purpose: Any = None, source_task_id: Any = None, limit: int = 200,
) -> List[Any]:
    params: Dict[str, Any] = {"limit": limit}
    if base_id:
        params["base_id"] = base_id
    if owner_agent:
        params["owner_agent"] = owner_agent
    if purpose:
        params["purpose"] = purpose
    if source_task_id:
        params["source_task_id"] = source_task_id
    data = await _call("GET", base_url, auth_header, "/catalog", params=params)
    return data.get("catalog") or []


# ── tables ────────────────────────────────────────────────────────────────────

async def get_table(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str,
) -> Optional[Dict[str, Any]]:
    """GET a table's schema (existence check) → {table_id,name,schema} or None."""
    try:
        return await _call("GET", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}/schema")
    except ApiError as e:
        if e.status == 404:
            return None
        raise


async def list_tables(base_url: Optional[str], auth_header: Optional[str], base_id: str) -> List[Any]:
    data = await _call("GET", base_url, auth_header, f"/bases/{base_id}/tables")
    return data.get("tables") or []


async def create_table(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, name: str, schema: Any,
    *, owner_agent: Any = None, purpose: Any = None, source_task_id: Any = None,
) -> Dict[str, Any]:
    data = await _call(
        "POST", base_url, auth_header, f"/bases/{base_id}/tables",
        json_body={
            "name": name, "schema": schema,
            "owner_agent": owner_agent, "purpose": purpose, "source_task_id": source_task_id,
        },
    )
    return data.get("table") or {}


async def soft_delete_table(base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str) -> bool:
    try:
        await _call("DELETE", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}")
    except ApiError as e:
        if e.status == 404:
            return False
        raise
    return True


async def alter_schema(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str, operations: Any,
) -> Dict[str, Any]:
    data = await _call(
        "PATCH", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}/schema",
        json_body={"operations": operations},
    )
    return data.get("table") or {}


# ── rows ──────────────────────────────────────────────────────────────────────

async def insert_rows(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str, rows: Any,
) -> List[Any]:
    data = await _call(
        "POST", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}/rows",
        json_body={"rows": rows},
    )
    return data.get("row_ids") or []


async def query_rows(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str, *,
    filters: Any = None, sort: Any = None, order: str = "asc", limit: int = 100, offset: int = 0,
    fields: Any = None, group_by: Any = None, aggregate: Any = None, having: Any = None,
) -> Dict[str, Any]:
    """GET rows with the same filter/sort/group/aggregate contract as
    ``store.query_rows``. Returns the result payload (rows/seq/groups/…) without
    the ``success`` flag, so the handler can splat it under its own ``success``."""
    params: Dict[str, Any] = {"order": order, "limit": limit, "offset": offset}
    if filters is not None:
        params["filter"] = json.dumps(filters, ensure_ascii=False)
    if sort:
        params["sort"] = sort
    if fields:
        params["fields"] = fields if isinstance(fields, str) else ",".join(fields)
    if group_by:
        params["group_by"] = group_by if isinstance(group_by, str) else ",".join(group_by)
    if aggregate is not None:
        params["aggregate"] = json.dumps(aggregate, ensure_ascii=False)
    if having is not None:
        params["having"] = json.dumps(having, ensure_ascii=False)
    data = await _call(
        "GET", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}/rows", params=params,
    )
    data.pop("success", None)
    return data


async def update_row(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str, row_id: str, data_values: Any,
) -> Dict[str, Any]:
    data = await _call(
        "PATCH", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}/rows/{row_id}",
        json_body={"values": data_values or {}},
    )
    data.pop("success", None)
    return data


async def delete_rows(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, table_id: str, *,
    row_ids: Any = None, filters: Any = None,
) -> int:
    data = await _call(
        "DELETE", base_url, auth_header, f"/bases/{base_id}/tables/{table_id}/rows",
        json_body={"row_ids": row_ids, "filter": filters},
    )
    return int(data.get("deleted") or 0)


# ── dashboards ────────────────────────────────────────────────────────────────

async def list_dashboards(base_url: Optional[str], auth_header: Optional[str], base_id: str) -> List[Any]:
    data = await _call("GET", base_url, auth_header, f"/bases/{base_id}/dashboards")
    return data.get("dashboards") or []


async def get_dashboard(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, dash_id: str,
) -> Optional[Dict[str, Any]]:
    try:
        data = await _call("GET", base_url, auth_header, f"/bases/{base_id}/dashboards/{dash_id}")
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    return data.get("dashboard")


async def create_dashboard(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, name: str, config: Any,
) -> Dict[str, Any]:
    data = await _call(
        "POST", base_url, auth_header, f"/bases/{base_id}/dashboards",
        json_body={"name": name, "config": config},
    )
    return data.get("dashboard") or {}


async def patch_dashboard(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, dash_id: str, **kwargs: Any,
) -> Dict[str, Any]:
    data = await _call(
        "PATCH", base_url, auth_header, f"/bases/{base_id}/dashboards/{dash_id}",
        json_body=kwargs,
    )
    return data.get("dashboard") or {}


async def delete_dashboard(base_url: Optional[str], auth_header: Optional[str], base_id: str, dash_id: str) -> bool:
    try:
        await _call("DELETE", base_url, auth_header, f"/bases/{base_id}/dashboards/{dash_id}")
    except ApiError as e:
        if e.status == 404:
            return False
        raise
    return True


async def query_dashboard(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, dash_id: str, components: Any = None,
) -> Dict[str, Any]:
    """POST /dashboards/{id}/query — resolve the dashboard's components server-side
    (parallel + short TTL cache). Returns ``{component_id: {...}}``."""
    body: Dict[str, Any] = {"components": components} if components is not None else {}
    data = await _call(
        "POST", base_url, auth_header, f"/bases/{base_id}/dashboards/{dash_id}/query",
        json_body=body,
    )
    return data.get("results") or {}


# ── apps ──────────────────────────────────────────────────────────────────────

async def list_apps(base_url: Optional[str], auth_header: Optional[str], base_id: str) -> List[Any]:
    data = await _call("GET", base_url, auth_header, f"/bases/{base_id}/apps")
    return data.get("apps") or []


async def get_app(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, app_id: str,
) -> Optional[Dict[str, Any]]:
    try:
        data = await _call("GET", base_url, auth_header, f"/bases/{base_id}/apps/{app_id}")
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    return data.get("app")


async def create_app(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, name: str, config: Any,
) -> Dict[str, Any]:
    data = await _call(
        "POST", base_url, auth_header, f"/bases/{base_id}/apps",
        json_body={"name": name, "config": config},
    )
    return data.get("app") or {}


async def update_app(
    base_url: Optional[str], auth_header: Optional[str], base_id: str, app_id: str, **kwargs: Any,
) -> Dict[str, Any]:
    data = await _call(
        "PUT", base_url, auth_header, f"/bases/{base_id}/apps/{app_id}",
        json_body=kwargs,
    )
    return data.get("app") or {}


async def delete_app(base_url: Optional[str], auth_header: Optional[str], base_id: str, app_id: str) -> bool:
    try:
        await _call("DELETE", base_url, auth_header, f"/bases/{base_id}/apps/{app_id}")
    except ApiError as e:
        if e.status == 404:
            return False
        raise
    return True
