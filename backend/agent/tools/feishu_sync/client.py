"""飞书同步 API 客户端 —— 飞书同步 Agent 工具的 HTTP 层。

飞书同步子系统住在 flowdoc-server（`/api/feishu/sync/*`，与 flowbase/paper 同构）。本模块是
Flops 侧调它的 httpx 客户端：每个函数取 ``base_url`` + ``auth_header``（由工具分发上下文按
请求解析），转发到 flowdoc-server。非 2xx 抛 ``ApiError``（继承 ``ValueError``，好让工具分发的
``except (ValueError, LookupError)`` 把干净的错误信息给到 LLM，而不是 traceback）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, cast

import httpx
from infra.device_attribution import origin_headers

try:
    from config import FLOWDOC_API_BASE_URL
except ImportError:
    FLOWDOC_API_BASE_URL = os.getenv("FLOWDOC_API_BASE_URL", "")  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化，非运行时可变状态


class ApiError(ValueError):
    """一次飞书同步 API 返回了非 2xx。继承 ValueError，让分发层统一转成 LLM 可读文本。"""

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
    return f"{b.rstrip('/')}/api/feishu/sync"


async def _call(
    method: str,
    base_url: Optional[str],
    auth_header: Optional[str],
    path: str,
    *,
    json_body: Optional[Any] = None,
    timeout: float = 200.0,
) -> Any:
    """发一次请求，返回解析后的 JSON。非 2xx → ApiError（带上游 detail）。

    trust_env=False：显式绕开进程内代理，直连 flowdoc-server（与其它 flowdoc 工具一致）。
    """
    url = f"{_base(base_url)}{path}"
    async with httpx.AsyncClient(trust_env=False, headers=origin_headers()) as client:
        r = await client.request(
            method, url, headers=_headers(auth_header), json=json_body, timeout=timeout
        )
    try:
        data = r.json()
    except Exception:
        data = None
    if r.status_code >= 400:
        detail = cast(Dict[str, Any], data).get("detail") if isinstance(data, dict) else None
        raise ApiError(r.status_code, detail or f"HTTP {r.status_code}")
    return data


async def list_targets(base_url: Optional[str], auth_header: Optional[str], doc_id: str) -> List[Dict[str, Any]]:
    """GET /sync/{doc_id}/targets —— 返回该文档的同步目标列表。"""
    did = str(doc_id or "").strip()
    if not did:
        raise ValueError("doc_id is required")
    data = await _call("GET", base_url, auth_header, f"/{did}/targets", timeout=30.0)
    return cast(List[Dict[str, Any]], cast(Dict[str, Any], data).get("targets", [])) if isinstance(data, dict) else []


async def push_all(
    base_url: Optional[str], auth_header: Optional[str], doc_id: str, *,
    content: str, title: str = "", force: bool = False,
) -> Dict[str, Any]:
    """POST /sync/{doc_id}/push-all —— 把 markdown 正文推送到该文档的全部同步目标。"""
    did = str(doc_id or "").strip()
    if not did:
        raise ValueError("doc_id is required")
    body = {
        "format": "markdown",
        "content": content,
        "title": title or "",
        "force": bool(force),
        "incremental": True,
    }
    data = await _call("POST", base_url, auth_header, f"/{did}/push-all", json_body=body)
    return cast(Dict[str, Any], data) if isinstance(data, dict) else {}


async def get_overview(base_url: Optional[str], auth_header: Optional[str]) -> List[Dict[str, Any]]:
    """GET /sync/overview —— 返回所有配置了同步目标的文档概览。"""
    data = await _call("GET", base_url, auth_header, "/overview", timeout=30.0)
    return cast(List[Dict[str, Any]], cast(Dict[str, Any], data).get("docs", [])) if isinstance(data, dict) else []
