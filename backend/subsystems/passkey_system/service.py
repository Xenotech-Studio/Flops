"""Business logic and cryptographic verification for Flops Passkeys E2EE sync.

All cryptographic primitives come from standard ``cryptography`` (Ed25519) and
``hashlib`` (SHA-256). No custom crypto protocols are invented here.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
from typing import Any, Dict, List, Optional, Tuple, cast

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import data

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,128}$")
VAULT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
CREDENTIAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,180}$")
NONCE_HEADER_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

MAX_CLOCK_SKEW_SECONDS = 300
PAIRING_TTL_SECONDS = 15 * 60
MAX_CIPHERTEXT_BYTES = 64 * 1024
MAX_RECORDS_PER_USER = 5000


class PasskeyServiceError(Exception):
    def __init__(self, status_code: int, code: str, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.extra = extra or {}


def _b64_decode_exact(raw: Any, expected_len: int, field: str) -> bytes:
    if not isinstance(raw, str) or not raw:
        raise PasskeyServiceError(400, f"invalid_{field}")
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise PasskeyServiceError(400, f"invalid_{field}") from exc
    if len(decoded) != expected_len:
        raise PasskeyServiceError(400, f"invalid_{field}")
    return decoded


def _b64_decode_bounded(raw: Any, min_len: int, max_len: int, field: str) -> bytes:
    if not isinstance(raw, str) or not raw:
        raise PasskeyServiceError(400, f"invalid_{field}")
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise PasskeyServiceError(400, f"invalid_{field}") from exc
    if len(decoded) < min_len or len(decoded) > max_len:
        raise PasskeyServiceError(400, f"invalid_{field}")
    return decoded


def _clean_label(value: Any, max_len: int = 80) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    s = "".join(ch for ch in s if ch >= " " and ch != "\x7f")
    return s[:max_len]


def _validate_device_id(value: Any) -> str:
    s = str(value or "").strip()
    if not DEVICE_ID_RE.match(s):
        raise PasskeyServiceError(400, "invalid_device_id")
    return s


def _validate_vault_id(value: Any) -> str:
    s = str(value or "").strip()
    if not VAULT_ID_RE.match(s):
        raise PasskeyServiceError(400, "invalid_vault_id")
    return s


def _validate_credential_id(value: Any) -> str:
    s = str(value or "").strip()
    if not CREDENTIAL_ID_RE.match(s):
        raise PasskeyServiceError(400, "invalid_credential_id")
    return s


def compute_key_fingerprint(sign_pub_b64: str, enc_pub_b64: str) -> str:
    sign_raw = _b64_decode_exact(sign_pub_b64, 32, "sign_pub_key")
    enc_raw = _b64_decode_exact(enc_pub_b64, 32, "enc_pub_key")
    return hashlib.sha256(b"flops-device-key-v1:" + sign_raw + enc_raw).hexdigest()


def compute_pairing_code(
    *,
    user_id: str,
    vault_id: str,
    device_id: str,
    sign_pub_b64: str,
    enc_pub_b64: str,
) -> str:
    digest = hashlib.sha256(
        f"flops-passkey-pair-v1\n{user_id}\n{vault_id}\n{device_id}\n{sign_pub_b64}\n{enc_pub_b64}".encode(
            "utf-8"
        )
    ).digest()
    num = int.from_bytes(digest[:4], "big") % 1_000_000
    return f"{num // 1000:03d}-{num % 1000:03d}"


def _verify_ed25519(sign_pub_b64: str, signature_b64: str, message: bytes, error_code: str) -> None:
    pub_bytes = _b64_decode_exact(sign_pub_b64, 32, "sign_pub_key")
    sig_bytes = _b64_decode_exact(signature_b64, 64, "signature")
    try:
        pub = Ed25519PublicKey.from_public_bytes(pub_bytes)
        pub.verify(sig_bytes, message)
    except (InvalidSignature, ValueError) as exc:
        raise PasskeyServiceError(403, error_code) from exc


def canonical_request_message(
    *,
    method: str,
    path: str,
    user_id: str,
    device_id: str,
    timestamp: str,
    nonce: str,
    raw_body: bytes,
) -> bytes:
    body_hash = hashlib.sha256(raw_body).hexdigest()
    return (
        f"flops-passkey-req-v1\n{method.upper()}\n{path}\n{user_id}\n{device_id}\n{timestamp}\n{nonce}\n{body_hash}"
    ).encode("utf-8")


def canonical_envelope_message(
    *,
    user_id: str,
    vault_id: str,
    key_epoch: int,
    wrapped_by_device_id: str,
    target_device_id: str,
    target_sign_pub_key: str,
    target_enc_pub_key: str,
    ephemeral_pub_key: str,
    nonce: str,
    ciphertext: str,
    tag: str,
) -> bytes:
    return (
        f"flops-passkey-envelope-v1\n{user_id}\n{vault_id}\n{key_epoch}\n"
        f"{wrapped_by_device_id}\n{target_device_id}\n{target_sign_pub_key}\n{target_enc_pub_key}\n"
        f"{ephemeral_pub_key}\n{nonce}\n{ciphertext}\n{tag}"
    ).encode("utf-8")


def verify_signed_device_request(
    *,
    user_id: str,
    method: str,
    path: str,
    raw_body: bytes,
    device_id_header: Optional[str],
    timestamp_header: Optional[str],
    nonce_header: Optional[str],
    signature_header: Optional[str],
    require_trusted: bool = True,
    declared_sign_pub_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify cryptographic Ed25519 proof-of-possession for a device request.

    Never trusts ``device_id`` alone: verifies signature against the registered
    ``sign_pub_key`` (or ``declared_sign_pub_key`` during initial enrollment / vault reset),
    timestamp skew window, and single-use replay nonce.
    """
    device_id = _validate_device_id(device_id_header)
    ts_str = str(timestamp_header or "").strip()
    if not ts_str.isdigit():
        raise PasskeyServiceError(401, "invalid_device_timestamp")
    ts_val = int(ts_str)
    if abs(time.time() - ts_val) > MAX_CLOCK_SKEW_SECONDS:
        raise PasskeyServiceError(401, "device_timestamp_expired")
    nonce = str(nonce_header or "").strip()
    if not NONCE_HEADER_RE.match(nonce):
        raise PasskeyServiceError(401, "invalid_device_nonce")
    sig = str(signature_header or "").strip()
    if not sig:
        raise PasskeyServiceError(401, "missing_device_signature")

    device = data.get_device(user_id, device_id)
    if require_trusted:
        if device is None:
            raise PasskeyServiceError(403, "device_not_registered")
        if device["status"] != "trusted":
            raise PasskeyServiceError(403, "device_not_trusted")
        verify_pub = str(device["sign_pub_key"])
    else:
        if declared_sign_pub_key is None:
            raise PasskeyServiceError(400, "invalid_sign_pub_key")
        verify_pub = declared_sign_pub_key

    msg = canonical_request_message(
        method=method,
        path=path,
        user_id=user_id,
        device_id=device_id,
        timestamp=ts_str,
        nonce=nonce,
        raw_body=raw_body,
    )
    _verify_ed25519(verify_pub, sig, msg, "invalid_device_signature")

    if not data.consume_nonce(user_id, device_id, nonce):
        raise PasskeyServiceError(401, "replay_detected")

    return {
        "device_id": device_id,
        "device": device,
        "sign_pub_key": verify_pub,
    }


