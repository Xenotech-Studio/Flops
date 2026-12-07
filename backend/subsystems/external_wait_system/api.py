"""HTTP API for external waits.

Two audiences, never mixed:
  * ``/api/cobrowser/waits/*`` — Flops-authenticated (the user's own client;
    the CoBrowser trusted bridge calls ``authorize`` only after the user
    confirmed one specific request on the card).
  * ``/api/external-waits/*`` — a website backend holding a single-wait claim
    code / bearer token. These routes never accept user credentials, never
    reveal a conversation id, and authenticate via their single-wait credentials.

Delivery into the conversation is injected by server.py (``set_hooks``): this
package (layer 2) only commits state + outbox and then asks the dispatcher to
publish the committed events.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Coroutine, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from subsystems.auth_system.current_user import get_current_user_id

from . import data, service
from .data import WaitError

router = APIRouter()
_log = logging.getLogger(__name__)

ConversationProbe = Callable[[str, str], Optional[bool]]
Dispatcher = Callable[..., Coroutine[Any, Any, None]]
HistoryChanged = Callable[[str, str], Coroutine[Any, Any, None]]
NotificationBindingProbe = Callable[[str, str], Optional[tuple[str, str, str]]]

_probe: Optional[ConversationProbe] = None
_notification_probe: Optional[data.NotificationProbe] = None
_notification_binding_probe: Optional[NotificationBindingProbe] = None
_dispatch: Optional[Dispatcher] = None
_history_changed: Optional[HistoryChanged] = None
_MAX_BODY_BYTES = 16 * 1024
_NOTIFICATION_FIELDS = frozenset((
    "notification", "notification_encrypted", "notification_ciphertext",
    "notification_agent_id", "notification_agent_ciphertext",
    "notification_completion_pubkey", "notification_completion_key_ciphertext",
    "notification_sealed",
))


def set_hooks(*, conversation_probe: ConversationProbe, dispatch: Dispatcher,
              notification_probe: Optional[data.NotificationProbe] = None,
              notification_binding_probe: Optional[NotificationBindingProbe] = None,
              history_changed: Optional[HistoryChanged] = None) -> None:
    """``conversation_probe(user, conv)`` → None if not the user's conversation,
    else whether its content (or its bound agent) is encrypted."""
    global _probe, _dispatch, _notification_probe, _notification_binding_probe, _history_changed
    _probe = conversation_probe
    _notification_probe = notification_probe
    _notification_binding_probe = notification_binding_probe
    _dispatch = dispatch
    _history_changed = history_changed


_WIRE_FIELDS = frozenset(("k_conv_wire", "k_agent_wire"))


def _pop_wire_keys(body: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Strip one-shot wire keys before touching SQLite, fingerprints, or outbox."""
    wires: Dict[str, Optional[str]] = {}
    for field in ("k_conv_wire", "k_agent_wire"):
        raw = body.pop(field, None)
        if raw is None or raw == "":
            wires[field] = None
        elif isinstance(raw, str) and len(raw) <= 4096:
            wires[field] = raw.strip() or None
        else:
            raise WaitError(400, "invalid_params", field=field)
    return wires["k_conv_wire"], wires["k_agent_wire"]


def _schedule(
    events: List[str],
    *,
    k_conv_wire: Optional[str] = None,
    k_agent_wire: Optional[str] = None,
) -> None:
    """Publish AFTER commit; a lost dispatch is replayed by the outbox sweep."""
    if not events or _dispatch is None:
        return
    try:
        if k_conv_wire or k_agent_wire:
            asyncio.get_running_loop().create_task(
                _dispatch(list(events), k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire)
            )
        else:
            asyncio.get_running_loop().create_task(_dispatch(list(events)))
    except Exception:
        _log.exception("external wait dispatch scheduling failed")


def _error(exc: WaitError, *, external: bool) -> JSONResponse:
    _schedule(cast(List[str], exc.extra.get("_events") or []))
    body: Dict[str, Any] = {"error": exc.code}
    for k, v in exc.extra.items():
        if k.startswith("_"):
            continue
        body[k] = v
    if external and exc.status == 404:
        body = {"error": "not_found"}
    headers = {"Retry-After": str(exc.extra["retry_after"])} if "retry_after" in exc.extra else None
    return JSONResponse(status_code=exc.status, content=body, headers=headers)


