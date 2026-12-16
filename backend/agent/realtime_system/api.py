"""HTTP and WebSocket endpoints for realtime voice/multimodal calls attached to
existing Flops conversations.

Routes
------
- ``GET  /api/conversations/{conversation_id}/realtime/status``
- ``POST /api/conversations/{conversation_id}/realtime/calls/{call_id}/end``
- ``WS   /api/ws/realtime/{conversation_id}``
"""
from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from fastapi.responses import JSONResponse

from agent.realtime_system.manager import RealtimeCallError, realtime_call_manager
from agent.realtime_system.protocol import serialize_call_summary
from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id, ws_access_token
from subsystems.user_system import get_user_id_from_token

router = APIRouter()

_CONV_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _validate_conversation_id(conversation_id: str) -> str:
    cid = (conversation_id or "").strip()
    if not _CONV_ID_RE.match(cid):
        raise HTTPException(status_code=400, detail="Invalid conversation_id format")
    return cid


def _extract_ws_token_and_source(websocket: WebSocket) -> Tuple[Optional[str], bool]:
    """Return ``(token, authenticated_via_cookie)``.

    Checks ``Authorization: Bearer`` header first, then ``?access_token=`` query param,
    and finally HttpOnly SSO cookie ``estore_access_token`` (matching ``ws_access_token``).
    """
    auth_hdr = (websocket.headers.get("authorization") or "").strip()
    if auth_hdr.startswith("Bearer ") and auth_hdr[7:].strip():
        return auth_hdr[7:].strip(), False

    try:
        qs = (websocket.scope.get("query_string") or b"").decode("utf-8")
    except Exception:
        qs = ""
    for part in qs.split("&"):
        if part.startswith("access_token="):
            q_val = unquote(part.split("=", 1)[1]).strip()
            if q_val and q_val not in ("null", "undefined"):
                return q_val, False
            break

    tok = ws_access_token(websocket)
    if tok:
        return tok, True
    return None, False


def _configured_trusted_origins() -> List[str]:
    """Read optional trusted Origin patterns from env ``FLOPS_REALTIME_ALLOWED_ORIGINS``
    (comma-separated exact origins like ``https://app.example.com`` or wildcard host
    suffixes like ``*.example.com``) plus ``SSO_COOKIE_DOMAIN`` if configured."""
    entries: List[str] = []
    raw_env = (os.getenv("FLOPS_REALTIME_ALLOWED_ORIGINS") or "").strip()
    if raw_env:
        for item in raw_env.split(","):
            s = item.strip().lower()
            if s:
                entries.append(s)
    try:
        import config as _cfg  # type: ignore[import-not-found]
        sso_dom = str(getattr(_cfg, "SSO_COOKIE_DOMAIN", "") or "").strip().lower()
        if sso_dom:
            dom = sso_dom.lstrip(".")
            if dom:
                entries.append(f"*.{dom}")
                entries.append(dom)
    except Exception:
        pass
    return entries


_LOCAL_DEV_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


