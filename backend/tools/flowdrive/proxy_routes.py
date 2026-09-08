"""网盘元数据走 Flops 代理（CLI/Core/Agent 与 flowdriveserver 之间的控制面）。

大文件上传/下载由执行端或 Core 使用 shared.flowdrive_api 直连 drive 域名，不经 Flops 转发包体。
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Callable, List, Optional, cast
from urllib.parse import quote

import httpx
from fastapi import Depends, HTTPException, Request

if TYPE_CHECKING:
    from fastapi import FastAPI

try:
    from config import FLOWDRIVE_API_BASE as _CONFIG_FLOWDRIVE_API_BASE  # type: ignore
except ImportError:
    _CONFIG_FLOWDRIVE_API_BASE = ""  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化，非运行时可变状态


def flowdrive_api_base() -> str:
    raw = (
        str(_CONFIG_FLOWDRIVE_API_BASE or "").strip()
        or (os.getenv("FLOWDRIVE_API_BASE") or "").strip()
    )
    return (raw or "http://127.0.0.1:9995/api").rstrip("/")


def _bearer_from_request(request: Request) -> str:
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    return auth


def register_flowdrive_proxy_routes(app: "FastAPI", get_current_user_id: Callable[..., Any]) -> None:
    """注册 GET /api/drive/ls、GET /api/drive/file/{id}（仅 JSON 元数据）。"""

    @app.get("/api/drive/ls")
    async def api_drive_ls(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request,
        parent_id: Optional[str] = None,
        user_id: str = Depends(get_current_user_id),
    ) -> Any:
        _ = user_id  # 已由依赖校验 token；转发时用请求内原 Bearer
        auth = _bearer_from_request(request)
        base = flowdrive_api_base()
        async with httpx.AsyncClient(trust_env=False) as client:
            resolved = (parent_id or "").strip() or None
            if not resolved:
                r = await client.get(f"{base}/my_root", headers={"Authorization": auth}, timeout=30.0)
                if r.status_code == 404:
                    cr = await client.post(
                        f"{base}/my_root",
                        headers={"Authorization": auth, "Content-Type": "application/json"},
                        json={"name": "drive", "type": "folder", "parentId": None, "size": 0},
                        timeout=30.0,
                    )
                    if cr.status_code >= 400:
                        raise HTTPException(status_code=cr.status_code, detail=cr.text)
                    root = cr.json()
                else:
                    r.raise_for_status()
                    root = r.json()
                rid = root.get("folder_id") or root.get("id")
                if not rid:
                    raise HTTPException(status_code=502, detail="drive my_root missing folder id")
                resolved = str(rid)

            fr = await client.get(
                f"{base}/files",
                headers={"Authorization": auth},
                params={"parentId": resolved},
                timeout=120.0,
            )
            if fr.status_code >= 400:
                raise HTTPException(status_code=fr.status_code, detail=fr.text)
            files = fr.json()
            if not isinstance(files, list):
                raise HTTPException(status_code=502, detail="unexpected drive /files response")
            files = cast(List[Any], files)
            return {"parent_id": resolved, "files": files}

    @app.get("/api/drive/file/{file_id}")
    async def api_drive_file_meta(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request,
        file_id: str,
        user_id: str = Depends(get_current_user_id),
    ) -> Any:
        _ = user_id
        auth = _bearer_from_request(request)
        base = flowdrive_api_base()
        fid = quote(str(file_id).strip(), safe="")
        async with httpx.AsyncClient(trust_env=False) as client:
            r = await client.get(f"{base}/files/{fid}", headers={"Authorization": auth}, timeout=60.0)
            if r.status_code >= 400:
                raise HTTPException(status_code=r.status_code, detail=r.text)
            return r.json()