def _public_device_view(dev: Dict[str, Any]) -> Dict[str, Any]:
    now = time.time()
    status = str(dev["status"])
    exp = dev.get("pairing_expires_at")
    expired = status == "pending" and exp is not None and float(exp) <= now
    return {
        "device_id": dev["device_id"],
        "device_name": dev["device_name"],
        "platform": dev["platform"],
        "sign_pub_key": dev["sign_pub_key"],
        "enc_pub_key": dev["enc_pub_key"],
        "key_fingerprint": dev["key_fingerprint"],
        "status": "expired" if expired else status,
        "vault_id": dev["vault_id"],
        "pairing_code": "" if expired else dev["pairing_code"],
        "pairing_expires_at": dev["pairing_expires_at"],
        "approved_by_device_id": dev["approved_by_device_id"],
        "approved_at": dev["approved_at"],
        "revoked_by_device_id": dev["revoked_by_device_id"],
        "revoked_at": dev["revoked_at"],
        "created_at": dev["created_at"],
        "updated_at": dev["updated_at"],
    }


def get_status(user_id: str, *, current_device_id: Optional[str] = None) -> Dict[str, Any]:
    vault = data.get_vault(user_id)
    devices = [_public_device_view(d) for d in data.list_devices(user_id)]
    trusted_count = sum(1 for d in devices if d["status"] == "trusted")
    pending_count = sum(1 for d in devices if d["status"] == "pending")
    record_count = data.count_records(user_id, include_deleted=False)
    current_device = None
    if current_device_id:
        for d in devices:
            if d["device_id"] == current_device_id:
                current_device = d
                break
    return {
        "ok": True,
        "vault": {
            "exists": vault is not None and trusted_count > 0,
            "vault_id": vault["vault_id"] if vault else None,
            "key_epoch": vault["key_epoch"] if vault else 0,
            "trusted_device_count": trusted_count,
            "pending_device_count": pending_count,
            "record_count": record_count,
        },
        "current_device": current_device,
        "devices": devices,
    }


