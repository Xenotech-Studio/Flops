"""Decode the Desktop's website receipt and recognize legacy run handles."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, cast

from flops_agent.crypto.aes import AesGcmError, aes_gcm_decrypt
from subsystems.external_wait_system import WaitError, notification_fields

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
