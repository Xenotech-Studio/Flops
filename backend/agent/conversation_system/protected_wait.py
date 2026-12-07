"""Decode the Desktop's website receipt and recognize legacy run handles."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, cast

from flops_agent.crypto.aes import AesGcmError, aes_gcm_decrypt
from subsystems.external_wait_system import WaitError, hpke, notification_fields

RUN_PREFIX = "protected-wait-"
REPLY_RUN_PREFIX = "protected-reply-"


def is_protected_run(run_id: str) -> bool:
    return run_id.startswith((RUN_PREFIX, REPLY_RUN_PREFIX))


@dataclass
class ProtectedConversationRun:
    """Isolated continuation for existing protected reply suggestions."""
    execute: Callable[[], Awaitable[None]]


def open_receipt(
    blob: str, key: bytes, binding: dict[str, str], *,
    binding_revision: tuple[str, str, str] | None = None,
) -> dict[str, str] | None:
    try:
        value = json.loads(aes_gcm_decrypt(base64.b64decode(blob, validate=True), key))
        if not isinstance(value, dict):
            return None
        envelope = cast(dict[str, Any], value)
        if any(envelope.get(field) != data for field, data in binding.items()):
            return None
        if binding_revision is not None and (
            envelope.get("agentId"), envelope.get("agentBindingRevision"), envelope.get("agentKeyRevision"),
        ) != binding_revision:
            return None
        return notification_fields(envelope.get("notification"), binding["origin"])
    except (ValueError, AesGcmError, WaitError, RecursionError):
        return None


def open_sealed_backend_receipt(
    event: dict[str, Any],
    key: bytes,
    *,
    user_id: str,
    conversation_id: str,
    binding_revision: tuple[str, str, str] | None = None,
) -> dict[str, str] | None:
    """Unwrap per-wait completion key and HPKE-open a backend terminal notification."""
    if (not user_id or not conversation_id
            or event.get("kind") != "external_wait"
            or event.get("phase") != "terminal"
            or event.get("notification_conversation_id") != conversation_id):
        return None
    event_aid = event.get("notification_agent_id")
    if binding_revision is not None:
        if event_aid != binding_revision[0]:
            return None
    elif event_aid:
        return None
    sealed = event.get("notification_sealed")
    key_ct = event.get("notification_key_ciphertext")
    wait_id = event.get("wait_id")
    origin = event.get("origin")
    request_id = event.get("notification_binding_id")
    completion_id = event.get("completion_id")
    outcome = event.get("outcome") or event.get("state")
    result_ref = event.get("result_ref", "")
    if (not isinstance(sealed, dict) or not isinstance(key_ct, str) or not key_ct
            or not isinstance(wait_id, str) or not wait_id
            or not isinstance(origin, str) or not origin
            or not isinstance(request_id, str) or not request_id
            or not isinstance(completion_id, str) or not completion_id
            or not isinstance(outcome, str) or not outcome
            or not isinstance(result_ref, str)):
        return None
    try:
        raw_notification = hpke.open_completion_notification_raw(
            sealed=cast(dict[str, Any], sealed),
            key_ciphertext_b64=key_ct,
            key=key,
            user_id=user_id,
            conversation_id=conversation_id,
            wait_id=wait_id,
            origin=origin,
            request_id=request_id,
            completion_id=completion_id,
            outcome=outcome,
            result_ref=result_ref,
            agent_binding=binding_revision,
        )
        return notification_fields(raw_notification, origin)
    except (hpke.HpkeError, WaitError, ValueError, RecursionError):
        return None
