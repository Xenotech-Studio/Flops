"""Codex-only encrypted credentials and pending device sessions (product layer).

No CLI credential discovery. AES-GCM binds each record to its Flops user and kind.
Redis WATCH transactions and an owner-checked lease protect rotating refresh tokens.
A persisted in-flight marker in codex_oauth makes interrupted exchanges fail closed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Generator, cast

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from redis.exceptions import WatchError

from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt
from infra import redis_clients
from infra.redis_types import SyncRedisLike

Record = dict[str, Any]


class CodexError(Exception):
    """Only a fixed, public error code; never an upstream body or token."""

    def __init__(self, code: str, status: int = 400) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


@lru_cache(maxsize=1)
def _master_key() -> bytes:
    from infra.transport_key import transport_private_key_der

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"flops-codex-oauth-aes-key-v1").derive(transport_private_key_der())


def _redis() -> SyncRedisLike:
    r = redis_clients.redis_client_user
    if r is None:
        raise CodexError("storage_unavailable", 503)
    return r


def key(user_id: str, kind: str) -> str:
    if not user_id:
        raise CodexError("authentication_required", 401)
    return f"flops:codex:{kind}:{hashlib.sha256(user_id.encode()).hexdigest()}"


def _seal(user_id: str, kind: str, value: Record) -> bytes:
    try:
        data = json.dumps(value, separators=(",", ":")).encode()
        aad = f"flops:codex:v1:{kind}:{user_id}".encode()
        return base64.b64encode(aes_gcm_encrypt(data, _master_key(), aad=aad))
    except Exception:
        raise CodexError("secure_storage_unavailable", 503) from None


def read(user_id: str, kind: str) -> tuple[bytes | None, Record | None]:
    raw = _redis().get(key(user_id, kind))
    if raw is None:
        return None, None
    try:
        raw_bytes = raw.encode() if isinstance(raw, str) else bytes(raw)
        aad = f"flops:codex:v1:{kind}:{user_id}".encode()
        data: Any = json.loads(aes_gcm_decrypt(base64.b64decode(raw_bytes), _master_key(), aad=aad))
        if not isinstance(data, dict):
            raise ValueError("record")
        return raw_bytes, cast(Record, data)
    except Exception:
        raise CodexError("secure_storage_unavailable", 503) from None


def compare_write(user_id: str, expected: dict[str, bytes | None],
                  changes: dict[str, tuple[Record | None, int | None]]) -> bool:
    """Atomically check all old ciphertexts, then replace/delete only those records."""
    r = _redis()
    encoded = {kind: (_seal(user_id, kind, value) if value is not None else None, ttl)
               for kind, (value, ttl) in changes.items()}
    with r.pipeline() as pipe:
        try:
            pipe.watch(*(key(user_id, k) for k in expected))
            for kind, old in expected.items():
                current = pipe.get(key(user_id, kind))
                if isinstance(current, str):
                    current = current.encode()
                if current != old:
                    return False
            pipe.multi()
            for kind, (blob, ttl) in encoded.items():
                if blob is None:
                    pipe.delete(key(user_id, kind))
                else:
                    pipe.set(key(user_id, kind), blob, ex=ttl)
            pipe.execute()
            return True
        except WatchError:
            return False


class Lease:
    def __init__(self, user_id: str) -> None:
        self.name = key(user_id, "lock")
        self.owner = secrets.token_hex(24).encode()
        self.stopped = threading.Event()
        self.lost = threading.Event()

    def check(self) -> None:
        if self.lost.is_set() or _redis().get(self.name) != self.owner:
            raise CodexError("operation_interrupted", 409)

    def update(self, *, release: bool = False) -> bool:
        with _redis().pipeline() as pipe:
            try:
                pipe.watch(self.name)
                if pipe.get(self.name) != self.owner:
                    return False
                pipe.multi()
                if release:
                    pipe.delete(self.name)
                else:
                    pipe.expire(self.name, 120)
                pipe.execute()
                return True
            except WatchError:
                return False

    def renew(self) -> None:
        while not self.stopped.wait(20):
            try:
                if not self.update():
                    self.lost.set()
                    return
            except Exception:
                self.lost.set()
                return


@contextmanager
def locked(user_id: str) -> Generator[Lease, None, None]:
    lease = Lease(user_id)
    if not _redis().set(lease.name, lease.owner, nx=True, ex=120):
        raise CodexError("operation_in_progress", 409)
    thread = threading.Thread(target=lease.renew, name="codex-oauth-lease", daemon=True)
    thread.start()
    try:
        yield lease
    finally:
        lease.stopped.set()
        thread.join(timeout=2)
        try:
            lease.update(release=True)
        except Exception:
            pass  # TTL releases only this lease; never delete another worker's lock.


def is_locked(user_id: str) -> bool:
    return bool(_redis().exists(key(user_id, "lock")))
