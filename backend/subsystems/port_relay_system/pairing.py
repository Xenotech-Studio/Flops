"""Explicit port-forward device pairing and Ed25519 possession proofs.

``device_id`` is only an account-scoped label.  It is never accepted as proof of
device identity.  A user must explicitly run the local ``ports pair`` command;
that one-shot websocket exchange registers an Ed25519 public key after the
client signs a fresh server challenge.  Every later relay connection signs a
different challenge with the registered key.

Challenges live only in the websocket handler and each context can be consumed
once.  A captured proof is therefore useless on another connection.  The
credential record is stored in the existing user Redis and deletion revokes all
sessions at the next regular revalidation (the revoking session is closed
immediately by the relay hub).
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, cast

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from redis.exceptions import WatchError
from typing_extensions import override

from infra.redis_types import SyncRedisLike

from .data import (
    MAX_BIND_ATTEMPTS,
    AuthError,
    DeviceIdentity,
    RedisDeviceAuthority,
    UserLookup,
    clean_device_id,
    default_user_lookup,
)

PAIRING_CONTEXT = b"flops-portfwd-pair-v1\x00"
AUTH_CONTEXT = b"flops-portfwd-auth-v1\x00"
PROOF_TTL_S = 30.0
MAX_PUBLIC_KEY_CHARS = 64
MAX_SIGNATURE_CHARS = 128


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _decode_b64(value: Any, *, size: int, code: str, max_chars: int) -> bytes:
    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise AuthError(code)
    try:
        raw = base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        raise AuthError(code) from None
    if len(raw) != size:
        raise AuthError(code)
    return raw


def public_key_id(public_key: bytes) -> str:
    return hashlib.sha256(public_key).hexdigest()


def _credential_key(user_id: str, device_id: str) -> str:
    return f"portfwd:device-key:{user_id}:{device_id}"


def _proof_payload(context: bytes, token: str, device_id: str, public_key: bytes) -> bytes:
    # Length-prefixing makes the transcript unambiguous.  The bearer token is
    # represented only by a hash and never echoed to the client or persisted.
    fields = (hashlib.sha256(token.encode("utf-8")).digest(), device_id.encode("utf-8"),
              public_key, secrets.token_bytes(32))
    return context + b"".join(len(field).to_bytes(2, "big") + field for field in fields)


@dataclass
class PendingProof:
    user_id: str
    device_id: str
    token: str
    public_key: bytes
    payload: bytes
    expires_at: float
    used: bool = False

    @property
    def challenge(self) -> str:
        return _b64(self.payload)

    def consume(self, signature: Any) -> None:
        if self.used or time.monotonic() > self.expires_at:
            raise AuthError("proof_expired")
        # Consume before verification: even a bad attempt cannot be retried with
        # the same challenge, which keeps the replay boundary simple.
        self.used = True
        raw = _decode_b64(signature, size=64, code="invalid_proof", max_chars=MAX_SIGNATURE_CHARS)
        try:
            Ed25519PublicKey.from_public_bytes(self.public_key).verify(raw, self.payload)
        except (InvalidSignature, ValueError):
            raise AuthError("invalid_proof") from None


class RedisPairingAuthority(RedisDeviceAuthority):
    """Redis-backed explicit pairing plus per-connection possession proof."""

    def __init__(
        self,
        redis_user: SyncRedisLike,
        *,
        user_lookup: Optional[UserLookup] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # The base class still owns the token<->device session binding.  Its
        # legacy credential callback is deliberately unused here.
        super().__init__(redis_user, user_lookup=user_lookup, device_credential_lookup=None)
        self._user_lookup = user_lookup or default_user_lookup
        self._clock = clock

    def _account_device(self, token: Any, claimed_device_id: Any) -> tuple[str, str, str]:
        if not isinstance(token, str) or not token or len(token) > 256:
            raise AuthError("invalid_token")
        device_id = clean_device_id(claimed_device_id)
        if not device_id:
            raise AuthError("invalid_device")
        user_id = self._user_lookup(token, self._r)
        if not user_id:
            raise AuthError("invalid_token")
        with self._r.pipeline(transaction=True) as pipe:
            pipe.exists(f"access_token:{user_id}:{token}")
            pipe.sismember(f"local_executors:{user_id}", device_id)
            live, registered = cast(tuple[Any, Any], pipe.execute())
        if not live:
            raise AuthError("invalid_token")
        if not registered:
            raise AuthError("device_not_registered")
        return user_id, token, device_id

    def begin_pairing(self, token: Any, claimed_device_id: Any, public_key: Any) -> PendingProof:
        user_id, clean_token, device_id = self._account_device(token, claimed_device_id)
        public = _decode_b64(public_key, size=32, code="invalid_public_key", max_chars=MAX_PUBLIC_KEY_CHARS)
        if self._r.exists(_credential_key(user_id, device_id)):
            raise AuthError("device_already_paired")
        return PendingProof(user_id, device_id, clean_token, public,
                            _proof_payload(PAIRING_CONTEXT, clean_token, device_id, public),
                            self._clock() + PROOF_TTL_S)

    def complete_pairing(self, pending: PendingProof, signature: Any) -> str:
        pending.consume(signature)
        # Re-check the bearer and directory membership at the commit boundary.
        self._account_device(pending.token, pending.device_id)
        key = _credential_key(pending.user_id, pending.device_id)
        record = json.dumps({"v": 1, "public_key": _b64(pending.public_key),
                             "key_id": public_key_id(pending.public_key),
                             "paired_at": int(time.time())}, separators=(",", ":"))
        for _ in range(MAX_BIND_ATTEMPTS):
            try:
                with self._r.pipeline(transaction=True) as pipe:
                    pipe.watch(key, f"access_token:{pending.user_id}:{pending.token}",
                               f"local_executors:{pending.user_id}")
                    if pipe.get(key) is not None:
                        raise AuthError("device_already_paired")
                    if not pipe.exists(f"access_token:{pending.user_id}:{pending.token}"):
                        raise AuthError("invalid_token")
                    if not pipe.sismember(f"local_executors:{pending.user_id}", pending.device_id):
                        raise AuthError("device_not_registered")
                    pipe.multi()
                    pipe.set(key, record)
                    pipe.execute()
                    return public_key_id(pending.public_key)
            except WatchError:
                continue
        raise AuthError("device_pairing_busy")

    def begin_auth(self, token: Any, claimed_device_id: Any, public_key: Any) -> PendingProof:
        user_id, clean_token, device_id = self._account_device(token, claimed_device_id)
        public = _decode_b64(public_key, size=32, code="invalid_public_key", max_chars=MAX_PUBLIC_KEY_CHARS)
        record = self._read_credential(user_id, device_id)
        if record is None:
            raise AuthError("device_not_paired")
        if record[0] != public:
            raise AuthError("device_key_mismatch")
        return PendingProof(user_id, device_id, clean_token, public,
                            _proof_payload(AUTH_CONTEXT, clean_token, device_id, public),
                            self._clock() + PROOF_TTL_S)

    def complete_auth(self, pending: PendingProof, signature: Any) -> DeviceIdentity:
        pending.consume(signature)
        record = self._read_credential(pending.user_id, pending.device_id)
        key_id = public_key_id(pending.public_key)
        if record is None or record != (pending.public_key, key_id):
            raise AuthError("device_credential_revoked")
        ident = DeviceIdentity(user_id=pending.user_id, device_id=pending.device_id,
                               token_hash=hashlib.sha256(pending.token.encode()).hexdigest(),
                               token=pending.token, credential_id=key_id)
        self._bind(ident)
        return ident

    @override
    def still_valid(self, ident: DeviceIdentity) -> bool:
        if not ident.credential_id:
            return False
        try:
            with self._r.pipeline(transaction=True) as pipe:
                pipe.get(_credential_key(ident.user_id, ident.device_id))
                pipe.exists(f"access_token:{ident.user_id}:{ident.token}")
                pipe.sismember(f"local_executors:{ident.user_id}", ident.device_id)
                pipe.get(f"portfwd:devbind:{ident.user_id}:{ident.device_id}")
                pipe.get(f"portfwd:tokbind:{ident.token_hash}")
                raw_credential, live, registered, bound_hash, bound_device = cast(
                    tuple[Any, Any, Any, Any, Any], pipe.execute())
            record = self._parse_record(raw_credential)
            text_hash = bytes(bound_hash).decode() if isinstance(bound_hash, (bytes, bytearray)) else str(bound_hash or "")
            text_device = bytes(bound_device).decode() if isinstance(bound_device, (bytes, bytearray)) else str(bound_device or "")
            return bool(record is not None and record[1] == ident.credential_id and live and registered
                        and text_hash == ident.token_hash and text_device == ident.device_id)
        except Exception:
            return False

    def revoke(self, ident: DeviceIdentity) -> bool:
        key = _credential_key(ident.user_id, ident.device_id)
        for _ in range(MAX_BIND_ATTEMPTS):
            try:
                with self._r.pipeline(transaction=True) as pipe:
                    pipe.watch(key)
                    record = self._parse_record(pipe.get(key))
                    if record is None or record[1] != ident.credential_id:
                        return False
                    pipe.multi()
                    pipe.delete(key)
                    pipe.execute()
                    return True
            except WatchError:
                continue
        raise AuthError("device_revocation_busy")

    def _read_credential(self, user_id: str, device_id: str) -> Optional[tuple[bytes, str]]:
        return self._parse_record(self._r.get(_credential_key(user_id, device_id)))

    @staticmethod
    def _parse_record(raw: Any) -> Optional[tuple[bytes, str]]:
        try:
            text = bytes(raw).decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            value: Any = json.loads(text)
            public = _decode_b64(value.get("public_key"), size=32, code="bad", max_chars=MAX_PUBLIC_KEY_CHARS)
            key_id = str(value.get("key_id") or "")
            if value.get("v") != 1 or key_id != public_key_id(public):
                return None
            return public, key_id
        except (AuthError, TypeError, ValueError):
            return None


__all__ = ["PendingProof", "RedisPairingAuthority", "public_key_id"]