def enroll_device(
    *,
    user_id: str,
    body: Dict[str, Any],
    signed_device_id: str,
) -> Dict[str, Any]:
    device_id = _validate_device_id(body.get("device_id"))
    if device_id != signed_device_id:
        raise PasskeyServiceError(403, "device_id_mismatch")
    device_name = _clean_label(body.get("device_name"), 80) or device_id
    platform = _clean_label(body.get("platform"), 32) or "unknown"
    sign_pub_key = str(body.get("sign_pub_key") or "").strip()
    enc_pub_key = str(body.get("enc_pub_key") or "").strip()
    fingerprint = compute_key_fingerprint(sign_pub_key, enc_pub_key)

    existing = data.get_device(user_id, device_id)
    if existing is not None:
        if existing["status"] == "trusted":
            if existing["sign_pub_key"] != sign_pub_key or existing["enc_pub_key"] != enc_pub_key:
                raise PasskeyServiceError(409, "device_key_mismatch")
            vault = data.get_vault(user_id)
            return {
                "ok": True,
                "status": "trusted",
                "bootstrapped": False,
                "vault": vault,
                "device": _public_device_view(existing),
            }
        if existing["status"] == "revoked":
            if existing["sign_pub_key"] == sign_pub_key or existing["enc_pub_key"] == enc_pub_key:
                raise PasskeyServiceError(409, "revoked_key_cannot_reenroll")

    vault = data.get_vault(user_id)
    trusted_devices = [d for d in data.list_devices(user_id) if d["status"] == "trusted"]
    if not trusted_devices:
        raw_vault_id = body.get("bootstrap_vault_id")
        vault_id = _validate_vault_id(raw_vault_id)
        boot_vault, boot_dev = data.bootstrap_vault_and_device(
            user_id=user_id,
            vault_id=vault_id,
            device_id=device_id,
            device_name=device_name,
            platform=platform,
            sign_pub_key=sign_pub_key,
            enc_pub_key=enc_pub_key,
            key_fingerprint=fingerprint,
        )
        if boot_vault is not None and boot_dev is not None:
            return {
                "ok": True,
                "status": "trusted",
                "bootstrapped": True,
                "vault": boot_vault,
                "device": _public_device_view(boot_dev),
            }
        # Race: another device bootstrapped concurrently; fall through to pending enrollment.
        vault = data.get_vault(user_id)

    assert vault is not None
    vault_id = str(vault["vault_id"])
    pairing_code = compute_pairing_code(
        user_id=user_id,
        vault_id=vault_id,
        device_id=device_id,
        sign_pub_b64=sign_pub_key,
        enc_pub_b64=enc_pub_key,
    )
    pending_dev = data.upsert_pending_device(
        user_id=user_id,
        vault_id=vault_id,
        device_id=device_id,
        device_name=device_name,
        platform=platform,
        sign_pub_key=sign_pub_key,
        enc_pub_key=enc_pub_key,
        key_fingerprint=fingerprint,
        pairing_code=pairing_code,
        pairing_expires_at=time.time() + PAIRING_TTL_SECONDS,
    )
    return {
        "ok": True,
        "status": "pending",
        "bootstrapped": False,
        "vault": vault,
        "device": _public_device_view(pending_dev),
    }


