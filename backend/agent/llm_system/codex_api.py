"""Authenticated, same-origin Codex connection management. No tokens in responses."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable, cast
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from subsystems.auth_system.current_user import get_current_user_id
from . import codex_oauth, codex_catalog
from .codex_tokens import CodexError


def _same_origin(request: Request, response: Response) -> None:
    # This application also accepts cookies. Its global CORS policy is permissive;
    # require BOTH an action header and a matching Origin, not just preflight.
    if request.headers.get("x-flops-codex-action") != "1":
        raise HTTPException(403, detail="codex_action_header_required")
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        # Existing nginx API proxy replaces Host with its internal upstream and
        # does not forward the external scheme. Never trust caller-supplied forwarded
        # headers: use the same public-base setting as product release URLs.
        public = urlsplit((os.environ.get("FLOPS_PUBLIC_BASE_URL") or "https://flops.xenotech.studio").rstrip("/"))
        if (parsed.scheme, parsed.netloc) != (public.scheme, public.netloc) or parsed.path or parsed.query or parsed.fragment:
            raise HTTPException(403, detail="cross_origin_rejected")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, detail="cross_origin_rejected")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


router = APIRouter(prefix="/api/user/codex", dependencies=[Depends(_same_origin)])


class DeviceSession(BaseModel):
    session_id: str = Field(min_length=32, max_length=128)


async def _call(fn: Callable[..., dict[str, Any]], *args: str) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(fn, *args)
    except CodexError as exc:
        raise HTTPException(exc.status, detail=exc.code) from None
    except Exception:
        # Redis/crypto/transport diagnostics must never echo a token or response body.
        raise HTTPException(503, detail="codex_service_unavailable") from None


@router.get("/status")
async def codex_status(user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.status, user_id)


@router.post("/browser/start")
async def codex_browser_start(user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.start_browser, user_id)


@router.post("/browser/complete")
async def codex_browser_complete(request: Request, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    # Do not let a Pydantic validation error echo the pasted code/state in `input`.
    raw = await request.body()
    try:
        if len(raw) > 20_000:
            raise ValueError("size")
        body: Any = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError("body")
        body = cast(dict[str, Any], body)
        session_id, callback_url = body.get("session_id"), body.get("callback_url")
        if not isinstance(session_id, str) or not 32 <= len(session_id) <= 128 or not session_id.isascii():
            raise ValueError("session")
        if not isinstance(callback_url, str) or not 1 <= len(callback_url) <= 16_384:
            raise ValueError("callback")
    except (ValueError, UnicodeError):
        raise HTTPException(400, detail="invalid_callback_url") from None
    return await _call(_complete_and_catalog, user_id, session_id, callback_url)


@router.post("/browser/cancel")
async def codex_browser_cancel(body: DeviceSession, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.cancel, user_id, body.session_id)


@router.post("/device/start")
async def codex_start(user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.start, user_id)


@router.post("/device/poll")
async def codex_poll(body: DeviceSession, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(_poll_and_catalog, user_id, body.session_id)


@router.post("/device/cancel")
async def codex_cancel(body: DeviceSession, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.cancel, user_id, body.session_id)


@router.post("/refresh")
async def codex_refresh(user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.refresh, user_id)


@router.post("/disconnect")
async def codex_disconnect(user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(codex_oauth.disconnect, user_id)


def _poll_and_catalog(user_id: str, session_id: str) -> dict[str, Any]:
    return _connected_catalog(user_id, codex_oauth.poll(user_id, session_id))


def _complete_and_catalog(user_id: str, session_id: str, callback_url: str) -> dict[str, Any]:
    return _connected_catalog(user_id, codex_oauth.complete_browser(user_id, session_id, callback_url))


def _connected_catalog(user_id: str, result: dict[str, Any]) -> dict[str, Any]:
    if result.get("connected") and cast(dict[str, Any], result.get("pending") or {}).get("state") == "completed" and not codex_catalog.cached_models(user_id):
        try:
            codex_catalog.refresh_models(user_id)
            # Catalog discovery must not change saved model/provider choices.
        except CodexError as exc:
            result["catalog_error"] = exc.code
    return {**result, **codex_oauth.status(user_id)}


def _refresh_catalog(user_id: str) -> dict[str, Any]:
    catalog = codex_catalog.refresh_models(user_id)
    return {**codex_oauth.status(user_id), "model_count": len(catalog["models"]), "models_at": catalog["queried_at"]}


@router.post("/refresh-models")
async def codex_refresh_models(user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    return await _call(_refresh_catalog, user_id)
