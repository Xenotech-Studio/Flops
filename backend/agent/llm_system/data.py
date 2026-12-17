"""Storage for purpose-bound model configurations and encrypted BYOK entries.

Legacy provider records are intentionally untouched. The encrypted namespace is
separate so an older server cannot mistake an envelope for an upstream API key.
"""
from __future__ import annotations

import base64
import json
from functools import lru_cache
from typing import Any, cast

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt

from infra import redis_clients


def _read(key: str) -> dict[str, Any]:
    r = redis_clients.redis_client_user
    raw = r.get(key) if r is not None else None
    if raw is None:
        return {}
    try:
        value: Any = json.loads(raw)
        return cast(dict[str, Any], value) if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _write(key: str, value: dict[str, Any]) -> None:
    r = redis_clients.redis_client_user
    if r is None:
        raise RuntimeError("供应商配置存储暂不可用，请稍后重试。")
    r.set(key, json.dumps(value, ensure_ascii=False))


@lru_cache(maxsize=1)
def _provider_key() -> bytes:
    from infra.transport_key import transport_private_key_der
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"flops-byok-purpose-credentials-v1").derive(transport_private_key_der())


def _credential_slot(user_id: str, provider: str) -> str:
    return f"user_provider_key_encrypted:{user_id}:{provider}"


def save_encrypted_provider_key(user_id: str, provider: str, secret: str) -> None:
    slot = _credential_slot(user_id, provider)
    if not secret:
        r = redis_clients.redis_client_user
        if r is None:
            raise RuntimeError("供应商配置存储暂不可用，请稍后重试。")
        r.delete(slot)
        return
    aad = json.dumps(["byok", 1, user_id, provider], separators=(",", ":")).encode()
    ciphertext = aes_gcm_encrypt(secret.encode(), _provider_key(), aad=aad)
    _write(slot, {"v": 1, "ciphertext": base64.b64encode(ciphertext).decode(),
                  "hint": "••••" + secret[-4:] if len(secret) > 4 else "••••"})


def read_encrypted_provider_key(user_id: str, provider: str) -> str | None:
    value = _read(_credential_slot(user_id, provider))
    if value.get("v") != 1 or not isinstance(value.get("ciphertext"), str):
        return None
    aad = json.dumps(["byok", 1, user_id, provider], separators=(",", ":")).encode()
    try:
        return aes_gcm_decrypt(base64.b64decode(value["ciphertext"], validate=True),
                               _provider_key(), aad=aad).decode()
    except Exception:
        return None  # Never fall back to plaintext or a different user's credential.


def encrypted_provider_status(user_id: str, provider: str) -> dict[str, object]:
    value = _read(_credential_slot(user_id, provider))
    configured = value.get("v") == 1 and isinstance(value.get("ciphertext"), str)
    return {"configured": configured, "hint": str(value.get("hint") or "••••") if configured else ""}


def read_specialist_config(user_id: str, purpose: str) -> dict[str, Any]:
    return _read(f"user_specialist_config:{user_id}:{purpose}")


def write_specialist_config(user_id: str, purpose: str, value: dict[str, Any]) -> None:
    _write(f"user_specialist_config:{user_id}:{purpose}", value)


def read_realtime_config(user_id: str) -> dict[str, Any]:
    return _read(f"user_realtime_config:{user_id}")


def write_realtime_config(user_id: str, value: dict[str, Any]) -> None:
    _write(f"user_realtime_config:{user_id}", value)


def read_research_session_meta(user_id: str, session_id: str) -> dict[str, Any]:
    return _read(f"conversation:{user_id}:{session_id}")