def _validate_envelope_fields(env: Dict[str, Any]) -> Tuple[str, str, str, str, str]:
    ephemeral_pub_key = str(env.get("ephemeral_pub_key") or "").strip()
    nonce = str(env.get("nonce") or "").strip()
    ciphertext = str(env.get("ciphertext") or "").strip()
    tag = str(env.get("tag") or "").strip()
    signature = str(env.get("signature") or "").strip()
    _b64_decode_exact(ephemeral_pub_key, 32, "ephemeral_pub_key")
    _b64_decode_exact(nonce, 12, "nonce")
    _b64_decode_bounded(ciphertext, 16, 4096, "ciphertext")
    _b64_decode_exact(tag, 16, "tag")
    _b64_decode_exact(signature, 64, "signature")
    return ephemeral_pub_key, nonce, ciphertext, tag, signature


def approve_device(
    *,
    user_id: str,
    target_device_id: str,
    approver_device: Dict[str, Any],
    body: Dict[str, Any],
) -> Dict[str, Any]:
    target_id = _validate_device_id(target_device_id)
    approver_id = str(approver_device["device_id"])
    vault = data.get_vault(user_id)
    if vault is None:
        raise PasskeyServiceError(404, "vault_not_found")
    vault_id = _validate_vault_id(body.get("vault_id"))
    key_epoch = int(body.get("key_epoch") or 0)
    if vault_id != str(vault["vault_id"]) or key_epoch != int(vault["key_epoch"]):
        raise PasskeyServiceError(409, "epoch_mismatch", {"vault": vault})

    target = data.get_device(user_id, target_id)
    if target is None:
        raise PasskeyServiceError(404, "target_device_not_found")
    if target["status"] != "pending":
        raise PasskeyServiceError(409, "target_device_not_pending")
    exp = target.get("pairing_expires_at")
    if exp is not None and float(exp) <= time.time():
        raise PasskeyServiceError(410, "pairing_expired")

    target_sign_pub = str(body.get("target_sign_pub_key") or "").strip()
    target_enc_pub = str(body.get("target_enc_pub_key") or "").strip()
    if target_sign_pub != str(target["sign_pub_key"]) or target_enc_pub != str(target["enc_pub_key"]):
        raise PasskeyServiceError(409, "target_key_mismatch")

    ephemeral_pub_key, nonce, ciphertext, tag, signature = _validate_envelope_fields(body)
    msg = canonical_envelope_message(
        user_id=user_id,
        vault_id=vault_id,
        key_epoch=key_epoch,
        wrapped_by_device_id=approver_id,
        target_device_id=target_id,
        target_sign_pub_key=target_sign_pub,
        target_enc_pub_key=target_enc_pub,
        ephemeral_pub_key=ephemeral_pub_key,
        nonce=nonce,
        ciphertext=ciphertext,
        tag=tag,
    )
    _verify_ed25519(str(approver_device["sign_pub_key"]), signature, msg, "invalid_approval_signature")

    approved = data.approve_pending_device(
        user_id=user_id,
        vault_id=vault_id,
        key_epoch=key_epoch,
        target_device_id=target_id,
        approver_device_id=approver_id,
        ephemeral_pub_key=ephemeral_pub_key,
        nonce=nonce,
        ciphertext=ciphertext,
        tag=tag,
        signature=signature,
    )
    if approved is None:
        raise PasskeyServiceError(409, "target_device_not_pending")
    return {
        "ok": True,
        "vault": vault,
        "device": _public_device_view(approved),
    }


def get_device_envelope(*, user_id: str, device_id: str) -> Dict[str, Any]:
    vault = data.get_vault(user_id)
    if vault is None:
        raise PasskeyServiceError(404, "vault_not_found")
    env = data.get_latest_device_envelope(user_id, device_id)
    if env is None:
        return {"ok": True, "vault": vault, "envelope": None}
    wrapper = data.get_device(user_id, str(env["wrapped_by_device_id"]))
    return {
        "ok": True,
        "vault": vault,
        "envelope": {
            **env,
            "wrapped_by_sign_pub_key": str(wrapper["sign_pub_key"]) if wrapper else "",
        },
    }


