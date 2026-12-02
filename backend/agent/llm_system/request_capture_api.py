"""Owner-authenticated controls and explicitly encoded diagnostic record export."""
from __future__ import annotations

import base64
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from agent.conversation_system.data.conversation import get_conversation
from subsystems.auth_system.current_user import get_current_user_id
from .request_capture_store import CaptureStore, capture_encoding, ENCRYPTED_ENCODING
from .request_capture import counters
from . import request_log

router = APIRouter(prefix="/api/conversations/{conversation_id}/request-capture")


class CaptureLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seconds: int = Field(default=86400, ge=1, le=86400, strict=True)
    max_requests: int = Field(default=200, ge=1, le=2000, strict=True)
    max_bytes: int = Field(default=128 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024, strict=True)


def _owner(user: str, conversation: str) -> dict[str, Any]:
    row = get_conversation(conversation)
    if row is None or row.get("user_id") != user:
        raise HTTPException(404, "Conversation not found")
    return row


def _status(store: CaptureStore, user: str, conversation: str) -> dict[str, Any]:
    result = store.status(user, conversation)
    result["process_counters"] = counters(str(result.get("capture_id") or ""), user, conversation)
    result["coverage"] = ("registered Responses transports: main, context_summary, reply_recommendation; "
                          "scoped Chat Completions: reply_recommendation only")
    return result


@router.get("")
def status(conversation_id: str, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    _owner(user_id, conversation_id)
    try:
        return _status(CaptureStore(), user_id, conversation_id)
    except Exception:
        raise HTTPException(503, "Capture archive unavailable") from None


@router.post("/start")
def start(conversation_id: str, limits: CaptureLimits, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    row = _owner(user_id, conversation_id)
    if capture_encoding(user_id) == ENCRYPTED_ENCODING and not row.get("encrypted"):
        raise HTTPException(409, "Capture requires an encrypted conversation and its request-local K_conv; no service-key/plaintext fallback")
    if request_log.FLOPS_DEBUG_LLM_LOGS or cast(dict[str, Any], row.get("meta") or {}).get("llm_request_log") is True:
        raise HTTPException(409, "Legacy plaintext request logging is enabled; disable it separately before starting encrypted capture")
    try:
        store = CaptureStore()
        envelope = row.get("k_conv_blob")
        store.enable(user_id, conversation_id, seconds=limits.seconds, max_requests=limits.max_requests, max_bytes=limits.max_bytes,
                     key_envelope=envelope if isinstance(envelope, str) else None)
        return _status(store, user_id, conversation_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        raise HTTPException(503, "Capture archive unavailable") from None


@router.post("/stop")
def stop(conversation_id: str, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    _owner(user_id, conversation_id)
    try:
        store = CaptureStore()
        store.disable(user_id, conversation_id)
        return _status(store, user_id, conversation_id)
    except Exception:
        raise HTTPException(503, "Capture archive unavailable") from None


@router.delete("/records")
def purge(conversation_id: str, user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    _owner(user_id, conversation_id)
    try:
        return CaptureStore().disable(user_id, conversation_id, purge=True)
    except Exception:
        raise HTTPException(503, "Capture archive unavailable") from None


@router.get("/records")
def records(conversation_id: str, after: int = Query(0, ge=0), limit: int = Query(1, ge=1, le=5),
            user_id: str = Depends(get_current_user_id)) -> dict[str, Any]:
    _owner(user_id, conversation_id)
    try:
        rows = CaptureStore().rows(user_id, conversation_id, after=after, limit=limit)
        for row in rows:
            for name in ("payload_ciphertext", "context_ciphertext", "payload_plaintext", "context_plaintext"):
                if row.get(name) is not None:
                    row[name] = base64.b64encode(row[name]).decode("ascii")
            row.setdefault("encoding", ENCRYPTED_ENCODING)
        return {"records": rows, "next_after": rows[-1]["seq"] if rows else after}
    except Exception:
        raise HTTPException(503, "Capture archive unavailable") from None
