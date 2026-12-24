"""
FlowDoc API 客户端（与 /api/tree、/api/doc 契约一致）
用于 Flops 后端调用 FlowDoc 的文档树与文档创建。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, cast

import httpx
from infra.device_attribution import origin_headers

logger = logging.getLogger(__name__)

try:
    from config import FLOWDOC_API_BASE_URL as _cfg_flowdoc_api_base_url
except ImportError:
    _cfg_flowdoc_api_base_url = None

FLOWDOC_API_BASE_URL: str = (
    str(cast(Any, _cfg_flowdoc_api_base_url))
    if _cfg_flowdoc_api_base_url is not None
    else os.getenv("FLOWDOC_API_BASE_URL", "")
)


def _headers(auth_header: str) -> Dict[str, str]:
    h: Dict[str, str] = {"Content-Type": "application/json"}
    if auth_header and auth_header.strip():
        h["Authorization"] = auth_header.strip()
    return h


async def get_item(base_url: str, auth_header: str, item_id: str) -> Dict[str, Any]:
    """按 id 取单个树节点（含 name/title 等），对应 FlowDoc GET /api/tree/item/{id}。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    iid = str(item_id or "").strip()
    if not iid:
        raise ValueError("item_id is required")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.get(
            f"{base_url.rstrip('/')}/api/tree/item/{iid}",
            headers=_headers(auth_header),
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to get item"))
        item = data.get("item")
        if not isinstance(item, dict):
            raise Exception("Invalid item in response")
        return cast(Dict[str, Any], item)


async def search_docs_api(
    base_url: str,
    auth_header: str,
    *,
    q: str,
    mode: str = "both",
    root_id: Optional[str] = None,
    max_results: int = 20,
) -> Dict[str, Any]:
    """调 FlowDoc 服务端 GET /api/search（标题+正文全文，权限口径同 /api/tree/tree）。
    返回 dict 并附 _status；非 2xx 不抛（由调用方决定回落本地标题搜索）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    params: Dict[str, Any] = {"q": q, "mode": mode, "max_results": max_results}
    if root_id:
        params["root_id"] = root_id
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.get(
            f"{base_url.rstrip('/')}/api/search",
            params=params,
            headers=_headers(auth_header),
            timeout=60.0,
        )
        try:
            parsed: Any = r.json()
        except Exception:
            parsed = {"ok": False, "error": f"non-json response: {r.text[:200]}"}
        if not isinstance(parsed, dict):
            parsed = {"ok": False, "error": "unexpected response shape"}
        data = cast(Dict[str, Any], parsed)
        data["_status"] = r.status_code
        return data


async def get_tree(base_url: str, auth_header: str) -> List[Any]:
    """获取当前用户的完整文档树（扁平）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.get(
            f"{base_url.rstrip('/')}/api/tree/tree",
            headers=_headers(auth_header),
            timeout=15.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to get tree"))
        return data.get("tree", [])


async def create_tree_item(
    base_url: str,
    auth_header: str,
    name: str,
    item_type: str,
    parent_id: Optional[str] = None,
    *,
    skip_tree_attach: bool = False,
) -> Dict[str, Any]:
    """在 FlowDoc 文档树中创建任意类型节点（document / folder / paper / …），返回 item。

    skip_tree_attach=True：创建内嵌文档（subdoc），写入父级 meta.subdocs，不出现在侧栏树；须提供 parent_id。
    """
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    t = str(item_type or "").strip()
    if t not in ("document", "folder", "transcription", "webpage", "paper", "flowbase"):
        raise ValueError(f"unsupported item type: {item_type}")
    pid = str(parent_id).strip() if parent_id else None
    if skip_tree_attach and not pid:
        raise ValueError("parent_id is required when skip_tree_attach=True")
    body: Dict[str, Any] = {"name": str(name or "").strip() or "未命名", "type": t, "parentId": pid}
    if skip_tree_attach:
        body["skipTreeAttach"] = True
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.post(
            f"{base_url.rstrip('/')}/api/tree/item",
            headers=_headers(auth_header),
            json=body,
            timeout=30.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to create item"))
        item = data.get("item")
        if not isinstance(item, dict):
            raise Exception("Invalid item in response")
        return cast(Dict[str, Any], item)


async def update_tree_item(
    base_url: str,
    auth_header: str,
    item_id: str,
    *,
    name: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    parent_id: Optional[str] = None,
) -> Dict[str, Any]:
    """PUT /api/tree/item/{id}：更新名称、meta 或父节点。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    iid = str(item_id or "").strip()
    if not iid:
        raise ValueError("item_id is required")
    body: Dict[str, Any] = {}
    if name is not None:
        body["name"] = name
    if meta is not None:
        body["meta"] = meta
    if parent_id is not None:
        body["parentId"] = parent_id
    if not body:
        raise ValueError("no fields to update")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.put(
            f"{base_url.rstrip('/')}/api/tree/item/{iid}",
            headers=_headers(auth_header),
            json=body,
            timeout=30.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to update item"))
        item = data.get("item")
        if not isinstance(item, dict):
            raise Exception("Invalid item in response")
        return cast(Dict[str, Any], item)


async def create_document(base_url: str, auth_header: str, title: str, parent_id: Optional[str]) -> Dict[str, Any]:
    """在 FlowDoc 中创建一篇空文档，返回 item（含 id）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.post(
            f"{base_url.rstrip('/')}/api/tree/item",
            headers=_headers(auth_header),
            json={"name": title, "type": "document", "parentId": parent_id},
            timeout=15.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to create document"))
        return data.get("item", {})


class FlowDocBatchDeleteError(Exception):
    """FlowDoc 原子批量删除失败（携带 HTTP 状态码与服务端 error_code 供并发重试/失败判定）。"""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = str(error_code or "")


async def delete_item(base_url: str, auth_header: str, item_id: str) -> Dict[str, Any]:
    """删除 FlowDoc 中的单个文档或文件夹（递归删除子项）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.delete(
            f"{base_url.rstrip('/')}/api/tree/item/{item_id}",
            headers=_headers(auth_header),
            timeout=15.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to delete item"))
        return data


async def batch_delete_items(
    base_url: str,
    auth_header: str,
    item_ids: List[str],
    *,
    required_ancestor_id: Optional[str] = None,
    required_ancestor_parent_id: Optional[str] = None,
    expected_parents: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """调用 FlowDoc 原子 WATCH+MULTI/EXEC 批量删除接口（POST /api/tree/items/batch-delete）。

    - 传入 `required_ancestor_id`、`required_ancestor_parent_id` 与 `expected_parents` 时，
      flowdoc-server 在同一 Redis WATCH 事务内校验所有目标节点（及其祖先链）仍归属该草稿目录、
      草稿目录仍直属 `/tmp` 草稿根、且父节点未变；
    - 无论转正发生在 `get_tree()` 与 `batch-delete` 之间，还是发生在 WATCH 之后 EXEC 之前，
      flowdoc-server 均返回 HTTP 409（`batch_delete_precondition_failed` / `batch_delete_conflict`），
      绝不误删已转正到正式目录的文档；
    - 网络超时统一抛出 `FlowDocBatchDeleteError(503, "batch_delete_outcome_unknown", ...)`，
      不假定提交成功或失败，交由调用方保留墓碑并在下一轮重拉树幂等对账。
    """
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    clean_ids = [str(x).strip() for x in item_ids if str(x or "").strip()]
    if not clean_ids:
        return {"success": True, "deleted_ids": [], "deleted_root_ids": []}
    body: Dict[str, Any] = {"item_ids": clean_ids}
    if required_ancestor_id is not None and str(required_ancestor_id).strip():
        body["required_ancestor_id"] = str(required_ancestor_id).strip()
    if required_ancestor_parent_id is not None and str(required_ancestor_parent_id).strip():
        body["required_ancestor_parent_id"] = str(required_ancestor_parent_id).strip()
    if expected_parents:
        clean_ep = {
            str(k).strip(): str(v).strip()
            for k, v in expected_parents.items()
            if str(k or "").strip() and str(v or "").strip()
        }
        if clean_ep:
            body["expected_parents"] = clean_ep
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        try:
            r = await client.post(
                f"{base_url.rstrip('/')}/api/tree/items/batch-delete",
                headers=_headers(auth_header),
                json=body,
                timeout=20.0,
            )
        except httpx.TimeoutException as exc:
            raise FlowDocBatchDeleteError(
                503,
                "batch_delete_outcome_unknown",
                f"FlowDoc batch-delete timed out; outcome unknown, refresh and reconcile before retrying: {exc}",
            ) from exc
        try:
            raw_data: Any = r.json()
        except Exception:
            raw_data = {}
        payload: Dict[str, Any] = cast(Dict[str, Any], raw_data) if isinstance(raw_data, dict) else {}
        if r.status_code != 200 or not payload.get("success"):
            err_code = str(payload.get("error_code") or "")
            err_msg = str(payload.get("error") or payload.get("detail") or f"HTTP {r.status_code}")
            raise FlowDocBatchDeleteError(r.status_code, err_code, err_msg)
        return payload


async def move_item(base_url: str, auth_header: str, item_id: str, parent_id: str) -> Dict[str, Any]:
    """将 FlowDoc 中的文档或文件夹移动到新父节点下。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.put(
            f"{base_url.rstrip('/')}/api/tree/item/{item_id}",
            headers=_headers(auth_header),
            json={"parentId": parent_id},
            timeout=15.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to move item"))
        return data.get("item", {})


async def promote_subdoc_to_tree(base_url: str, auth_header: str, item_id: str) -> Dict[str, Any]:
    """将内嵌文档移入侧栏树（与锚点同级）；对应 POST /api/tree/item/{id}/promote-subdoc。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    iid = str(item_id or "").strip()
    if not iid:
        raise ValueError("item_id is required")
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.post(
            f"{base_url.rstrip('/')}/api/tree/item/{iid}/promote-subdoc",
            headers=_headers(auth_header),
            json={},
            timeout=60.0,
        )
        r.raise_for_status()
        data: Any = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to promote subdoc"))
        item = data.get("item")
        if not isinstance(item, dict):
            raise Exception("Invalid item in promote-subdoc response")
        return cast(Dict[str, Any], item)
