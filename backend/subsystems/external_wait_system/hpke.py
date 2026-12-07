"""RFC 9180 HPKE Base Mode + per-wait completion key wrapping for external waits.

Cipher suite:
  - KEM:  DHKEM(X25519, HKDF-SHA256) (kem_id  = 0x0020)
  - KDF:  HKDF-SHA256                (kdf_id  = 0x0001)
  - AEAD: AES-256-GCM                (aead_id = 0x0002)

Wire guarantees:
  - Websites hold ONLY a per-wait 32-byte X25519 public key (never K_conv / K_agent / skR).
  - Server at rest holds ONLY pkR and an AES-256-GCM wrapped skR under K_conv or K_agent.
  - Every HPKE ciphertext binds (v, alg, wait_id, phase="terminal", origin, completion_id,
    outcome, result_ref) in both AEAD AAD and the authenticated inner JSON payload.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import struct
from typing import Any, Dict, Optional, Tuple, cast

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

HPKE_VERSION = 1
HPKE_ALG = "HPKE-X25519-HKDF-SHA256-AES256GCM"
HPKE_INFO = b"flops:external-wait:completion-notification:v1"

_KEM_ID = 0x0020
_KDF_ID = 0x0001
_AEAD_ID = 0x0002
_SUITE_ID_KEM = b"KEM" + struct.pack(">H", _KEM_ID)
_SUITE_ID_HPKE = b"HPKE" + struct.pack(">HHH", _KEM_ID, _KDF_ID, _AEAD_ID)
_NH = 32
_NK = 32
_NN = 12
_NSECRET = 32

_CONV_KEY_DOMAIN = "flops:external-wait:completion-key:v1"
_AGENT_KEY_DOMAIN = "flops:external-wait:agent-completion-key:v1"
_CONV_KEY_PURPOSE = "external-wait-completion-key/v1"
_AGENT_KEY_PURPOSE = "external-wait-agent-completion-key/v1"

MAX_SEALED_CIPHERTEXT_BYTES = 12_000
MAX_KEY_CIPHERTEXT_B64_LEN = 4096


class HpkeError(ValueError):
    """Raised on malformed HPKE inputs, low-order points, or authentication failures."""


# ── base64url helpers (strict canonical, unpadded) ───────────────────────────

def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(value: Any, *, min_len: int = 1, max_len: int = 16_384) -> bytes:
    if not isinstance(value, str) or not value or "=" in value:
        raise HpkeError("invalid base64url")
    padded = value + ("=" * ((4 - len(value) % 4) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error) as exc:
        raise HpkeError("invalid base64url") from exc
    if not (min_len <= len(raw) <= max_len) or b64url_encode(raw) != value:
        raise HpkeError("non-canonical base64url")
    return raw


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


# ── RFC 9180 HPKE Base Mode (X25519 / HKDF-SHA256 / AES-256-GCM) ─────────────

def _hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.digest(salt if salt else (b"\x00" * _NH), ikm, "sha256")


def _hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    if length <= 0 or length > 255 * _NH:
        raise HpkeError("invalid hkdf length")
    out = bytearray()
    t = b""
    counter = 1
    while len(out) < length:
        t = hmac.digest(prk, t + info + bytes((counter,)), "sha256")
        out.extend(t)
        counter += 1
    return bytes(out[:length])


def _labeled_extract(suite_id: bytes, salt: bytes, label: bytes, ikm: bytes) -> bytes:
    return _hkdf_extract(salt, b"HPKE-v1" + suite_id + label + ikm)


def _labeled_expand(suite_id: bytes, prk: bytes, label: bytes, info: bytes, length: int) -> bytes:
    labeled_info = struct.pack(">H", length) + b"HPKE-v1" + suite_id + label + info
    return _hkdf_expand(prk, labeled_info, length)


def _extract_and_expand(dh: bytes, kem_context: bytes) -> bytes:
    eae_prk = _labeled_extract(_SUITE_ID_KEM, b"", b"eae_prk", dh)
    return _labeled_expand(_SUITE_ID_KEM, eae_prk, b"shared_secret", kem_context, _NSECRET)


def _key_schedule_base(shared_secret: bytes, info: bytes) -> Tuple[bytes, bytes]:
    psk_id_hash = _labeled_extract(_SUITE_ID_HPKE, b"", b"psk_id_hash", b"")
    info_hash = _labeled_extract(_SUITE_ID_HPKE, b"", b"info_hash", info)
    ks_context = b"\x00" + psk_id_hash + info_hash
    secret = _labeled_extract(_SUITE_ID_HPKE, shared_secret, b"secret", b"")
    key = _labeled_expand(_SUITE_ID_HPKE, secret, b"key", ks_context, _NK)
    base_nonce = _labeled_expand(_SUITE_ID_HPKE, secret, b"base_nonce", ks_context, _NN)
    return key, base_nonce


def derive_x25519_keypair(ikm: bytes) -> Tuple[X25519PrivateKey, bytes]:
    """RFC 9180 §7.1.3 DHKEM(X25519, HKDF-SHA256) DeriveKeyPair (for RFC test vectors)."""
    dkp_prk = _labeled_extract(_SUITE_ID_KEM, b"", b"dkp_prk", ikm)
    sk_bytes = _labeled_expand(_SUITE_ID_KEM, dkp_prk, b"sk", b"", 32)
    sk = X25519PrivateKey.from_private_bytes(sk_bytes)
    pk = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return sk, pk


def _dh_x25519(sk: X25519PrivateKey, peer_pub_bytes: bytes) -> bytes:
    if len(peer_pub_bytes) != 32:
        raise HpkeError("invalid x25519 key length")
    try:
        peer_pub = X25519PublicKey.from_public_bytes(peer_pub_bytes)
        dh = sk.exchange(peer_pub)
    except Exception as exc:
        raise HpkeError("x25519 exchange failed") from exc
    if len(dh) != 32 or not any(dh):
        raise HpkeError("low-order x25519 shared secret")
    return dh


def hpke_seal_base(
    pk_r: bytes,
    info: bytes,
    aad: bytes,
    plaintext: bytes,
    *,
    ephemeral_sk: Optional[X25519PrivateKey] = None,
) -> Tuple[bytes, bytes]:
    """Single-shot RFC 9180 HPKE Base Mode Seal (seq=0)."""
    if len(pk_r) != 32 or not any(pk_r):
        raise HpkeError("invalid recipient public key")
    sk_e = ephemeral_sk or X25519PrivateKey.generate()
    enc = sk_e.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    dh = _dh_x25519(sk_e, pk_r)
    shared_secret = _extract_and_expand(dh, enc + pk_r)
    key, nonce = _key_schedule_base(shared_secret, info)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return enc, ct


def hpke_open_base(
    enc: bytes,
    sk_r: X25519PrivateKey,
    info: bytes,
    aad: bytes,
    ciphertext: bytes,
) -> bytes:
    """Single-shot RFC 9180 HPKE Base Mode Open (seq=0)."""
    if len(enc) != 32 or not any(enc) or len(ciphertext) <= 16:
        raise HpkeError("invalid hpke ciphertext")
    pk_r = sk_r.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    dh = _dh_x25519(sk_r, enc)
    shared_secret = _extract_and_expand(dh, enc + pk_r)
    key, nonce = _key_schedule_base(shared_secret, info)
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise HpkeError("hpke authentication failed") from exc


# ── validation & domain helpers ──────────────────────────────────────────────

def validate_pubkey(value: Any) -> str:
    raw = b64url_decode(value, min_len=32, max_len=32)
    if not any(raw):
        raise HpkeError("all-zero public key")
    try:
        X25519PublicKey.from_public_bytes(raw)
    except Exception as exc:
        raise HpkeError("invalid x25519 public key") from exc
    return cast(str, value)


def validate_sealed_payload(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise HpkeError("notification_sealed must be an object")
    sealed = cast(Dict[str, Any], value)
    if set(sealed) != {"v", "alg", "enc", "ciphertext"}:
        raise HpkeError("unexpected notification_sealed keys")
    if sealed.get("v") != HPKE_VERSION or type(sealed.get("v")) is not int:
        raise HpkeError("unsupported notification_sealed version")
    if sealed.get("alg") != HPKE_ALG:
        raise HpkeError("unsupported notification_sealed algorithm")
    enc_b64 = validate_pubkey(sealed.get("enc"))
    ct_raw = b64url_decode(sealed.get("ciphertext"), min_len=17, max_len=MAX_SEALED_CIPHERTEXT_BYTES)
    return {
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "enc": enc_b64,
        "ciphertext": b64url_encode(ct_raw),
    }


def completion_aad(
    *,
    wait_id: str,
    origin: str,
    completion_id: str,
    outcome: str,
    result_ref: str,
) -> bytes:
    return canonical_json_bytes({
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "wait_id": wait_id,
        "phase": "terminal",
        "origin": origin,
        "completion_id": completion_id,
        "outcome": outcome,
        "result_ref": result_ref,
    })


def seal_completion_notification(
    *,
    pubkey_b64url: str,
    wait_id: str,
    origin: str,
    completion_id: str,
    outcome: str,
    result_ref: str,
    notification: Dict[str, str],
) -> Dict[str, Any]:
    pk_r = b64url_decode(validate_pubkey(pubkey_b64url), min_len=32, max_len=32)
    aad = completion_aad(
        wait_id=wait_id, origin=origin, completion_id=completion_id,
        outcome=outcome, result_ref=result_ref,
    )
    plaintext = canonical_json_bytes({
        "v": HPKE_VERSION,
        "wait_id": wait_id,
        "phase": "terminal",
        "origin": origin,
        "completion_id": completion_id,
        "outcome": outcome,
        "result_ref": result_ref,
        "notification": notification,
    })
    enc, ct = hpke_seal_base(pk_r, HPKE_INFO, aad, plaintext)
    return {
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "enc": b64url_encode(enc),
        "ciphertext": b64url_encode(ct),
    }


# ── per-wait completion private key wrapping (under K_conv or K_agent) ───────

def _conv_wrap_params(
    k_conv: bytes, *, user_id: str, conversation_id: str, origin: str, request_id: str, pubkey: str,
) -> Tuple[bytes, bytes]:
    scope = canonical_json_bytes([user_id, conversation_id, origin, request_id])
    wrap_key = hmac.digest(k_conv, _CONV_KEY_DOMAIN.encode("ascii") + b"\0" + scope, "sha256")
    aad = canonical_json_bytes([_CONV_KEY_DOMAIN, user_id, conversation_id, origin, request_id, pubkey])
    return wrap_key, aad


def _agent_wrap_params(
    k_agent: bytes,
    *,
    user_id: str,
    conversation_id: str,
    agent_id: str,
    binding_revision: str,
    key_revision: str,
    origin: str,
    request_id: str,
    pubkey: str,
) -> Tuple[bytes, bytes]:
    root = hmac.digest(k_agent, _AGENT_KEY_DOMAIN.encode("ascii"), "sha256")
    scope = canonical_json_bytes([user_id, conversation_id, agent_id, binding_revision, key_revision, origin, request_id])
    wrap_key = hmac.digest(root, scope, "sha256")
    aad = canonical_json_bytes([
        _AGENT_KEY_DOMAIN, user_id, conversation_id, agent_id, binding_revision, key_revision, origin, request_id, pubkey,
    ])
    return wrap_key, aad


def create_wrapped_completion_key(
    *,
    key: bytes,
    user_id: str,
    conversation_id: str,
    origin: str,
    request_id: str,
    agent_binding: Optional[Tuple[str, str, str]] = None,
) -> Tuple[str, str]:
    """Generate a fresh CSPRNG X25519 keypair and wrap skR under K_conv or K_agent."""
    sk = X25519PrivateKey.generate()
    sk_raw = sk.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    pk_raw = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    pubkey = b64url_encode(pk_raw)
    sk_b64 = b64url_encode(sk_raw)

    if agent_binding is not None:
        aid, bind_rev, key_rev = agent_binding
        wrap_key, aad = _agent_wrap_params(
            key,
            user_id=user_id, conversation_id=conversation_id,
            agent_id=aid, binding_revision=bind_rev, key_revision=key_rev,
            origin=origin, request_id=request_id, pubkey=pubkey,
        )
        envelope: Dict[str, Any] = {
            "v": HPKE_VERSION,
            "purpose": _AGENT_KEY_PURPOSE,
            "alg": HPKE_ALG,
            "userId": user_id,
            "conversationId": conversation_id,
            "agentId": aid,
            "agentBindingRevision": bind_rev,
            "agentKeyRevision": key_rev,
            "origin": origin,
            "requestId": request_id,
            "pubkey": pubkey,
            "sk": sk_b64,
        }
    else:
        wrap_key, aad = _conv_wrap_params(
            key,
            user_id=user_id, conversation_id=conversation_id,
            origin=origin, request_id=request_id, pubkey=pubkey,
        )
        envelope = {
            "v": HPKE_VERSION,
            "purpose": _CONV_KEY_PURPOSE,
            "alg": HPKE_ALG,
            "userId": user_id,
            "conversationId": conversation_id,
            "origin": origin,
            "requestId": request_id,
            "pubkey": pubkey,
            "sk": sk_b64,
        }

    nonce = os.urandom(12)
    ct = AESGCM(wrap_key).encrypt(nonce, canonical_json_bytes(envelope), aad)
    return pubkey, base64.b64encode(nonce + ct).decode("ascii")


def unwrap_completion_key(
    key_ciphertext_b64: str,
    *,
    key: bytes,
    user_id: str,
    conversation_id: str,
    origin: str,
    request_id: str,
    expected_pubkey: str,
    agent_binding: Optional[Tuple[str, str, str]] = None,
) -> X25519PrivateKey:
    """Unwrap skR and strictly verify all context bindings and public-key correspondence."""
    if len(key_ciphertext_b64) > MAX_KEY_CIPHERTEXT_B64_LEN:
        raise HpkeError("invalid wrapped key ciphertext")
    expected_pubkey = validate_pubkey(expected_pubkey)
    try:
        raw = base64.b64decode(key_ciphertext_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise HpkeError("invalid wrapped key base64") from exc
    if len(raw) <= 28 or base64.b64encode(raw).decode("ascii") != key_ciphertext_b64:
        raise HpkeError("non-canonical wrapped key")
    nonce, ct = raw[:12], raw[12:]

    if agent_binding is not None:
        aid, bind_rev, key_rev = agent_binding
        wrap_key, aad = _agent_wrap_params(
            key,
            user_id=user_id, conversation_id=conversation_id,
            agent_id=aid, binding_revision=bind_rev, key_revision=key_rev,
            origin=origin, request_id=request_id, pubkey=expected_pubkey,
        )
        expected_purpose = _AGENT_KEY_PURPOSE
    else:
        wrap_key, aad = _conv_wrap_params(
            key,
            user_id=user_id, conversation_id=conversation_id,
            origin=origin, request_id=request_id, pubkey=expected_pubkey,
        )
        expected_purpose = _CONV_KEY_PURPOSE

    try:
        plain = AESGCM(wrap_key).decrypt(nonce, ct, aad)
        envelope = json.loads(plain.decode("utf-8"))
    except (InvalidTag, ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise HpkeError("wrapped key decryption failed") from exc
    if not isinstance(envelope, dict):
        raise HpkeError("invalid wrapped key payload")
    env = cast(Dict[str, Any], envelope)
    if (env.get("v") != HPKE_VERSION or type(env.get("v")) is not int
            or env.get("purpose") != expected_purpose
            or env.get("alg") != HPKE_ALG
            or env.get("userId") != user_id
            or env.get("conversationId") != conversation_id
            or env.get("origin") != origin
            or env.get("requestId") != request_id
            or env.get("pubkey") != expected_pubkey):
        raise HpkeError("wrapped key binding mismatch")
    if agent_binding is not None:
        aid, bind_rev, key_rev = agent_binding
        if (env.get("agentId") != aid
                or env.get("agentBindingRevision") != bind_rev
                or env.get("agentKeyRevision") != key_rev):
            raise HpkeError("wrapped key agent binding mismatch")
    sk_raw = b64url_decode(env.get("sk"), min_len=32, max_len=32)
    sk = X25519PrivateKey.from_private_bytes(sk_raw)
    derived_pub = b64url_encode(
        sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    if not hmac.compare_digest(derived_pub, expected_pubkey):
        raise HpkeError("wrapped private key does not match public key")
    return sk


def open_completion_notification_raw(
    *,
    sealed: Dict[str, Any],
    key_ciphertext_b64: str,
    key: bytes,
    user_id: str,
    conversation_id: str,
    wait_id: str,
    origin: str,
    request_id: str,
    completion_id: str,
    outcome: str,
    result_ref: str,
    agent_binding: Optional[Tuple[str, str, str]] = None,
) -> Dict[str, Any]:
    """Unwrap skR, HPKE-open sealed payload, verify all bindings, and return raw notification dict."""
    pubkey = validate_pubkey(sealed.get("pubkey"))
    validated = validate_sealed_payload({
        "v": sealed.get("v"),
        "alg": sealed.get("alg"),
        "enc": sealed.get("enc"),
        "ciphertext": sealed.get("ciphertext"),
    })
    sk_r = unwrap_completion_key(
        key_ciphertext_b64,
        key=key,
        user_id=user_id,
        conversation_id=conversation_id,
        origin=origin,
        request_id=request_id,
        expected_pubkey=pubkey,
        agent_binding=agent_binding,
    )
    aad = completion_aad(
        wait_id=wait_id, origin=origin, completion_id=completion_id,
        outcome=outcome, result_ref=result_ref,
    )
    enc = b64url_decode(validated["enc"], min_len=32, max_len=32)
    ct = b64url_decode(validated["ciphertext"], min_len=17, max_len=MAX_SEALED_CIPHERTEXT_BYTES)
    plain = hpke_open_base(enc, sk_r, HPKE_INFO, aad, ct)
    try:
        parsed = json.loads(plain.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise HpkeError("invalid decrypted notification JSON") from exc
    if not isinstance(parsed, dict):
        raise HpkeError("decrypted notification must be a JSON object")
    body = cast(Dict[str, Any], parsed)
    if (body.get("v") != HPKE_VERSION or type(body.get("v")) is not int
            or body.get("wait_id") != wait_id
            or body.get("phase") != "terminal"
            or body.get("origin") != origin
            or body.get("completion_id") != completion_id
            or body.get("outcome") != outcome
            or body.get("result_ref") != result_ref):
        raise HpkeError("decrypted notification binding mismatch")
    notification = body.get("notification")
    if not isinstance(notification, dict):
        raise HpkeError("missing notification object")
    return cast(Dict[str, Any], notification)
