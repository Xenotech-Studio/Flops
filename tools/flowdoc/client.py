"""
FlowDoc API 客户端（与 /api/tree、/api/doc 契约一致）
用于 Flops 后端调用 FlowDoc 的文档树与文档创建。
"""
from __future__ import annotations

import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

try:
    from config import FLOWDOC_API_BASE_URL
except ImportError:
    FLOWDOC_API_BASE_URL = os.getenv("FLOWDOC_API_BASE_URL", "")


def _headers(auth_header: str) -> dict:
    h = {"Content-Type": "application/json"}
    if auth_header and auth_header.strip():
        h["Authorization"] = auth_header.strip()
    return h


async def get_item(base_url: str, auth_header: str, item_id: str) -> dict:
    """按 id 取单个树节点（含 name/title 等），对应 FlowDoc GET /api/tree/item/{id}。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    iid = str(item_id or "").strip()
    if not iid:
        raise ValueError("item_id is required")
    async with httpx.AsyncClient() as client:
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
        return item


async def get_tree(base_url: str, auth_header: str) -> list:
    """获取当前用户的完整文档树（扁平）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient() as client:
        r = await client.get(
            f"{base_url.rstrip('/')}/api/tree/tree",
            headers=_headers(auth_header),
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to get tree"))
        return data.get("tree", [])


async def create_document(base_url: str, auth_header: str, title: str, parent_id: Optional[str]) -> dict:
    """在 FlowDoc 中创建一篇空文档，返回 item（含 id）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient() as client:
        r = await client.post(
            f"{base_url.rstrip('/')}/api/tree/item",
            headers=_headers(auth_header),
            json={"name": title, "type": "document", "parentId": parent_id},
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to create document"))
        return data.get("item", {})


async def delete_item(base_url: str, auth_header: str, item_id: str) -> dict:
    """删除 FlowDoc 中的单个文档或文件夹（递归删除子项）。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient() as client:
        r = await client.delete(
            f"{base_url.rstrip('/')}/api/tree/item/{item_id}",
            headers=_headers(auth_header),
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to delete item"))
        return data


async def move_item(base_url: str, auth_header: str, item_id: str, parent_id: str) -> dict:
    """将 FlowDoc 中的文档或文件夹移动到新父节点下。"""
    if not base_url:
        raise ValueError("FLOWDOC_API_BASE_URL is not set")
    async with httpx.AsyncClient() as client:
        r = await client.put(
            f"{base_url.rstrip('/')}/api/tree/item/{item_id}",
            headers=_headers(auth_header),
            json={"parentId": parent_id},
            timeout=15.0,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise Exception(data.get("error", "Failed to move item"))
        return data.get("item", {})
