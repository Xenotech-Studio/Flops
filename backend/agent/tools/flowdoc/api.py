"""
FlowDoc proxy routes.

POST/GET /api/flowdoc/doc/{doc_id}/snapshot
GET      /api/flowdoc/tree/item/{doc_id}
*        /api/flowdoc/tx/{tree_subpath:path}
*        /api/paper/{paper_subpath:path}
WS       /api/flowdoc/ws/{doc_id}
"""
import asyncio
import logging
import os
from typing import Optional, Dict

import httpx
from infra.device_attribution import origin_headers
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from urllib.parse import urlencode, quote

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id, ws_access_token
from agent.tools.flowdoc.gate import (
    _get_flowdoc_config,  # pyright: ignore[reportPrivateUsage]
    _get_flowdoc_ws_url,  # pyright: ignore[reportPrivateUsage]
)
from agent.tools.flowdoc.client import get_item as flowdoc_client_get_item
from agent.tools.flowdoc.draft_area import doc_get_draft_area_handler
from agent.conversation_system.data import conversation as _conversation_data
from subsystems.user_system import get_user_id_from_token

router = APIRouter()


# ---------------------------------------------------------------------------
# 发起方设备标识的透传
#
# `X-Flops-Device-Id` 是全站既有约定（Desktop 的 getAuthHeaders / remoteMic /
# flowtaskCoreInit 都在发，本服务多处端点已在读），语义是**发起方设备**。注意它与
# 工具调用链里 query/body 的 `device_id`（= **目标执行端**）不是一回事，别混。
#
# 本网关只做**原样透传**：不自己造值、不改写、不校验归属——值是客户端自报的旁路
# 可观测量，供 FlowDoc 侧日志回答「这次写入是哪台设备发来的」，**不可用于授权**。
# 缺失（老客户端 / 无头调用）是正常情况，透传时直接不带该 header。
# ---------------------------------------------------------------------------
_ORIGIN_DEVICE_ID_HEADER = "X-Flops-Device-Id"
_ORIGIN_DEVICE_ID_QUERY = "origin_device_id"
_ORIGIN_DEVICE_ID_MAX_LEN = 128


def _sanitize_origin_device_id(raw: Optional[str]) -> str:
    """清洗自报值：去空白与不可打印字符（防日志注入），截长度。空值返回 ""。"""
    val = str(raw or "").strip()
    if not val:
        return ""
    val = "".join(ch for ch in val if ch.isprintable() and ch != " ")
    return val[:_ORIGIN_DEVICE_ID_MAX_LEN]


def _origin_device_headers(request: Request) -> Dict[str, str]:
    """入站带了发起方设备标识就原样透传，否则返回空 dict（不要塞空 header）。"""
    val = _sanitize_origin_device_id(request.headers.get(_ORIGIN_DEVICE_ID_HEADER))
    return {_ORIGIN_DEVICE_ID_HEADER: val} if val else {}