def _cookie_ws_origin_allowed(websocket: WebSocket) -> bool:
    """Protect cookie-authenticated browser WebSockets from cross-site WebSocket
    hijacking (CSWSH) while still permitting legitimate same-host and configured
    cross-subdomain SSO origins.

    Wildcard/domain patterns (e.g. ``*.example.com`` or ``SSO_COOKIE_DOMAIN``)
    strictly require ``https://`` (except local dev loopback hosts) so plaintext
    ``http://`` origins cannot downgrade Cookie-authenticated WebSocket security.
    """
    origin = (websocket.headers.get("origin") or "").strip()
    if not origin:
        return True
    parsed = urlparse(origin)
    origin_scheme = (parsed.scheme or "").lower()
    if origin_scheme not in ("http", "https") or not parsed.netloc:
        return False

    origin_full = f"{origin_scheme}://{parsed.netloc.lower()}"
    origin_host = (parsed.hostname or "").lower()
    is_local_origin = origin_host in _LOCAL_DEV_HOSTS

    ws_scheme = str(getattr(getattr(websocket, "url", None), "scheme", "") or "").lower()
    xfp = (websocket.headers.get("x-forwarded-proto") or "").strip().lower().split(",")[0].strip()
    req_is_tls = ws_scheme == "wss" or xfp == "https"

    req_host_header = (websocket.headers.get("host") or "").strip().lower()
    if req_host_header and parsed.netloc.lower() == req_host_header:
        if req_is_tls and not is_local_origin and origin_scheme != "https":
            return False
        return True

    for pattern in _configured_trusted_origins():
        if "://" in pattern:
            if pattern == origin_full:
                return True
            continue
        # Wildcard or bare-hostname pattern: enforce https unless loopback local dev
        if origin_scheme != "https" and not is_local_origin:
            continue
        if pattern.startswith("*."):
            suffix = pattern[1:]  # ".example.com"
            if origin_host and (origin_host.endswith(suffix) or origin_host == suffix.lstrip(".")):
                return True
        elif origin_host and origin_host == pattern:
            return True
    return False


@router.get("/api/conversations/{conversation_id}/realtime/status")
async def get_realtime_status(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    cid = _validate_conversation_id(conversation_id)
    try:
        data: Dict[str, Any] = await realtime_call_manager.get_status(user_id, cid)
    except RealtimeCallError as exc:
        raise HTTPException(
            status_code=exc.http_status,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return JSONResponse(content=data, headers={"Cache-Control": "no-store"})


@router.post("/api/conversations/{conversation_id}/realtime/calls/{call_id}/end")
async def end_realtime_call(
    conversation_id: str,
    call_id: str,
    user_id: str = Depends(get_current_user_id),
) -> JSONResponse:
    cid = _validate_conversation_id(conversation_id)
    if not _CONV_ID_RE.match((call_id or "").strip()):
        raise HTTPException(status_code=400, detail="Invalid call_id format")
    try:
        end_res = await realtime_call_manager.end_call_by_id(
            user_id=user_id,
            conversation_id=cid,
            call_id=call_id.strip(),
            reason="call_ended",
        )
    except RealtimeCallError as exc:
        raise HTTPException(
            status_code=exc.http_status,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    if end_res.still_stopping:
        return JSONResponse(
            status_code=202,
            content={
                "ok": False,
                "stopped": False,
                "still_stopping": True,
                "message": "Stop signal sent to remote worker; call has not released its lock yet.",
                **serialize_call_summary(end_res.summary),
            },
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        content={
            "ok": True,
            "stopped": True,
            "still_stopping": False,
            **serialize_call_summary(end_res.summary),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.websocket("/api/ws/realtime/{conversation_id}")
async def realtime_call_ws(websocket: WebSocket, conversation_id: str) -> None:
    cid = (conversation_id or "").strip()
    if not _CONV_ID_RE.match(cid):
        await websocket.close(code=4400, reason="invalid_conversation_id")
        return

    token, via_cookie = _extract_ws_token_and_source(websocket)
    if not token:
        await websocket.close(code=4401, reason="unauthorized")
        return

    if via_cookie and not _cookie_ws_origin_allowed(websocket):
        await websocket.close(code=1008, reason="origin_not_allowed")
        return

    r = redis_clients.redis_client_user
    if r is None:
        await websocket.close(code=1011, reason="redis_unavailable")
        return

    user_id = await asyncio.to_thread(get_user_id_from_token, token, r)  # pyright: ignore[reportArgumentType]
    if not user_id:
        await websocket.close(code=4401, reason="invalid_token")
        return

    client_ip = websocket.client.host if websocket.client is not None else None
    auth_header = f"Bearer {token}"
    await realtime_call_manager.run_websocket_call(
        websocket,
        user_id=user_id,
        conversation_id=cid,
        authorization=auth_header,
        client_ip=client_ip,
    )


__all__ = ["router"]
