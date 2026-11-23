"""HTTP API for cobrowser online Auto proxy preference schemes.

All endpoints require user authentication (``Depends(get_current_user_id)``).
Share tokens are accepted ONLY in JSON POST/PUT request bodies — never in URL query strings.
Device attribution reuses ``infra.device_attribution.current_origin_device_id()``.
Realtime updates fan out via ``subsystems.inbox_system.emitters.cobrowser_proxy_preference_emitter``.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException

from infra.device_attribution import current_origin_device_id
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.inbox_system import emitters

from . import service
from .service import ProxyPreferenceError

router = APIRouter()


async def _emit_change(
    user_ids: List[str],
    *,
    reason: str,
    preference_id: Optional[str] = None,
    revision: Optional[int] = None,
    origin_device_id: str = "",
) -> None:
    emit = emitters.cobrowser_proxy_preference_emitter
    if emit is None:
        return
    payload: Dict[str, Any] = {
        "reason": reason,
        "preference_id": preference_id or "",
        "origin_device_id": origin_device_id,
    }
    if revision is not None:
        payload["revision"] = int(revision)
    for uid in user_ids:
        try:
            await emit(uid, payload)
        except Exception:
            pass


def _raise_http(exc: ProxyPreferenceError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get("/api/cobrowser/proxy-preferences")
async def get_proxy_preferences_state(
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    return await asyncio.to_thread(service.get_user_state, user_id)


@router.post("/api/cobrowser/proxy-preferences")
async def create_proxy_preference(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    try:
        pref = await asyncio.to_thread(
            service.create_user_preference, user_id, body or {}, device_id=device_id
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise  # unreachable
    await _emit_change(
        [user_id],
        reason="preference_created",
        preference_id=str(pref["id"]),
        revision=int(pref["revision"]),
        origin_device_id=device_id,
    )
    return {"ok": True, "preference": pref}


@router.post("/api/cobrowser/proxy-preferences/share/preview")
async def preview_shared_proxy_preference(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    payload = body or {}
    try:
        return await asyncio.to_thread(
            service.preview_shared_preference,
            user_id,
            preference_id=str(payload.get("preference_id") or ""),
            share_token=str(payload.get("share_token") or ""),
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise


@router.put("/api/cobrowser/proxy-preferences/active")
async def activate_proxy_preference(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    payload = body or {}
    raw_approved = payload.get("approved_addresses")
    approved_addresses: Optional[List[str]] = (
        [str(x) for x in cast(List[Any], raw_approved)] if isinstance(raw_approved, list) else None
    )
    try:
        active = await asyncio.to_thread(
            service.activate_preference,
            user_id,
            preference_id=str(payload.get("preference_id") or ""),
            share_token=str(payload.get("share_token") or ""),
            approved_addresses=approved_addresses,
            device_id=device_id,
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    await _emit_change(
        [user_id],
        reason="activation_changed",
        preference_id=str(active.get("preference_id") or ""),
        origin_device_id=device_id,
    )
    return {"ok": True, "active": active}


@router.post("/api/cobrowser/proxy-preferences/active/approve")
async def approve_active_proxy_addresses(
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    payload = body or {}
    raw_approved = payload.get("approved_addresses")
    if not isinstance(raw_approved, list):
        raise HTTPException(status_code=422, detail="approved_addresses list is required")
    approved_addresses = [str(x) for x in cast(List[Any], raw_approved)]
    try:
        active = await asyncio.to_thread(
            service.approve_active_addresses,
            user_id,
            approved_addresses=approved_addresses,
            device_id=device_id,
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    await _emit_change(
        [user_id],
        reason="addresses_approved",
        preference_id=str(active.get("preference_id") or ""),
        origin_device_id=device_id,
    )
    return {"ok": True, "active": active}


@router.delete("/api/cobrowser/proxy-preferences/active")
async def deactivate_proxy_preference(
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    active = await asyncio.to_thread(service.deactivate_preference, user_id, device_id=device_id)
    await _emit_change(
        [user_id],
        reason="activation_cleared",
        preference_id="",
        origin_device_id=device_id,
    )
    return {"ok": True, "active": active}


@router.post("/api/cobrowser/proxy-preferences/auto-initialize")
async def auto_initialize_proxy_preference(
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Account-level idempotent first-time Auto selection (pick first owned or create empty direct scheme)."""
    device_id = current_origin_device_id()
    state, activated_id, created_new = await asyncio.to_thread(
        service.auto_initialize_preference, user_id, device_id=device_id
    )
    if activated_id is not None:
        await _emit_change(
            [user_id],
            reason="auto_initialized",
            preference_id=activated_id,
            origin_device_id=device_id,
        )
    return {**state, "initialized_now": activated_id is not None, "created": created_new}


@router.get("/api/cobrowser/proxy-preferences/{preference_id}")
async def get_proxy_preference(
    preference_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    try:
        pref = await asyncio.to_thread(service.get_owned_preference, user_id, preference_id)
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    return {"ok": True, "preference": pref}


@router.put("/api/cobrowser/proxy-preferences/{preference_id}")
async def update_proxy_preference(
    preference_id: str,
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    try:
        pref, recipients = await asyncio.to_thread(
            service.update_user_preference, user_id, preference_id, body or {}, device_id=device_id
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    await _emit_change(
        recipients,
        reason="preference_updated",
        preference_id=str(pref["id"]),
        revision=int(pref["revision"]),
        origin_device_id=device_id,
    )
    return {"ok": True, "preference": pref}


@router.delete("/api/cobrowser/proxy-preferences/{preference_id}")
async def delete_proxy_preference(
    preference_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    try:
        recipients = await asyncio.to_thread(service.delete_user_preference, user_id, preference_id)
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    await _emit_change(
        recipients,
        reason="preference_deleted",
        preference_id=preference_id,
        origin_device_id=device_id,
    )
    return {"ok": True, "deleted": True}


@router.get("/api/cobrowser/proxy-preferences/{preference_id}/tokens")
async def list_proxy_preference_tokens(
    preference_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    try:
        tokens = await asyncio.to_thread(service.list_share_tokens, user_id, preference_id)
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    return {"ok": True, "tokens": tokens}


@router.post("/api/cobrowser/proxy-preferences/{preference_id}/tokens")
async def create_proxy_preference_token(
    preference_id: str,
    body: Optional[Dict[str, Any]] = None,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    payload = body or {}
    try:
        token_meta, share_token = await asyncio.to_thread(
            service.issue_share_token,
            user_id,
            preference_id,
            label=str(payload.get("label") or ""),
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    await _emit_change(
        [user_id],
        reason="token_created",
        preference_id=preference_id,
        origin_device_id=device_id,
    )
    return {"ok": True, "token": token_meta, "share_token": share_token}


@router.post("/api/cobrowser/proxy-preferences/{preference_id}/tokens/{token_id}/revoke")
@router.delete("/api/cobrowser/proxy-preferences/{preference_id}/tokens/{token_id}")
async def revoke_proxy_preference_token(
    preference_id: str,
    token_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    device_id = current_origin_device_id()
    try:
        token_meta, recipients = await asyncio.to_thread(
            service.revoke_share_token, user_id, preference_id, token_id
        )
    except ProxyPreferenceError as exc:
        _raise_http(exc)
        raise
    await _emit_change(
        recipients,
        reason="token_revoked",
        preference_id=preference_id,
        origin_device_id=device_id,
    )
    return {"ok": True, "token": token_meta}
