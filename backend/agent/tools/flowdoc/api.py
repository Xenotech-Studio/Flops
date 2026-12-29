"""
FlowDoc proxy routes.

POST/GET /api/flowdoc/doc/{doc_id}/snapshot
GET      /api/flowdoc/tree/item/{doc_id}
*        /api/flowdoc/tx/{tree_subpath:path}
*        /api/paper/{paper_subpath:path}
WS       /api/flowdoc/ws/{doc_id}
"""
import asyncio
import json
import logging
import os
from typing import Any, Optional, Dict, List, cast

import httpx
from infra.device_attribution import origin_headers
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from urllib.parse import urlencode, quote

from flops_agent.crypto import decrypt_with_transport_priv
from infra import redis_clients
from infra.transport_key import TRANSPORT_KEY
from subsystems.auth_system.current_user import get_current_user_id, ws_access_token
from agent.conversation_system.request_keys import unwrap_key
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from agent.tools.flowdoc.gate import (
    _get_flowdoc_config,  # pyright: ignore[reportPrivateUsage]
    _get_flowdoc_ws_url,  # pyright: ignore[reportPrivateUsage]
)
from agent.tools.flowdoc.client import (
    get_item as flowdoc_client_get_item,
    get_tree as flowdoc_client_get_tree,
)
from agent.tools.flowdoc.draft_area import (
    classify_draft_tree,
    doc_get_draft_area_handler,
    filter_proxy_tree_for_session,
    filter_proxy_tree_nodes,
    guard_proxy_attachment_urls,
    guard_proxy_item_access,
    guard_reserved_name_change,
    is_protected_proxy_meta_mutation,
    list_proxy_blocked_draft_ids,
    prepare_proxy_children_order_request,
)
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
    proxy_block = await guard_proxy_item_access(
        did, user_id=user_id, base_url=base_url, auth_header=auth_header, is_mutation=True
    )
    if proxy_block is not None:
        st, code, msg = proxy_block
        raise HTTPException(status_code=st, detail={"error_code": code, "message": msg})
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
    proxy_block = await guard_proxy_item_access(
        did, user_id=user_id, base_url=base_url, auth_header=auth_header, is_mutation=False
    )
    if proxy_block is not None:
        st, code, msg = proxy_block
        raise HTTPException(status_code=st, detail={"error_code": code, "message": msg})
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
    """当前登录用户查询（或按需创建）其名下指定对话的 FlowDoc「Flops草稿区」稳定入口。"""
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
    proxy_block = await guard_proxy_item_access(
        did, user_id=user_id, base_url=base_url, auth_header=auth_header, is_mutation=False
    )
    if proxy_block is not None:
        _, code, msg = proxy_block
        return {"success": False, "error_code": code, "error": msg, "id": did}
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

    # Flops 代理层草稿区安全护栏：屏蔽加密对话草稿 + 禁止删/移/改名系统容器 + 禁止命名劫持
    sub_parts = [p for p in sub.split("/") if p]
    co_response_strip_ids: set[str] = set()
    if sub == "items/batch-delete" and request.method == "POST":
        try:
            payload_bd = json.loads((body or b"").decode("utf-8"))
        except Exception:
            payload_bd = {}
        payload_bd_dict = cast(Dict[str, Any], payload_bd) if isinstance(payload_bd, dict) else {}
        raw_ids: Any = payload_bd_dict.get("item_ids")
        if isinstance(raw_ids, list):
            for tid in cast(List[Any], raw_ids):
                tid_s = str(tid or "").strip()
                if not tid_s:
                    continue
                pb = await guard_proxy_item_access(
                    tid_s, user_id=user_id, base_url=base_url, auth_header=auth_header, is_mutation=True
                )
                if pb is not None:
                    st, code, msg = pb
                    return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
    elif len(sub_parts) >= 2 and sub_parts[0] == "item":
        target_iid = sub_parts[1]
        is_mut = request.method != "GET"
        is_children_order_put = (
            request.method == "PUT" and len(sub_parts) == 3 and sub_parts[2] == "children-order"
        )
        prefetched_flat_co: Optional[List[Any]] = None
        if is_children_order_put:
            try:
                prefetched_flat_co = await flowdoc_client_get_tree(base_url, auth_header)
            except Exception as exc_co_tree:
                return JSONResponse(
                    {
                        "ok": False,
                        "error_code": "draft_auth_check_unavailable",
                        "error": f"无法校验目录排序权限与草稿容器状态: {exc_co_tree}",
                    },
                    status_code=503,
                )
        pb = await guard_proxy_item_access(
            target_iid,
            user_id=user_id,
            base_url=base_url,
            auth_header=auth_header,
            is_mutation=is_mut,
            flat_tree=prefetched_flat_co,
        )
        if pb is not None:
            st, code, msg = pb
            return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
        if is_children_order_put:
            try:
                co_raw = json.loads((body or b"").decode("utf-8"))
            except Exception:
                return JSONResponse(
                    {"ok": False, "error_code": "invalid_children_order", "error": "Invalid children-order payload"},
                    status_code=400,
                )
            if not isinstance(co_raw, dict):
                return JSONResponse(
                    {"ok": False, "error_code": "invalid_children_order", "error": "Invalid children-order payload"},
                    status_code=400,
                )
            co_dict = cast(Dict[str, Any], co_raw)
            co_ch_raw = co_dict.get("children")
            if not isinstance(co_ch_raw, list) or any(
                not isinstance(c, str) or not c.strip() for c in cast(List[Any], co_ch_raw)
            ):
                return JSONResponse(
                    {"ok": False, "error_code": "invalid_children_order", "error": "children must be a list of non-empty IDs"},
                    status_code=400,
                )
            co_children = [str(c).strip() for c in cast(List[Any], co_ch_raw)]
            if len(co_children) != len(set(co_children)):
                return JSONResponse(
                    {"ok": False, "error_code": "invalid_children_order", "error": "Reorder must not contain duplicate children"},
                    status_code=400,
                )
            co_scope = (request.query_params.get("scope") or "").strip().lower()
            kconv_tok_co: Any = None
            wire_hdr_co = (request.headers.get("X-Flops-K-Conv-Wire") or "").strip()
            if cid and wire_hdr_co:
                try:
                    kc_bytes_co = unwrap_key(
                        wire_hdr_co,
                        label="K_conv",
                        decrypt=lambda ct: decrypt_with_transport_priv(TRANSPORT_KEY, ct),
                    )
                    kconv_tok_co = set_active_kconv(kc_bytes_co)
                except Exception as exc_kw_co:
                    logging.getLogger(__name__).warning(
                        "flowdoc children-order proxy X-Flops-K-Conv-Wire unwrap failed: %s",
                        exc_kw_co,
                    )
            try:
                merged_children, co_response_strip_ids = prepare_proxy_children_order_request(
                    prefetched_flat_co or [],
                    target_item_id=target_iid,
                    requested_children=co_children,
                    user_id=user_id,
                    current_conversation_id=cid,
                    tree_scope=co_scope,
                )
            except Exception as exc_co_prep:
                logging.getLogger(__name__).warning(
                    "flowdoc children-order proxy prepare failed (fail-closed): %s", exc_co_prep
                )
                return JSONResponse(
                    {
                        "ok": False,
                        "error_code": "draft_auth_check_unavailable",
                        "error": "无法核验隐藏草稿容器状态，已拒绝目录排序。",
                    },
                    status_code=503,
                )
            finally:
                clear_active_kconv(kconv_tok_co)
            if merged_children != co_children:
                co_out_dict = dict(co_dict)
                co_out_dict["children"] = merged_children
                body = json.dumps(co_out_dict, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
        if request.method == "PUT" and len(sub_parts) == 2 and body:
            try:
                put_data = json.loads(body.decode("utf-8"))
            except Exception:
                put_data = {}
            if isinstance(put_data, dict):
                put_dict = cast(Dict[str, Any], put_data)
                # 拒绝经代理篡改草稿系统元信息（systemRole / sessionId）或公开分享草稿（publicShare）
                if isinstance(put_dict.get("meta"), dict):
                    try:
                        flat_meta = await flowdoc_client_get_tree(base_url, auth_header)
                    except Exception as exc_tm:
                        return JSONResponse(
                            {"ok": False, "error_code": "draft_auth_check_unavailable", "error": f"无法校验元信息写入权限: {exc_tm}"},
                            status_code=503,
                        )
                    idx_meta = classify_draft_tree(flat_meta)
                    meta_err = is_protected_proxy_meta_mutation(
                        cast(Dict[str, Any], put_dict["meta"]),
                        is_draft_or_container=idx_meta.is_in_any_draft_area(target_iid),
                    )
                    if meta_err is not None:
                        return JSONResponse(
                            {"ok": False, "error_code": "draft_meta_protected", "error": meta_err},
                            status_code=403,
                        )
                has_parent_key = "parentId" in put_dict
                raw_put_parent = put_dict.get("parentId")
                if raw_put_parent not in (None, ""):
                    pb_dst = await guard_proxy_item_access(
                        str(raw_put_parent or ""),
                        user_id=user_id,
                        base_url=base_url,
                        auth_header=auth_header,
                        is_mutation=True,
                        allow_session_container_as_parent=True,
                    )
                    if pb_dst is not None:
                        st, code, msg = pb_dst
                        return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
                if isinstance(put_dict.get("name"), str):
                    # 若显式传了 parentId="" / None，flowdoc-server 会把节点移到用户根下，须按空父目录检查保留名
                    eff_pid: Optional[str] = (
                        ("" if raw_put_parent in (None, "") else str(raw_put_parent).strip())
                        if has_parent_key
                        else None
                    )
                    name_err = await guard_reserved_name_change(
                        str(put_dict["name"]),
                        parent_id=eff_pid,
                        item_id=None if has_parent_key else target_iid,
                        base_url=base_url,
                        auth_header=auth_header,
                    )
                    if name_err is not None:
                        return JSONResponse(
                            {"ok": False, "error_code": name_err.get("error_code"), "error": name_err.get("error")},
                            status_code=403,
                        )
                elif has_parent_key:
                    # 防止把既有名字为 tmp / session-drafts-* 的目录仅通过改 parentId（含 ""/None 移至根下）劫持；
                    # 上游 get_item 异常必须 503 fail-closed，禁止静默放行
                    try:
                        existing_item = await flowdoc_client_get_item(base_url, auth_header, target_iid)
                    except Exception as exc_gi:
                        return JSONResponse(
                            {"ok": False, "error_code": "draft_auth_check_unavailable", "error": f"无法核实被移动节点属性: {exc_gi}"},
                            status_code=503,
                        )
                    if str(existing_item.get("type") or "") == "folder":
                        eff_pid_mv = "" if raw_put_parent in (None, "") else str(raw_put_parent).strip()
                        name_err = await guard_reserved_name_change(
                            str(existing_item.get("name") or ""),
                            parent_id=eff_pid_mv,
                            item_id=None,
                            base_url=base_url,
                            auth_header=auth_header,
                        )
                        if name_err is not None:
                            return JSONResponse(
                                {"ok": False, "error_code": name_err.get("error_code"), "error": name_err.get("error")},
                                status_code=403,
                            )
    elif sub == "item" and request.method == "POST" and body:
        try:
            post_data = json.loads(body.decode("utf-8"))
        except Exception:
            post_data = {}
        if isinstance(post_data, dict):
            post_dict = cast(Dict[str, Any], post_data)
            if isinstance(post_dict.get("meta"), dict):
                meta_err_post = is_protected_proxy_meta_mutation(
                    cast(Dict[str, Any], post_dict["meta"]),
                    is_draft_or_container=False,
                )
                if meta_err_post is not None:
                    return JSONResponse(
                        {"ok": False, "error_code": "draft_meta_protected", "error": meta_err_post},
                        status_code=403,
                    )
            if post_dict.get("parentId") not in (None, ""):
                pb_parent = await guard_proxy_item_access(
                    str(post_dict.get("parentId") or ""),
                    user_id=user_id,
                    base_url=base_url,
                    auth_header=auth_header,
                    is_mutation=True,
                    allow_session_container_as_parent=True,
                )
                if pb_parent is not None:
                    st, code, msg = pb_parent
                    return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
            if str(post_dict.get("type") or "") == "folder" and isinstance(post_dict.get("name"), str):
                name_err = await guard_reserved_name_change(
                    str(post_dict["name"]),
                    parent_id=str(post_dict.get("parentId") or "") or None,
                    base_url=base_url,
                    auth_header=auth_header,
                )
                if name_err is not None:
                    return JSONResponse(
                        {"ok": False, "error_code": name_err.get("error_code"), "error": name_err.get("error")},
                        status_code=403,
                    )

    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        if sub == "tree" and request.method == "GET" and r.status_code == 200:
            try:
                tree_payload = r.json()
                if not isinstance(tree_payload, dict):
                    raise ValueError("unexpected tree response payload")
                tp = cast(Dict[str, Any], tree_payload)
                if tp.get("ok") and isinstance(tp.get("tree"), list):
                    raw_tree = cast(List[Any], tp["tree"])
                    tree_scope = (request.query_params.get("scope") or "").strip().lower()
                    if cid or tree_scope == "session":
                        # 聊天内文档侧栏/选择器（Perspective A）：按当前对话授权服务端过滤草稿区；
                        # 若显式带 scope=session 但 conversation_id 为空（如新建未落库对话），严格隐藏全部草稿不回退全量；
                        # 若客户端在请求头携带当前对话 K_conv wire，则瞬时解包供跨加密对话授权校验。
                        kconv_tok: Any = None
                        wire_hdr = (request.headers.get("X-Flops-K-Conv-Wire") or "").strip()
                        if cid and wire_hdr:
                            try:
                                kc_bytes = unwrap_key(
                                    wire_hdr,
                                    label="K_conv",
                                    decrypt=lambda ct: decrypt_with_transport_priv(TRANSPORT_KEY, ct),
                                )
                                kconv_tok = set_active_kconv(kc_bytes)
                            except Exception as exc_kw:
                                logging.getLogger(__name__).warning(
                                    "flowdoc tree proxy X-Flops-K-Conv-Wire unwrap failed: %s",
                                    exc_kw,
                                )
                        try:
                            tp["tree"] = filter_proxy_tree_for_session(
                                raw_tree,
                                user_id=user_id,
                                current_conversation_id=cid,
                            )
                        finally:
                            clear_active_kconv(kconv_tok)
                    else:
                        # Docs 全量模式（Perspective B）：不按聊天授权筛选，返回用户全部草稿并附加分组元信息。
                        tp["tree"] = filter_proxy_tree_nodes(
                            raw_tree,
                            user_id=user_id,
                            annotate_draft_sections=True,
                        )
                    return JSONResponse(content=tp, status_code=200)
                return JSONResponse(content=tp, status_code=200)
            except Exception as exc_tf:
                logging.getLogger(__name__).warning("flowdoc tree proxy filter failed (fail-closed): %s", exc_tf)
                return JSONResponse(
                    {"ok": False, "error_code": "draft_auth_check_unavailable", "error": "无法过滤草稿节点，已拒绝返回原始目录树。"},
                    status_code=503,
                )
        if co_response_strip_ids and r.status_code == 200:
            try:
                co_resp_payload = r.json()
                if not isinstance(co_resp_payload, dict):
                    raise ValueError("unexpected children-order response payload")
                co_rp = cast(Dict[str, Any], co_resp_payload)
                co_item = co_rp.get("item")
                if isinstance(co_item, dict):
                    co_item_copy = dict(cast(Dict[str, Any], co_item))
                    raw_res_ch = co_item_copy.get("children")
                    if isinstance(raw_res_ch, list):
                        co_item_copy["children"] = [
                            c for c in cast(List[Any], raw_res_ch)
                            if str(c).strip() not in co_response_strip_ids
                        ]
                    co_rp["item"] = co_item_copy
                return JSONResponse(content=co_rp, status_code=200)
            except Exception as exc_co_resp:
                logging.getLogger(__name__).warning(
                    "flowdoc children-order proxy response filter failed (fail-closed): %s", exc_co_resp
                )
                return JSONResponse(
                    {
                        "ok": False,
                        "error_code": "draft_auth_check_unavailable",
                        "error": "无法过滤隐藏草稿目录响应，已拒绝返回原始结果。",
                    },
                    status_code=503,
                )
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
    paper_ids: List[str] = []
    paper_urls: List[str] = []
    for k in ("item_id", "doc_id"):
        qv = (request.query_params.get(k) or "").strip()
        if qv:
            paper_ids.append(qv)
    for uk in ("pdf_url", "source_pdf_url", "url"):
        quv = (request.query_params.get(uk) or "").strip()
        if quv:
            paper_urls.append(quv)
    if body:
        try:
            pb_json = json.loads(body.decode("utf-8"))
            if isinstance(pb_json, dict):
                pbd = cast(Dict[str, Any], pb_json)
                for k in ("item_id", "doc_id"):
                    bv = str(pbd.get(k) or "").strip()
                    if bv and bv not in paper_ids:
                        paper_ids.append(bv)
                for uk in ("pdf_url", "source_pdf_url", "url"):
                    buv = str(pbd.get(uk) or "").strip()
                    if buv and buv not in paper_urls:
                        paper_urls.append(buv)
        except Exception:
            pass
    for pid_check in paper_ids:
        pb = await guard_proxy_item_access(
            pid_check,
            user_id=user_id,
            base_url=base_url,
            auth_header=auth_header,
            is_mutation=request.method != "GET",
        )
        if pb is not None:
            st, code, msg = pb
            return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
    if paper_urls:
        pb_url = await guard_proxy_attachment_urls(
            paper_urls,
            user_id=user_id,
            base_url=base_url,
            auth_header=auth_header,
        )
        if pb_url is not None:
            st, code, msg = pb_url
            return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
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
    ws_auth_header = f"Bearer {token.strip()}" if (token and token.strip()) else ""
    if ws_auth_header:
        ws_block = await guard_proxy_item_access(
            doc_id, user_id=user_id, base_url=base_url, auth_header=ws_auth_header, is_mutation=False
        )
        if ws_block is not None:
            await websocket.close(code=4403, reason=ws_block[1])
            return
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
    feishu_parts = [p for p in sub.split("/") if p]
    feishu_doc_id = (request.query_params.get("doc_id") or "").strip()
    # flowdoc-server 真实飞书同步路由：/sync/{flowdoc_doc_id}/targets|wiki-parents|push-all、
    # /sync/overview、/sync/targets-summary、/sync/targets/{target_id}[/push|/pull]
    if not feishu_doc_id and len(feishu_parts) >= 2 and feishu_parts[0] == "sync":
        seg1 = feishu_parts[1]
        if seg1 not in ("overview", "targets-summary", "targets"):
            feishu_doc_id = seg1
    if feishu_doc_id:
        pb = await guard_proxy_item_access(
            feishu_doc_id,
            user_id=user_id,
            base_url=base_url,
            auth_header=auth_header,
            is_mutation=request.method != "GET",
        )
        if pb is not None:
            st, code, msg = pb
            return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)

    # /sync/targets/{target_id}[/push|/pull]：反查是否属于加密/异常草稿文档，无法核实时 503 fail-closed
    if len(feishu_parts) >= 3 and feishu_parts[0] == "sync" and feishu_parts[1] == "targets":
        target_id_check = feishu_parts[2].strip()
        try:
            flat_fs = await flowdoc_client_get_tree(base_url, auth_header)
        except Exception as exc_fs:
            return JSONResponse(
                {"ok": False, "error_code": "draft_auth_check_unavailable", "error": f"无法校验飞书同步目标归属: {exc_fs}"},
                status_code=503,
            )
        blocked_nodes_fs, _ = list_proxy_blocked_draft_ids(flat_fs, user_id=user_id)
        if blocked_nodes_fs:
            try:
                async with httpx.AsyncClient(timeout=30.0, trust_env=False, headers=origin_headers()) as chk_client:
                    for b_doc_id in blocked_nodes_fs:
                        tr = await chk_client.get(
                            f"{base_url.rstrip('/')}/api/feishu/sync/{b_doc_id}/targets",
                            headers={"Authorization": auth_header},
                        )
                        if tr.status_code == 200:
                            t_data: Any = tr.json()
                            t_list: List[Any] = (
                                cast(List[Any], cast(Dict[str, Any], t_data).get("targets"))
                                if isinstance(t_data, dict) and isinstance(cast(Dict[str, Any], t_data).get("targets"), list)
                                else (cast(List[Any], t_data) if isinstance(t_data, list) else [])
                            )
                            for t_item in t_list:
                                if isinstance(t_item, dict):
                                    t_dict = cast(Dict[str, Any], t_item)
                                    # flowdoc-server _public_target 真实主键字段为 target_id（兼容历史 id）
                                    tid_val = str(t_dict.get("target_id") or t_dict.get("id") or "").strip()
                                    if tid_val == target_id_check:
                                        return JSONResponse(
                                            {"ok": False, "error_code": "draft_access_denied", "error": "禁止经代理操作归属异常的受保护草稿飞书同步目标。"},
                                            status_code=403,
                                        )
                        elif tr.status_code != 404:
                            raise RuntimeError(f"upstream targets check HTTP {tr.status_code}")
            except Exception as exc_chk:
                return JSONResponse(
                    {"ok": False, "error_code": "draft_auth_check_unavailable", "error": f"无法核实飞书同步目标归属: {exc_chk}"},
                    status_code=503,
                )

    # push/push-all 含视频压缩上传，最长 10 分钟
    is_push = sub.endswith("/push") or sub.endswith("/push-all")
    timeout = 600.0 if is_push else 90.0
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        if request.method == "GET" and r.status_code == 200 and sub in ("sync/overview", "sync/targets-summary"):
            try:
                flat_f2 = await flowdoc_client_get_tree(base_url, auth_header)
                blocked_nodes_f2, _ = list_proxy_blocked_draft_ids(flat_f2, user_id=user_id)
                payload_f2 = r.json()
                if not isinstance(payload_f2, dict):
                    raise ValueError("unexpected feishu sync payload")
                pd_f2 = cast(Dict[str, Any], payload_f2)
                if sub == "sync/overview" and isinstance(pd_f2.get("docs"), list):
                    pd_f2["docs"] = [
                        d for d in cast(List[Any], pd_f2["docs"])
                        if not (
                            isinstance(d, dict)
                            and str(cast(Dict[str, Any], d).get("doc_id") or cast(Dict[str, Any], d).get("flowdoc_doc_id") or "").strip() in blocked_nodes_f2
                        )
                    ]
                elif sub == "sync/targets-summary" and isinstance(pd_f2.get("summaries"), dict):
                    pd_f2["summaries"] = {
                        k: v for k, v in cast(Dict[str, Any], pd_f2["summaries"]).items()
                        if str(k).strip() not in blocked_nodes_f2
                    }
                return JSONResponse(content=pd_f2, status_code=200)
            except Exception as exc_f2:
                logging.getLogger(__name__).warning("flowdoc feishu proxy filter failed (fail-closed): %s", exc_f2)
                return JSONResponse(
                    {"ok": False, "error_code": "draft_auth_check_unavailable", "error": "无法过滤加密草稿同步记录，已拒绝返回。"},
                    status_code=503,
                )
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
    base_parts = [p for p in sub.split("/") if p]
    if len(base_parts) >= 2 and base_parts[0] == "bases":
        pb = await guard_proxy_item_access(
            base_parts[1],
            user_id=user_id,
            base_url=base_url,
            auth_header=auth_header,
            is_mutation=request.method != "GET",
        )
        if pb is not None:
            st, code, msg = pb
            return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
    elif sub == "catalog":
        q_bid = (request.query_params.get("base_id") or "").strip()
        if q_bid:
            pb_cat = await guard_proxy_item_access(
                q_bid,
                user_id=user_id,
                base_url=base_url,
                auth_header=auth_header,
                is_mutation=False,
            )
            if pb_cat is not None:
                st, code, msg = pb_cat
                return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
    elif sub == "bases" and request.method == "POST" and body:
        try:
            b_json = json.loads(body.decode("utf-8"))
        except Exception:
            b_json = {}
        if isinstance(b_json, dict):
            b_dict = cast(Dict[str, Any], b_json)
            if b_dict.get("parent_id") not in (None, ""):
                pb = await guard_proxy_item_access(
                    str(b_dict.get("parent_id") or ""),
                    user_id=user_id,
                    base_url=base_url,
                    auth_header=auth_header,
                    is_mutation=True,
                    allow_session_container_as_parent=True,
                )
                if pb is not None:
                    st, code, msg = pb
                    return JSONResponse({"ok": False, "error_code": code, "error": msg}, status_code=st)
    try:
        async with httpx.AsyncClient(timeout=90.0, trust_env=False, headers=origin_headers()) as client:
            r = await client.request(request.method, upstream, headers=headers, content=body)
        if request.method == "GET" and r.status_code == 200 and (
            sub in ("bases", "catalog")
            or (len(base_parts) == 3 and base_parts[0] == "apps" and base_parts[2] == "base")
        ):
            try:
                flat_fb = await flowdoc_client_get_tree(base_url, auth_header)
                blocked_nodes_fb, blocked_bases_fb = list_proxy_blocked_draft_ids(flat_fb, user_id=user_id)
                blocked_all_fb = blocked_nodes_fb | blocked_bases_fb
                fb_payload = r.json()
                if not isinstance(fb_payload, dict):
                    raise ValueError("unexpected flowbase response")
                fb_dict = cast(Dict[str, Any], fb_payload)
                if sub == "bases" and isinstance(fb_dict.get("bases"), list):
                    fb_dict["bases"] = [
                        b for b in cast(List[Any], fb_dict["bases"])
                        if not (
                            isinstance(b, dict)
                            and (
                                str(cast(Dict[str, Any], b).get("id") or "").strip() in blocked_all_fb
                                or str(cast(Dict[str, Any], b).get("flowdoc_item_id") or "").strip() in blocked_all_fb
                            )
                        )
                    ]
                    return JSONResponse(content=fb_dict, status_code=200)
                if sub == "catalog" and isinstance(fb_dict.get("catalog"), list):
                    fb_dict["catalog"] = [
                        c for c in cast(List[Any], fb_dict["catalog"])
                        if not (
                            isinstance(c, dict)
                            and str(cast(Dict[str, Any], c).get("base_id") or "").strip() in blocked_all_fb
                        )
                    ]
                    return JSONResponse(content=fb_dict, status_code=200)
                if len(base_parts) == 3 and base_parts[0] == "apps" and base_parts[2] == "base":
                    ret_bid = str(fb_dict.get("base_id") or "").strip()
                    if ret_bid and ret_bid in blocked_all_fb:
                        return JSONResponse(
                            {"ok": False, "error_code": "draft_access_denied", "error": "禁止经代理访问归属异常的受保护草稿 FlowBase。"},
                            status_code=403,
                        )
                    return JSONResponse(content=fb_dict, status_code=200)
            except Exception as exc_fb:
                logging.getLogger(__name__).warning("flowdoc base proxy filter failed (fail-closed): %s", exc_fb)
                return JSONResponse(
                    {"ok": False, "error_code": "draft_auth_check_unavailable", "error": "无法过滤加密草稿 FlowBase，已拒绝返回。"},
                    status_code=503,
                )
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
    ws_auth_hdr = f"Bearer {token.strip()}" if (token and token.strip()) else ""
    if ws_auth_hdr:
        try:
            flat_wsb = await flowdoc_client_get_tree(base_url, ws_auth_hdr)
        except Exception:
            await websocket.close(code=4503, reason="draft_auth_check_unavailable")
            return
        wsb_block = await guard_proxy_item_access(
            table_id,
            user_id=user_id,
            base_url=base_url,
            auth_header=ws_auth_hdr,
            is_mutation=False,
            flat_tree=flat_wsb,
        )
        if wsb_block is not None:
            await websocket.close(code=4403 if wsb_block[0] == 403 else 4503, reason=wsb_block[1])
            return
        # 若该用户存在加密/异常草稿 FlowBase，则再核对 table_id 是否属于其中任一被屏蔽 Base
        _, blocked_bases_ws = list_proxy_blocked_draft_ids(flat_wsb, user_id=user_id)
        if blocked_bases_ws:
            idx_wsb = classify_draft_tree(flat_wsb)
            # 仅对真实的 FlowBase base_id 查 tables，避免重复查 node id
            canon_blocked_bases = sorted(
                {
                    bid
                    for bid, nid in idx_wsb.flowbase_node_by_base_id.items()
                    if bid in blocked_bases_ws and bid != nid
                }
                or blocked_bases_ws
            )
            try:
                async with httpx.AsyncClient(timeout=20.0, trust_env=False, headers=origin_headers()) as chk_client:
                    for b_id in canon_blocked_bases:
                        tr = await chk_client.get(
                            f"{base_url.rstrip('/')}/api/base/bases/{b_id}/tables",
                            headers={"Authorization": ws_auth_hdr},
                        )
                        if tr.status_code == 200:
                            tdata: Any = tr.json()
                            tlist: Any = cast(Dict[str, Any], tdata).get("tables") if isinstance(tdata, dict) else []
                            if isinstance(tlist, list):
                                for tb in cast(List[Any], tlist):
                                    if isinstance(tb, dict) and str(cast(Dict[str, Any], tb).get("id") or "").strip() == str(table_id).strip():
                                        await websocket.close(code=4403, reason="draft_access_denied")
                                        return
                        elif tr.status_code != 404:
                            raise RuntimeError(f"upstream base tables check HTTP {tr.status_code}")
            except Exception:
                await websocket.close(code=4503, reason="draft_auth_check_unavailable")
                return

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