@router.post("/api/flowdoc/doc/{doc_id}/snapshot")
async def flowdoc_proxy_snapshot(
    doc_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """将前端上传的 Y.Doc 快照二进制转发到 FlowDoc 后端。鉴权与会话解析与 GET snapshot 一致。"""
    did = str(doc_id or "").strip()
    if not did:
        raise HTTPException(status_code=400, detail="missing doc_id")
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    body = await request.body()
    url = f"{base_url.rstrip('/')}/api/doc/{did}/snapshot"
    headers = {"Content-Type": "application/octet-stream", "Authorization": auth_header}
    headers.update(_origin_device_headers(request))
    try:
        async with httpx.AsyncClient(timeout=30.0, trust_env=False, headers=origin_headers()) as client:
            r = await client.post(url, content=body, headers=headers)
            if r.status_code != 200:
                return JSONResponse(
                    content={"ok": False, "error": r.text or str(r.status_code)},
                    status_code=r.status_code,
                )
            return r.json()
    except Exception as e:
        logging.getLogger(__name__).exception("flowdoc snapshot proxy error")
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/flowdoc/doc/{doc_id}/snapshot")
async def flowdoc_proxy_get_snapshot(
    doc_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """代理从 FlowDoc GET 文档 Yjs 快照，供 Web Cowriter 等与 /tools_for_backend/export_doc 同源 hydrate。"""
    did = str(doc_id or "").strip()
    if not did:
        raise HTTPException(status_code=400, detail="missing doc_id")
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    url = f"{base_url.rstrip('/')}/api/doc/{did}/snapshot"
    headers: Dict[str, str] = {}
    if auth_header:
        headers["Authorization"] = auth_header
    headers.update(_origin_device_headers(request))
    try:
        async with httpx.AsyncClient(timeout=45.0, trust_env=False, headers=origin_headers()) as client:
            r = await client.get(url, headers=headers)
            if r.status_code != 200:
                return Response(
                    content=r.content or b"",
                    status_code=r.status_code,
                    media_type="text/plain; charset=utf-8",
                )
            return Response(
                content=r.content,
                media_type="application/octet-stream",
                headers={"Cache-Control": "no-store"},
            )
    except Exception as e:
        logging.getLogger(__name__).exception("flowdoc get snapshot proxy error")
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/api/flowdoc/draft-area")
async def flowdoc_get_session_draft_area(
    request: Request,
    conversation_id: str = Query(...),
    create: bool = Query(False),
    user_id: str = Depends(get_current_user_id),
):
    """当前登录用户查询（或按需创建）其名下指定对话的 FlowDoc「对话草稿箱」稳定入口。"""
    cid = (conversation_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="missing conversation_id")
    row = _conversation_data.get_conversation(cid)
    if row is None or str(row.get("user_id") or "") != user_id:
        raise HTTPException(status_code=404, detail="conversation not found")
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    return await doc_get_draft_area_handler(
        create=bool(create),
        user_id=user_id,
        conversation_id=cid,
        base_url=base_url,
        auth_header=auth_header,
    )


@router.get("/api/flowdoc/tree/item/{doc_id}")
async def flowdoc_get_tree_item_meta(
    doc_id: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """供前端工具卡片展示文档真标题：代理 FlowDoc GET /api/tree/item/{id}。"""
    did = str(doc_id or "").strip()
    if not did:
        return {"success": False, "error": "missing doc_id"}
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        return {"success": False, "error": "FLOWDOC_API_BASE_URL not configured"}
    if not auth_header:
        return {"success": False, "error": "missing FlowDoc auth"}
    try:
        item = await flowdoc_client_get_item(base_url, auth_header, did)
        raw_name = item.get("name")
        name = str(raw_name).strip() if raw_name is not None else ""
        return {"success": True, "id": did, "name": name or None}
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        logging.getLogger(__name__).warning("flowdoc tree item %s HTTP %s", did, code)
        if code == 404:
            return {"success": False, "error": "not_found", "id": did}
        return {"success": False, "error": f"FlowDoc HTTP {code}", "id": did}
    except Exception as e:
        logging.getLogger(__name__).warning("flowdoc tree item %s failed: %s", did, e)
        return {"success": False, "error": str(e), "id": did}


@router.post("/api/flowdoc/tx/items/batch-delete")
async def flowdoc_batch_delete_proxy(
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """Forward {item_ids: [...]} to FlowDoc's authoritative batch deletion.

    FlowDoc validates every target before mutation and returns success,
    deleted_ids (including descendants), and deleted_root_ids. Preserve its
    non-2xx errors, including uncertain commit outcomes; never retry deletion.
    """
    return await flowdoc_tree_api_proxy(
        "items/batch-delete", request, user_id, conversation_id,
    )


@router.api_route("/api/flowdoc/tx/{tree_subpath:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def flowdoc_tree_api_proxy(
    tree_subpath: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """
    将 FlowDoc 文档树 REST（/api/tree/...）经 Flops 转发，供 Cowriter 内 RichEditor 使用。
    契约与 FlowDoc createDocTreeClient 一致（JSON 含 ok / item / tree 等）。
    """
    sub = str(tree_subpath or "").strip().lstrip("/")
    if not sub or ".." in sub.split("/"):
        raise HTTPException(status_code=400, detail="invalid tree path")
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    upstream = f"{base_url.rstrip('/')}/api/tree/{sub}"
    headers: Dict[str, str] = {"Authorization": auth_header}
    headers.update(_origin_device_headers(request))
    body: Optional[bytes] = None
    if request.method in ("POST", "PUT"):
        body = await request.body()
        ct = (request.headers.get("content-type") or "").strip()
        if ct:
            headers["Content-Type"] = ct
    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        media = (r.headers.get("content-type") or "").strip() or "application/json; charset=utf-8"
        return Response(content=r.content, status_code=r.status_code, media_type=media)
    except Exception as e:
        logging.getLogger(__name__).exception("flowdoc tree proxy error: %s", e)
        raise HTTPException(status_code=502, detail=str(e))


@router.api_route("/api/paper/{paper_subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def flowdoc_paper_api_proxy(
    paper_subpath: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """
    将 flowdoc-server 的论文 HTML/PDF 辅助 API（/api/paper/...）经 Flops 转发。
    与 FlowDoc 网页同源，Cowriter 内 PaperEditor 使用相对路径 /api/paper/* 时需此代理。
    """
    sub = str(paper_subpath or "").strip().lstrip("/")
    if not sub or ".." in sub.split("/"):
        raise HTTPException(status_code=400, detail="invalid paper path")
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    qp = [(k, v) for k, v in request.query_params.multi_items() if k != "conversation_id"]
    qs = urlencode(qp) if qp else ""
    upstream = f"{base_url.rstrip('/')}/api/paper/{sub}" + (f"?{qs}" if qs else "")
    headers: Dict[str, str] = {"Authorization": auth_header}
    body: Optional[bytes] = None
    if request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()
        ct = (request.headers.get("content-type") or "").strip()
        if ct:
            headers["Content-Type"] = ct
    # translate-arxiv-html/stream 等是 SSE 长流，必须逐块转发，否则代理层缓冲整流会永久 pending
    if sub.startswith("translate-arxiv-html"):
        async def _sse_iter():
            async with httpx.AsyncClient(timeout=None, trust_env=False, headers=origin_headers()) as client:
                async with client.stream(
                    request.method, upstream, headers=headers, content=body
                ) as r:
                    async for chunk in r.aiter_bytes():
                        yield chunk
        return StreamingResponse(
            _sse_iter(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    # 抓取/重处理 arXiv HTML 可能较慢，长于文档树代理
    timeout = 300.0 if ("fetch-arxiv" in sub or "reprocess-arxiv" in sub) else 90.0
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        media = (r.headers.get("content-type") or "").strip() or "application/json; charset=utf-8"
        return Response(content=r.content, status_code=r.status_code, media_type=media)
    except Exception as e:
        logging.getLogger(__name__).exception("flowdoc paper proxy error: %s", e)
        raise HTTPException(status_code=502, detail=str(e))


@router.websocket("/api/flowdoc/ws/{doc_id}")
async def flowdoc_proxy_websocket(websocket: WebSocket, doc_id: str):
    """将浏览器 WebSocket 与 FlowDoc 文档同步 WS 双向转发。需带鉴权：query 传 access_token（Flops 登录 token），转发到 FlowDoc 时带 FlowDoc 的 Authorization。"""
    # 从 query 取 Flops access_token，解析 user_id，再取 FlowDoc 认证并带给 FlowDoc
    # query ?access_token= 优先；cookie 模式（浏览器无 JS token）回退 SSO Cookie estore_access_token。
    token = ws_access_token(websocket)
    user_id = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return
    try:
        base_url = os.getenv("FLOWDOC_API_BASE_URL", "")
        try:
            from config import FLOWDOC_API_BASE_URL as _u
            base_url = _u or base_url
        except ImportError:
            pass
    except Exception:
        base_url = ""
    if not base_url:
        await websocket.close(code=1011, reason="FLOWDOC_API_BASE_URL not configured")
        return
    # 浏览器 WebSocket API 通过 query 传来源；旧客户端缺失时保持未知。
    origin_device_id = _sanitize_origin_device_id(
        websocket.query_params.get(_ORIGIN_DEVICE_ID_QUERY)
    )
    flowdoc_ws_url = _get_flowdoc_ws_url(base_url, doc_id, origin_device_id)
    try:
        import websockets
    except ImportError:
        await websocket.close(code=1011, reason="websockets package required for FlowDoc proxy")
        return

    # 与 FlowDoc 用户系统互通：用 query 里的 Flops token 作为 Bearer 连 FlowDoc
    # websockets>=10 使用 extra_headers；误用 additional_headers 会落入 **kwargs 传到 asyncio.create_connection 并触发 TypeError，导致代理永远连不上 FlowDoc
    extra_headers: Dict[str, str] = origin_headers()
    if token and token.strip():
        extra_headers["Authorization"] = f"Bearer {token.strip()}"

    await websocket.accept()

    async def run_proxy():
        remote = None
        try:
            remote = await websockets.connect(
                flowdoc_ws_url,
                extra_headers=extra_headers if extra_headers else None,
            )
            closed = asyncio.Event()

            async def from_client():
                try:
                    while not closed.is_set():
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("type") == "websocket.receive":
                            if "bytes" in msg:
                                await remote.send(msg["bytes"])
                            elif "text" in msg:
                                await remote.send(msg["text"])
                except WebSocketDisconnect:
                    pass
                except Exception:
                    pass
                finally:
                    closed.set()
                    if remote and not remote.closed:
                        await remote.close()

            async def from_remote():
                try:
                    while not closed.is_set() and remote and not remote.closed:
                        try:
                            message = await asyncio.wait_for(remote.recv(), timeout=1.0)
                            if isinstance(message, bytes):
                                await websocket.send_bytes(message)
                            else:
                                await websocket.send_text(message)
                        except asyncio.TimeoutError:
                            continue
                except Exception:
                    pass
                finally:
                    closed.set()

            await asyncio.gather(from_client(), from_remote())
        except WebSocketDisconnect:
            pass
        except Exception as e:
            logging.getLogger(__name__).exception(
                "flowdoc ws proxy error (check FLOWDOC_API_BASE_URL, FlowDoc /api/ws auth, shared Redis): %s",
                e,
            )
        finally:
            if remote and not remote.closed:
                await remote.close()
            try:
                await websocket.close()
            except Exception:
                pass

    await run_proxy()


# ── Feishu sync (/api/feishu/*) ────────────────────────────────────────────────
# FlowDoc standalone's feishu_routes.py (678 lines) handles OAuth, credential
# management, document listing, and push/pull. CowriterDocPane on Desktop calls
# these through Flops proxy → flowdoc-server:9993.

@router.api_route("/api/feishu/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def flowdoc_feishu_api_proxy(
    subpath: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """将 flowdoc-server 的飞书同步 API（/api/feishu/...）经 Flops 转发。"""
    sub = str(subpath or "").strip().lstrip("/")
    if not sub or ".." in sub.split("/"):
        raise HTTPException(status_code=400, detail="invalid feishu path")
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    qp = [(k, v) for k, v in request.query_params.multi_items() if k != "conversation_id"]
    qs = urlencode(qp) if qp else ""
    upstream = f"{base_url.rstrip('/')}/api/feishu/{sub}" + (f"?{qs}" if qs else "")
    headers: Dict[str, str] = {"Authorization": auth_header}
    body: Optional[bytes] = None
    if request.method in ("POST", "PUT"):
        body = await request.body()
        ct = (request.headers.get("content-type") or "").strip()
        if ct:
            headers["Content-Type"] = ct
    # push/push-all 含视频压缩上传，最长 10 分钟
    is_push = sub.endswith("/push") or sub.endswith("/push-all")
    timeout = 600.0 if is_push else 90.0
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        media = (r.headers.get("content-type") or "").strip() or "application/json; charset=utf-8"
        return Response(content=r.content, status_code=r.status_code, media_type=media)
    except Exception as e:
        logging.getLogger(__name__).exception("flowdoc feishu proxy error: %s", e)
        raise HTTPException(status_code=502, detail=str(e))


# ── FlowBase (/api/base/*) ────────────────────────────────────────────────────
# FlowBase is a FlowDoc document type; its backend lives in flowdoc-server (like
# paper). Flops only proxies — the REST catch-all mirrors flowdoc_paper_api_proxy,
# the WS proxy mirrors flowdoc_proxy_websocket.

@router.api_route("/api/base/{base_subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def flowdoc_base_api_proxy(
    base_subpath: str,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    conversation_id: Optional[str] = Query(None),
):
    """将 flowdoc-server 的 FlowBase API（/api/base/...）经 Flops 转发。与 FlowDoc 网页
    同源，Cowriter 内 FlowBaseView 使用相对路径 /api/base/* 时需此代理。"""
    sub = str(base_subpath or "").strip().lstrip("/")
    if not sub or ".." in sub.split("/"):
        raise HTTPException(status_code=400, detail="invalid base path")
    cid = (conversation_id or "").strip()
    flops_auth = (request.headers.get("Authorization") or "").strip()
    base_url, auth_header = _get_flowdoc_config(
        user_id, cid, flops_authorization=flops_auth or None
    )
    if not base_url:
        raise HTTPException(status_code=502, detail="FLOWDOC_API_BASE_URL not configured")
    if not auth_header:
        raise HTTPException(status_code=401, detail="missing FlowDoc auth")
    qp = [(k, v) for k, v in request.query_params.multi_items() if k != "conversation_id"]
    qs = urlencode(qp) if qp else ""
    upstream = f"{base_url.rstrip('/')}/api/base/{sub}" + (f"?{qs}" if qs else "")
    headers: Dict[str, str] = {"Authorization": auth_header}
    body: Optional[bytes] = None
    if request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()
        ct = (request.headers.get("content-type") or "").strip()
        if ct:
            headers["Content-Type"] = ct
    try:
        async with httpx.AsyncClient(timeout=90.0, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        media = (r.headers.get("content-type") or "").strip() or "application/json; charset=utf-8"
        return Response(content=r.content, status_code=r.status_code, media_type=media)
    except Exception as e:
        logging.getLogger(__name__).exception("flowdoc base proxy error: %s", e)
        raise HTTPException(status_code=502, detail=str(e))


def _get_flowbase_ws_url(base_url: str, table_id: str) -> str:
    """从 FlowDoc HTTP base URL 得到 FlowBase 协作 WS URL（/api/base/ws/{table_id}）。"""
    base = (base_url or "").strip().rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[8:]
    elif base.startswith("http://"):
        base = "ws://" + base[7:]
    elif base and not base.startswith("ws"):
        base = "wss://" + base
    return f"{base}/api/base/ws/{table_id}"


@router.websocket("/api/base/ws/{table_id}")
async def flowdoc_base_proxy_websocket(websocket: WebSocket, table_id: str):
    """将浏览器 FlowBase 协作 WS 与 flowdoc-server 的 /api/base/ws/{table_id} 双向转发。
    鉴权：query 传 access_token（Flops 登录 token），转发到 flowdoc-server 时带 Bearer。"""
    # query ?access_token= 优先；cookie 模式（浏览器无 JS token）回退 SSO Cookie estore_access_token。
    token = ws_access_token(websocket)
    user_id = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            pass
    if not user_id:
        # Pre-accept close surfaces to the client as HTTP 403 during the handshake.
        # Log it so a 403 is attributable to *Flops-side* token resolution (vs an
        # upstream flowdoc-server rejection, which happens post-accept below).
        logging.getLogger(__name__).warning(
            "flowbase ws proxy: rejecting handshake — access_token did not resolve to a "
            "Flops user (has_token=%s). Use a Flops session token, not a flowdoc-native token.",
            bool(token),
        )
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return
    try:
        base_url = os.getenv("FLOWDOC_API_BASE_URL", "")
        try:
            from config import FLOWDOC_API_BASE_URL as _u
            base_url = _u or base_url
        except ImportError:
            pass
    except Exception:
        base_url = ""
    if not base_url:
        await websocket.close(code=1011, reason="FLOWDOC_API_BASE_URL not configured")
        return
    flowbase_ws_url = _get_flowbase_ws_url(base_url, table_id)
    # Forward the token in the upstream *query* too — flowdoc-server's _ws_auth_user_id
    # reads ?access_token= (this is exactly the direct :9993 path the user confirmed
    # works). Relying only on the Bearer header via extra_headers is fragile across
    # `websockets` versions (the kwarg has drifted extra_headers→additional_headers);
    # the query param is version-proof and mirrors the known-good connection.
    if token and token.strip():
        sep = "&" if "?" in flowbase_ws_url else "?"
        flowbase_ws_url = f"{flowbase_ws_url}{sep}access_token={quote(token.strip(), safe='')}"
    try:
        import websockets
    except ImportError:
        await websocket.close(code=1011, reason="websockets package required for FlowBase proxy")
        return

    # Belt-and-suspenders: also send the Bearer header (harmless if the query wins).
    extra_headers: Dict[str, str] = origin_headers()
    if token and token.strip():
        extra_headers["Authorization"] = f"Bearer {token.strip()}"

    await websocket.accept()

    async def run_proxy():
        remote = None
        try:
            remote = await websockets.connect(
                flowbase_ws_url,
                extra_headers=extra_headers if extra_headers else None,
            )
            closed = asyncio.Event()

            async def from_client():
                try:
                    while not closed.is_set():
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("type") == "websocket.receive":
                            if "bytes" in msg:
                                await remote.send(msg["bytes"])
                            elif "text" in msg:
                                await remote.send(msg["text"])
                except WebSocketDisconnect:
                    pass
                except Exception:
                    pass
                finally:
                    closed.set()
                    if remote and not remote.closed:
                        await remote.close()

            async def from_remote():
                try:
                    while not closed.is_set() and remote and not remote.closed:
                        try:
                            message = await asyncio.wait_for(remote.recv(), timeout=1.0)
                            if isinstance(message, bytes):
                                await websocket.send_bytes(message)
                            else:
                                await websocket.send_text(message)
                        except asyncio.TimeoutError:
                            continue
                except Exception:
                    pass
                finally:
                    closed.set()

            await asyncio.gather(from_client(), from_remote())
        except WebSocketDisconnect:
            pass
        except Exception as e:
            # Post-accept failure — most commonly the upstream flowdoc-server rejecting
            # the handshake (bad/foreign token → 403, or base not owned by user → 4401),
            # or FLOWDOC_API_BASE_URL / shared-Redis misconfig. Distinct from the
            # pre-accept 403 logged above.
            logging.getLogger(__name__).exception(
                "flowbase ws proxy error (upstream %s; check flowdoc-server /api/base/ws auth, "
                "FLOWDOC_API_BASE_URL, shared Redis): %s",
                flowbase_ws_url.split("?", 1)[0], e,
            )
        finally:
            if remote and not remote.closed:
                await remote.close()
            try:
                await websocket.close()
            except Exception:
                pass

    await run_proxy()