def revoke_device(
    *,
    user_id: str,
    target_device_id: str,
    revoker_device: Dict[str, Any],
    body: Dict[str, Any],
) -> Dict[str, Any]:
    target_id = _validate_device_id(target_device_id)
    revoker_id = str(revoker_device["device_id"])
    vault = data.get_vault(user_id)
    if vault is None:
        raise PasskeyServiceError(404, "vault_not_found")
    vault_id = str(vault["vault_id"])
    current_epoch = int(vault["key_epoch"])

    target = data.get_device(user_id, target_id)
    if target is None:
        raise PasskeyServiceError(404, "target_device_not_found")

    raw_new_epoch = body.get("new_key_epoch")
    new_key_epoch: Optional[int] = None
    validated_envelopes: List[Dict[str, Any]] = []
    validated_records: List[Dict[str, Any]] = []

    if raw_new_epoch is not None:
        new_key_epoch = int(raw_new_epoch)
        if new_key_epoch != current_epoch + 1:
            raise PasskeyServiceError(409, "epoch_mismatch", {"vault": vault})
        if str(body.get("vault_id") or "") != vault_id:
            raise PasskeyServiceError(409, "epoch_mismatch", {"vault": vault})

        surviving_trusted = {
            str(d["device_id"]): d
            for d in data.list_devices(user_id)
            if d["status"] == "trusted" and str(d["device_id"]) != target_id
        }
        raw_envs = body.get("envelopes")
        if not isinstance(raw_envs, list):
            raise PasskeyServiceError(400, "invalid_envelopes")
        seen_devices: set[str] = set()
        for item in cast(List[Any], raw_envs):
            if not isinstance(item, dict):
                raise PasskeyServiceError(400, "invalid_envelopes")
            env_dict = cast(Dict[str, Any], item)
            did = _validate_device_id(env_dict.get("device_id"))
            if did not in surviving_trusted or did in seen_devices:
                raise PasskeyServiceError(400, "invalid_envelope_target")
            ephemeral_pub_key, nonce, ciphertext, tag, signature = _validate_envelope_fields(env_dict)
            surv = surviving_trusted[did]
            msg = canonical_envelope_message(
                user_id=user_id,
                vault_id=vault_id,
                key_epoch=new_key_epoch,
                wrapped_by_device_id=revoker_id,
                target_device_id=did,
                target_sign_pub_key=str(surv["sign_pub_key"]),
                target_enc_pub_key=str(surv["enc_pub_key"]),
                ephemeral_pub_key=ephemeral_pub_key,
                nonce=nonce,
                ciphertext=ciphertext,
                tag=tag,
            )
            _verify_ed25519(str(revoker_device["sign_pub_key"]), signature, msg, "invalid_envelope_signature")
            seen_devices.add(did)
            validated_envelopes.append(
                {
                    "device_id": did,
                    "ephemeral_pub_key": ephemeral_pub_key,
                    "nonce": nonce,
                    "ciphertext": ciphertext,
                    "tag": tag,
                    "signature": signature,
                }
            )
        # Every surviving other trusted device must receive a rotated envelope.
        required_others = {did for did in surviving_trusted if did != revoker_id}
        if not required_others.issubset(seen_devices):
            raise PasskeyServiceError(400, "missing_surviving_device_envelopes")

        existing_records = {r["credential_id"]: r for r in data.list_records(user_id)}
        raw_recs = body.get("reencrypted_records")
        if not isinstance(raw_recs, list):
            raise PasskeyServiceError(400, "invalid_reencrypted_records")
        seen_recs: set[str] = set()
        for item in cast(List[Any], raw_recs):
            if not isinstance(item, dict):
                raise PasskeyServiceError(400, "invalid_reencrypted_records")
            rec_dict = cast(Dict[str, Any], item)
            cid = _validate_credential_id(rec_dict.get("credential_id"))
            if cid not in existing_records or cid in seen_recs:
                raise PasskeyServiceError(409, "reencryption_record_mismatch")
            nonce_r = str(rec_dict.get("nonce") or "").strip()
            ct_r = str(rec_dict.get("ciphertext") or "").strip()
            tag_r = str(rec_dict.get("tag") or "").strip()
            _b64_decode_exact(nonce_r, 12, "nonce")
            _b64_decode_bounded(ct_r, 1, MAX_CIPHERTEXT_BYTES, "ciphertext")
            _b64_decode_exact(tag_r, 16, "tag")
            seen_recs.add(cid)
            validated_records.append(
                {
                    "credential_id": cid,
                    "deleted": bool(rec_dict.get("deleted")),
                    "nonce": nonce_r,
                    "ciphertext": ct_r,
                    "tag": tag_r,
                }
            )
        if set(existing_records.keys()) != seen_recs:
            raise PasskeyServiceError(409, "reencryption_record_mismatch")

    next_vault, revoked_dev = data.revoke_device_atomic(
        user_id=user_id,
        target_device_id=target_id,
        revoker_device_id=revoker_id,
        expected_vault_id=vault_id,
        expected_key_epoch=current_epoch,
        new_key_epoch=new_key_epoch,
        envelopes=validated_envelopes,
        reencrypted_records=validated_records,
    )
    if next_vault is None or revoked_dev is None:
        raise PasskeyServiceError(409, "epoch_mismatch")
    return {
        "ok": True,
        "vault": next_vault,
        "device": _public_device_view(revoked_dev),
    }


