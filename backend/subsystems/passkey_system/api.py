"""HTTP API for Flops Passkeys E2EE vault and trusted-device sync.

Every mutating or vault-reading endpoint verifies BOTH:
  1. User authentication via ``Depends(get_current_user_id)``
  2. Cryptographic Ed25519 device proof via ``X-Flops-Passkey-*`` headers
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from subsystems.auth_system.current_user import get_current_user_id

from . import service
from .service import PasskeyServiceError

router = APIRouter()


def _raise_http(exc: PasskeyServiceError) -> None:
    detail: Any = {"error": exc.code, **exc.extra} if exc.extra else exc.code
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


def _parse_json_body(raw_body: bytes) -> Dict[str, Any]:
    if not raw_body:
        return {}
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise PasskeyServiceError(400, "invalid_json") from exc
    if not isinstance(parsed, dict):
        raise PasskeyServiceError(400, "invalid_json")
    return cast(Dict[str, Any], parsed)


@router.get("/api/passkeys/status")
async def get_passkey_status(
    device_id: Optional[str] = None,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    current_did = (device_id or x_flops_passkey_device_id or "").strip() or None
    return await asyncio.to_thread(service.get_status, user_id, current_device_id=current_did)


@router.post("/api/passkeys/devices/enroll")
async def enroll_passkey_device(
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    raw_body = await request.body()
    try:
        body = _parse_json_body(raw_body)
        declared_pub = str(body.get("sign_pub_key") or "").strip()
        auth = await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=raw_body,
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=False,
            declared_sign_pub_key=declared_pub,
        )
        return await asyncio.to_thread(
            service.enroll_device,
            user_id=user_id,
            body=body,
            signed_device_id=str(auth["device_id"]),
        )
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise


@router.post("/api/passkeys/devices/{target_device_id}/approve")
async def approve_passkey_device(
    target_device_id: str,
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    raw_body = await request.body()
    try:
        body = _parse_json_body(raw_body)
        auth = await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=raw_body,
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=True,
        )
        return await asyncio.to_thread(
            service.approve_device,
            user_id=user_id,
            target_device_id=target_device_id,
            approver_device=cast(Dict[str, Any], auth["device"]),
            body=body,
        )
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise


@router.get("/api/passkeys/devices/me/envelope")
async def get_my_passkey_envelope(
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    try:
        auth = await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=b"",
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=True,
        )
        return await asyncio.to_thread(
            service.get_device_envelope,
            user_id=user_id,
            device_id=str(auth["device_id"]),
        )
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise


@router.post("/api/passkeys/devices/{target_device_id}/revoke")
async def revoke_passkey_device(
    target_device_id: str,
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    raw_body = await request.body()
    try:
        body = _parse_json_body(raw_body)
        auth = await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=raw_body,
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=True,
        )
        return await asyncio.to_thread(
            service.revoke_device,
            user_id=user_id,
            target_device_id=target_device_id,
            revoker_device=cast(Dict[str, Any], auth["device"]),
            body=body,
        )
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise


@router.get("/api/passkeys/records")
async def list_passkey_records(
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    try:
        await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=b"",
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=True,
        )
        return await asyncio.to_thread(service.list_records, user_id)
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise


@router.put("/api/passkeys/records/{credential_id}")
async def put_passkey_record(
    credential_id: str,
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    raw_body = await request.body()
    try:
        body = _parse_json_body(raw_body)
        auth = await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=raw_body,
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=True,
        )
        return await asyncio.to_thread(
            service.put_record,
            user_id=user_id,
            credential_id=credential_id,
            device_id=str(auth["device_id"]),
            body=body,
        )
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise


@router.post("/api/passkeys/vault/reset")
async def reset_passkey_vault(
    request: Request,
    x_flops_passkey_device_id: Optional[str] = Header(None),
    x_flops_passkey_timestamp: Optional[str] = Header(None),
    x_flops_passkey_nonce: Optional[str] = Header(None),
    x_flops_passkey_signature: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    raw_body = await request.body()
    try:
        body = _parse_json_body(raw_body)
        declared_pub = str(body.get("sign_pub_key") or "").strip()
        auth = await asyncio.to_thread(
            service.verify_signed_device_request,
            user_id=user_id,
            method=request.method,
            path=request.url.path,
            raw_body=raw_body,
            device_id_header=x_flops_passkey_device_id,
            timestamp_header=x_flops_passkey_timestamp,
            nonce_header=x_flops_passkey_nonce,
            signature_header=x_flops_passkey_signature,
            require_trusted=False,
            declared_sign_pub_key=declared_pub,
        )
        return await asyncio.to_thread(
            service.reset_vault,
            user_id=user_id,
            body=body,
            signed_device_id=str(auth["device_id"]),
        )
    except PasskeyServiceError as exc:
        _raise_http(exc)
        raise