async def _json_body(request: Request, *, required: bool) -> Dict[str, Any]:
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_BODY_BYTES:
                raise WaitError(413, "payload_too_large")
            raw.extend(chunk)
    except ClientDisconnect:
        raise WaitError(499, "client_disconnected") from None
    if not raw.strip():
        if required:
            raise WaitError(400, "invalid_params")
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise WaitError(400, "invalid_params")
    if not isinstance(value, dict):
        raise WaitError(400, "invalid_params")
    return cast(Dict[str, Any], value)


def _require_bridge_bearer(request: Request) -> None:
    # Frontend SDK calls are same-user writes. Cookie-only requests would let
    # arbitrary same-site pages bypass the trusted bridge using ambient SSO.
    if not request.headers.get("authorization", "").startswith("Bearer "):
        raise WaitError(401, "unauthorized")


# ── Flops-authenticated ─────────────────────────────────────────────────────

@router.post("/api/cobrowser/waits/authorize")
async def authorize_wait(request: Request, user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        body = await _json_body(request, required=True)
        if body.get("mode") == "frontend" or _NOTIFICATION_FIELDS.intersection(body) or _WIRE_FIELDS.intersection(body):
            _require_bridge_bearer(request)
        k_conv_wire, k_agent_wire = _pop_wire_keys(body)
        if body.get("mode") != "frontend":
            k_conv_wire, k_agent_wire = None, None
        cid = str(body.get("conversation_id") or "")
        if _probe is None:
            raise WaitError(503, "unavailable")
        encrypted = await asyncio.to_thread(_probe, user_id, cid) if cid else None
        if encrypted is None:
            raise WaitError(404, "conversation_not_found")
        revision = None
        if body.get("notification_agent_id") and _notification_binding_probe is not None:
            revision = await asyncio.to_thread(_notification_binding_probe, user_id, cid)
        result, events = await asyncio.to_thread(service.authorize, user_id, body, encrypted=bool(encrypted),
                                         now=data.now_ts(), probe=_notification_probe, notification_binding_revision=revision)
    except WaitError as exc:
        return _error(exc, external=False)
    _schedule(events, k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire)
    return JSONResponse(result)


@router.get("/api/cobrowser/waits")
async def list_waits(conversation_id: str, include_ended: bool = False,
                     user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    rows = await asyncio.to_thread(data.list_for_conversation, user_id, conversation_id,
                                   include_ended=include_ended)
    return {"waits": rows}


@router.post("/api/cobrowser/waits/site-control")
async def site_control(request: Request, user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        _require_bridge_bearer(request)
        body = await _json_body(request, required=True)
        if set(body) not in ({"conversation_id", "origin"}, {"conversation_id", "origin", "wait_id"}):
            raise WaitError(400, "invalid_params")
        cid = service.clean_text(body["conversation_id"], "conversation_id", max_chars=128, required=True)
        origin = service.normalize_origin(body["origin"])
        wait_id = service.clean_text(body["wait_id"], "wait_id", max_chars=64, required=True) if "wait_id" in body else None
        if _probe is None or await asyncio.to_thread(_probe, user_id, cid) is None:
            raise WaitError(404, "not_found")
        rows, events = await asyncio.to_thread(data.site_control, user_id=user_id, conversation_id=cid,
                                               origin=origin, wait_id=wait_id, now=data.now_ts())
    except WaitError as exc:
        return _error(exc, external=False)
    _schedule(events)
    return JSONResponse({"waits": rows}, headers={"Cache-Control": "no-store"})


@router.post("/api/cobrowser/waits/cancel-authorization")
async def cancel_authorization(request: Request, user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        _require_bridge_bearer(request)
        body = await _json_body(request, required=True)
        cid = str(body.get("conversation_id") or "")
        if _probe is None:
            raise WaitError(503, "unavailable")
        if not cid or await asyncio.to_thread(_probe, user_id, cid) is None:
            raise WaitError(404, "conversation_not_found")
        events = await asyncio.to_thread(service.cancel_frontend_authorization, user_id, body, now=data.now_ts())
    except WaitError as exc:
        return _error(exc, external=False)
    _schedule(events)
    return JSONResponse({"ok": True})


@router.post("/api/cobrowser/waits/{wait_id}/revoke")
async def revoke_wait(wait_id: str, user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        view, events = await asyncio.to_thread(data.revoke, user_id=user_id, wait_id=wait_id, now=data.now_ts())
    except WaitError as exc:
        return _error(exc, external=False)
    _schedule(events)
    if _history_changed is not None:
        try:
            await _history_changed(user_id, str(view["conversation_id"]))
        except Exception:
            _log.warning("external wait revocation history notification failed")
    return JSONResponse(view)


@router.post("/api/cobrowser/waits/{wait_id}/heartbeat")
async def frontend_heartbeat(wait_id: str, request: Request,
                             user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        _require_bridge_bearer(request)
        body = await _json_body(request, required=False)
        view, events = await asyncio.to_thread(service.heartbeat, wait_id, None, body,
                                               now=data.now_ts(), user_id=user_id)
    except WaitError as exc:
        return _error(exc, external=False)
    _schedule(events)
    return JSONResponse(view)


@router.post("/api/cobrowser/waits/{wait_id}/complete")
async def frontend_complete(wait_id: str, request: Request,
                            user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        _require_bridge_bearer(request)
        body = await _json_body(request, required=True)
        k_conv_wire, k_agent_wire = _pop_wire_keys(body)
        view, events = await asyncio.to_thread(service.complete, wait_id, None, body,
                                               now=data.now_ts(), user_id=user_id, probe=_notification_probe,
                                               binding_probe=_notification_binding_probe)
    except WaitError as exc:
        return _error(exc, external=False)
    _schedule(events, k_conv_wire=k_conv_wire, k_agent_wire=k_agent_wire)
    return JSONResponse(view)


# ── external website backend (single-wait credentials only) ──────────────────

@router.post("/api/external-waits/register")
async def external_register(request: Request) -> JSONResponse:
    try:
        body = await _json_body(request, required=True)
        if _NOTIFICATION_FIELDS.intersection(body) or _WIRE_FIELDS.intersection(body):
            raise WaitError(400, "invalid_params", field="notification")
        client_finish = body.get("client_finish", False)
        if type(client_finish) is not bool:
            raise WaitError(400, "invalid_params", field="client_finish")
        result, events = await asyncio.to_thread(service.register, body.get("claim_code"),
                                                 body.get("registration_secret"), now=data.now_ts(),
                                                 client_finish=client_finish, probe=_notification_probe,
                                                 binding_probe=_notification_binding_probe)
    except WaitError as exc:
        return _error(exc, external=True)
    _schedule(events)
    return JSONResponse(result)


@router.post("/api/external-waits/{wait_id}/heartbeat")
async def external_heartbeat(wait_id: str, request: Request) -> JSONResponse:
    try:
        token_hash = service.parse_bearer(request.headers.get("authorization"))
        body = await _json_body(request, required=False)
        view, events = await asyncio.to_thread(service.heartbeat, wait_id, token_hash, body, now=data.now_ts())
    except WaitError as exc:
        return _error(exc, external=True)
    _schedule(events)
    return JSONResponse(view)


@router.post("/api/external-waits/{wait_id}/complete")
async def external_complete(wait_id: str, request: Request) -> JSONResponse:
    try:
        token_hash = service.parse_bearer(request.headers.get("authorization"))
        body = await _json_body(request, required=True)
        if _WIRE_FIELDS.intersection(body):
            raise WaitError(400, "invalid_params", field="notification_ciphertext")
        view, events = await asyncio.to_thread(service.complete, wait_id, token_hash, body, now=data.now_ts(),
                                               probe=_notification_probe, binding_probe=_notification_binding_probe)
    except WaitError as exc:
        return _error(exc, external=True)
    _schedule(events)
    return JSONResponse(view)


@router.get("/api/external-waits/{wait_id}")
async def external_status(wait_id: str, request: Request) -> JSONResponse:
    try:
        token_hash = service.parse_bearer(request.headers.get("authorization"))
        view, events = await asyncio.to_thread(data.status, wait_id=wait_id, token_hash=token_hash, now=data.now_ts())
    except WaitError as exc:
        return _error(exc, external=True)
    _schedule(events)
    return JSONResponse(view)
