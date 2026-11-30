"""Cryptographic contract draft for protected reply turns in an ordinary conversation."""
from __future__ import annotations

import base64
import hmac
import json
from dataclasses import asdict, dataclass
from typing import Any, Literal, cast

from flops_agent.crypto.aes import AesGcmError, aes_gcm_decrypt, aes_gcm_encrypt

Purpose = Literal["options", "edited-input", "assistant-result", "model-context"]
MAX_ENVELOPE = 1024 * 1024


@dataclass(frozen=True)
class ReplyScope:
    account_id: str
    conversation_id: str
    agent_id: str
    binding_revision: str
    agent_key_revision: str
    source_run_id: str
    source_message_id: str
    source_message_version: int


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _binding(scope: ReplyScope, purpose: Purpose, turn_id: str) -> dict[str, Any]:
    return {"scope": asdict(scope), "purpose": purpose, "turn_id": turn_id}


def scoped_key(agent_key: bytes, scope: ReplyScope, purpose: Purpose) -> bytes:
    """Bind the derived key to this account, Agent binding and source message."""
    if len(agent_key) != 32:
        raise ValueError("Agent key unavailable")
    return hmac.digest(agent_key, b"flops:protected-reply:v1\0" + _canonical([asdict(scope), purpose]), "sha256")


def seal(agent_key: bytes, scope: ReplyScope, purpose: Purpose, turn_id: str, payload: Any) -> str:
    body = _canonical({**_binding(scope, purpose, turn_id), "payload": payload})
    if not turn_id or len(body) > MAX_ENVELOPE:
        raise ValueError("Invalid protected reply")
    return base64.b64encode(aes_gcm_encrypt(body, scoped_key(agent_key, scope, purpose))).decode("ascii")


def open_envelope(agent_key: bytes, scope: ReplyScope, purpose: Purpose, turn_id: str, ciphertext: str) -> Any | None:
    """Callers must supply the current authorized scope, never one from the client."""
    if not turn_id or len(ciphertext) > ((MAX_ENVELOPE + 28 + 2) // 3) * 4:
        return None
    try:
        raw = aes_gcm_decrypt(base64.b64decode(ciphertext, validate=True), scoped_key(agent_key, scope, purpose))
        body = json.loads(raw)
    except (AesGcmError, ValueError, RecursionError):
        return None
    expected = _binding(scope, purpose, turn_id)
    if not isinstance(body, dict) or body.keys() != expected.keys() | {"payload"}:
        return None
    fields = cast(dict[str, Any], body)
    if any(fields[field] != value for field, value in expected.items()):
        return None
    return fields["payload"]