def list_records(user_id: str) -> Dict[str, Any]:
    vault = data.get_vault(user_id)
    if vault is None:
        raise PasskeyServiceError(404, "vault_not_found")
    records = data.list_records(user_id)
    return {
        "ok": True,
        "vault": vault,
        "records": records,
    }


def put_record(
    *,
    user_id: str,
    credential_id: str,
    device_id: str,
    body: Dict[str, Any],
) -> Dict[str, Any]:
    cid = _validate_credential_id(credential_id)
    vault_id = _validate_vault_id(body.get("vault_id"))
    key_epoch = int(body.get("key_epoch") or 0)
    expected_revision = int(body.get("expected_revision") or 0)
    if key_epoch < 1 or expected_revision < 0:
        raise PasskeyServiceError(400, "invalid_record_version")
    deleted = bool(body.get("deleted"))
    nonce = str(body.get("nonce") or "").strip()
    ciphertext = str(body.get("ciphertext") or "").strip()
    tag = str(body.get("tag") or "").strip()
    _b64_decode_exact(nonce, 12, "nonce")
    _b64_decode_bounded(ciphertext, 1, MAX_CIPHERTEXT_BYTES, "ciphertext")
    _b64_decode_exact(tag, 16, "tag")

    if expected_revision == 0 and data.count_records(user_id, include_deleted=True) >= MAX_RECORDS_PER_USER:
        raise PasskeyServiceError(400, "record_limit_exceeded")

    outcome, record = data.put_record_cas(
        user_id=user_id,
        credential_id=cid,
        vault_id=vault_id,
        key_epoch=key_epoch,
        expected_revision=expected_revision,
        deleted=deleted,
        nonce=nonce,
        ciphertext=ciphertext,
        tag=tag,
        device_id=device_id,
    )
    if outcome == "epoch_mismatch":
        raise PasskeyServiceError(409, "epoch_mismatch", {"vault": data.get_vault(user_id)})
    if outcome == "revision_conflict":
        raise PasskeyServiceError(409, "revision_conflict", {"current_record": record})
    return {"ok": True, "record": record}


def reset_vault(
    *,
    user_id: str,
    body: Dict[str, Any],
    signed_device_id: str,
) -> Dict[str, Any]:
    if body.get("confirm_reset") is not True:
        raise PasskeyServiceError(400, "confirm_reset_required")
    device_id = _validate_device_id(body.get("device_id"))
    if device_id != signed_device_id:
        raise PasskeyServiceError(403, "device_id_mismatch")
    new_vault_id = _validate_vault_id(body.get("new_vault_id"))
    device_name = _clean_label(body.get("device_name"), 80) or device_id
    platform = _clean_label(body.get("platform"), 32) or "unknown"
    sign_pub_key = str(body.get("sign_pub_key") or "").strip()
    enc_pub_key = str(body.get("enc_pub_key") or "").strip()
    fingerprint = compute_key_fingerprint(sign_pub_key, enc_pub_key)

    vault, dev = data.reset_vault_atomic(
        user_id=user_id,
        new_vault_id=new_vault_id,
        device_id=device_id,
        device_name=device_name,
        platform=platform,
        sign_pub_key=sign_pub_key,
        enc_pub_key=enc_pub_key,
        key_fingerprint=fingerprint,
    )
    return {
        "ok": True,
        "vault": vault,
        "device": _public_device_view(dev),
    }
