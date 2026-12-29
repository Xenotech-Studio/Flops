"""Isolated tests for backend.subsystems.passkey_system (E2EE vault & trusted-device sync)."""
from __future__ import annotations

import base64
import json
import os
import time
import uuid
from typing import Any, Dict, Tuple

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import FastAPI
from fastapi.testclient import TestClient

from subsystems.auth_system.current_user import get_current_user_id
from subsystems.passkey_system import router as passkey_router
from subsystems.passkey_system.service import canonical_envelope_message, canonical_request_message


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


class SyntheticDevice:
    def __init__(self, device_id: str, name: str, platform: str = "darwin") -> None:
        self.device_id = device_id
        self.name = name
        self.platform = platform
        self.sign_priv = Ed25519PrivateKey.generate()
        self.enc_priv = X25519PrivateKey.generate()
        self.sign_pub_b64 = _b64(
            self.sign_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        self.enc_pub_b64 = _b64(
            self.enc_priv.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )

    def sign_headers(
        self,
        *,
        user_id: str,
        method: str,
        path: str,
        body_bytes: bytes = b"",
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> Dict[str, str]:
        ts = str(int(time.time()) if timestamp is None else timestamp)
        nc = nonce or uuid.uuid4().hex
        msg = canonical_request_message(
            method=method,
            path=path,
            user_id=user_id,
            device_id=self.device_id,
            timestamp=ts,
            nonce=nc,
            raw_body=body_bytes,
        )
        sig = _b64(self.sign_priv.sign(msg))
        return {
            "X-Flops-Passkey-Device-Id": self.device_id,
            "X-Flops-Passkey-Timestamp": ts,
            "X-Flops-Passkey-Nonce": nc,
            "X-Flops-Passkey-Signature": sig,
        }

    def wrap_vault_key(
        self,
        *,
        user_id: str,
        vault_id: str,
        key_epoch: int,
        vault_key: bytes,
        target: "SyntheticDevice",
    ) -> Dict[str, Any]:
        eph_priv = X25519PrivateKey.generate()
        eph_pub_raw = eph_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        target_enc_pub = X25519PublicKey.from_public_bytes(base64.b64decode(target.enc_pub_b64))
        shared = eph_priv.exchange(target_enc_pub)
        wrap_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=f"flops-passkey-wrap-v1:{user_id}:{vault_id}:{key_epoch}:{target.device_id}".encode("utf-8"),
        ).derive(shared)
        nonce = os.urandom(12)
        aad = f"{user_id}:{vault_id}:{key_epoch}:{self.device_id}:{target.device_id}".encode("utf-8")
        ct_and_tag = AESGCM(wrap_key).encrypt(nonce, vault_key, aad)
        ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
        eph_b64, nonce_b64, ct_b64, tag_b64 = _b64(eph_pub_raw), _b64(nonce), _b64(ct), _b64(tag)
        sig_msg = canonical_envelope_message(
            user_id=user_id,
            vault_id=vault_id,
            key_epoch=key_epoch,
            wrapped_by_device_id=self.device_id,
            target_device_id=target.device_id,
            target_sign_pub_key=target.sign_pub_b64,
            target_enc_pub_key=target.enc_pub_b64,
            ephemeral_pub_key=eph_b64,
            nonce=nonce_b64,
            ciphertext=ct_b64,
            tag=tag_b64,
        )
        sig_b64 = _b64(self.sign_priv.sign(sig_msg))
        return {
            "device_id": target.device_id,
            "vault_id": vault_id,
            "key_epoch": key_epoch,
            "target_sign_pub_key": target.sign_pub_b64,
            "target_enc_pub_key": target.enc_pub_b64,
            "ephemeral_pub_key": eph_b64,
            "nonce": nonce_b64,
            "ciphertext": ct_b64,
            "tag": tag_b64,
            "signature": sig_b64,
        }

    def unwrap_vault_key(self, *, user_id: str, envelope: Dict[str, Any]) -> bytes:
        eph_pub = X25519PublicKey.from_public_bytes(base64.b64decode(envelope["ephemeral_pub_key"]))
        shared = self.enc_priv.exchange(eph_pub)
        wrap_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=(
                f"flops-passkey-wrap-v1:{user_id}:{envelope['vault_id']}:"
                f"{envelope['key_epoch']}:{self.device_id}"
            ).encode("utf-8"),
        ).derive(shared)
        nonce = base64.b64decode(envelope["nonce"])
        ct = base64.b64decode(envelope["ciphertext"])
        tag = base64.b64decode(envelope["tag"])
        aad = (
            f"{user_id}:{envelope['vault_id']}:{envelope['key_epoch']}:"
            f"{envelope['wrapped_by_device_id']}:{self.device_id}"
        ).encode("utf-8")
        return AESGCM(wrap_key).decrypt(nonce, ct + tag, aad)


def _seal_record(vault_key: bytes, vault_id: str, key_epoch: int, cred_id: str, payload: Dict[str, Any]) -> Dict[str, str]:
    nonce = os.urandom(12)
    aad = json.dumps([1, vault_id, key_epoch, cred_id]).encode("utf-8")
    ct_and_tag = AESGCM(vault_key).encrypt(nonce, json.dumps(payload).encode("utf-8"), aad)
    return {
        "nonce": _b64(nonce),
        "ciphertext": _b64(ct_and_tag[:-16]),
        "tag": _b64(ct_and_tag[-16:]),
    }


def _open_record(vault_key: bytes, vault_id: str, key_epoch: int, cred_id: str, rec: Dict[str, Any]) -> Dict[str, Any]:
    aad = json.dumps([1, vault_id, key_epoch, cred_id]).encode("utf-8")
    raw = AESGCM(vault_key).decrypt(
        base64.b64decode(rec["nonce"]),
        base64.b64decode(rec["ciphertext"]) + base64.b64decode(rec["tag"]),
        aad,
    )
    return json.loads(raw.decode("utf-8"))


def _make_client() -> Tuple[TestClient, Dict[str, str]]:
    app = FastAPI()
    app.include_router(passkey_router)
    active = {"user_id": f"pk_test_user_{uuid.uuid4().hex[:10]}"}
    app.dependency_overrides[get_current_user_id] = lambda: active["user_id"]
    return TestClient(app), active


def _send(
    client: TestClient,
    dev: SyntheticDevice,
    user_id: str,
    method: str,
    path: str,
    payload: Dict[str, Any] | None = None,
):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else b""
    headers = dev.sign_headers(user_id=user_id, method=method, path=path, body_bytes=raw)
    if payload is not None:
        headers["Content-Type"] = "application/json"
    return client.request(method, path, content=raw, headers=headers)


def test_passkey_lifecycle_multidevice_e2ee_revocation_and_conflicts() -> None:
    client, active = _make_client()
    user_a = active["user_id"]
    dev_a = SyntheticDevice("dev_mac_alpha_01", "MacBook Pro A", "darwin")
    dev_b = SyntheticDevice("dev_win_beta_02", "Windows PC B", "win32")
    dev_c = SyntheticDevice("dev_mac_gamma_03", "Mac Studio C", "darwin")
    vault_id = f"pkv_{uuid.uuid4().hex}"
    vault_key_e1 = os.urandom(32)

    # 1. Initial status shows no vault.
    r0 = client.get("/api/passkeys/status")
    assert r0.status_code == 200
    assert r0.json()["vault"]["exists"] is False

    # 2. First device bootstraps the vault.
    r_boot = _send(
        client,
        dev_a,
        user_a,
        "POST",
        "/api/passkeys/devices/enroll",
        {
            "device_id": dev_a.device_id,
            "device_name": dev_a.name,
            "platform": dev_a.platform,
            "sign_pub_key": dev_a.sign_pub_b64,
            "enc_pub_key": dev_a.enc_pub_b64,
            "bootstrap_vault_id": vault_id,
        },
    )
    assert r_boot.status_code == 200
    assert r_boot.json()["status"] == "trusted"
    assert r_boot.json()["bootstrapped"] is True

    # 3. Spoofing dev_a's device_id with attacker's key is rejected (device_id alone is never trusted).
    attacker = SyntheticDevice(dev_a.device_id, "Spoofed Device", "linux")
    r_spoof = _send(client, attacker, user_a, "GET", "/api/passkeys/records")
    assert r_spoof.status_code == 403
    assert r_spoof.json()["detail"] == "invalid_device_signature"

    # 4. Replay of the exact same nonce is rejected.
    replay_headers = dev_a.sign_headers(user_id=user_a, method="GET", path="/api/passkeys/records", nonce="fixed_nonce_12345678")
    assert client.get("/api/passkeys/records", headers=replay_headers).status_code == 200
    r_replay = client.get("/api/passkeys/records", headers=replay_headers)
    assert r_replay.status_code == 401
    assert r_replay.json()["detail"] == "replay_detected"

    # 5. Device A uploads an E2EE passkey record.
    cred_id = base64.urlsafe_b64encode(os.urandom(24)).decode("ascii").rstrip("=")
    sealed_1 = _seal_record(vault_key_e1, vault_id, 1, cred_id, {"rpId": "localhost", "userName": "alice", "signCount": 1})
    r_put1 = _send(
        client,
        dev_a,
        user_a,
        "PUT",
        f"/api/passkeys/records/{cred_id}",
        {"vault_id": vault_id, "key_epoch": 1, "expected_revision": 0, "deleted": False, **sealed_1},
    )
    assert r_put1.status_code == 200
    assert r_put1.json()["record"]["revision"] == 1

    # 6. Device B enrolls -> pending; cannot read or write records until explicitly approved by Device A.
    r_enr_b = _send(
        client,
        dev_b,
        user_a,
        "POST",
        "/api/passkeys/devices/enroll",
        {
            "device_id": dev_b.device_id,
            "device_name": dev_b.name,
            "platform": dev_b.platform,
            "sign_pub_key": dev_b.sign_pub_b64,
            "enc_pub_key": dev_b.enc_pub_b64,
        },
    )
    assert r_enr_b.status_code == 200
    assert r_enr_b.json()["status"] == "pending"
    assert len(r_enr_b.json()["device"]["pairing_code"]) == 7

    r_unauth = _send(client, dev_b, user_a, "GET", "/api/passkeys/records")
    assert r_unauth.status_code == 403
    assert r_unauth.json()["detail"] == "device_not_trusted"

    # 7. Device A explicitly approves Device B with signed X25519 envelope.
    env_for_b = dev_a.wrap_vault_key(
        user_id=user_a, vault_id=vault_id, key_epoch=1, vault_key=vault_key_e1, target=dev_b
    )
    r_app_b = _send(client, dev_a, user_a, "POST", f"/api/passkeys/devices/{dev_b.device_id}/approve", env_for_b)
    assert r_app_b.status_code == 200
    assert r_app_b.json()["device"]["status"] == "trusted"

    # 8. Device B fetches its envelope, unwraps K_pk_vault, reads & decrypts the synced passkey!
    r_env_b = _send(client, dev_b, user_a, "GET", "/api/passkeys/devices/me/envelope")
    assert r_env_b.status_code == 200
    unwrapped_b = dev_b.unwrap_vault_key(user_id=user_a, envelope=r_env_b.json()["envelope"])
    assert unwrapped_b == vault_key_e1

    r_recs_b = _send(client, dev_b, user_a, "GET", "/api/passkeys/records")
    assert r_recs_b.status_code == 200
    plain = _open_record(unwrapped_b, vault_id, 1, cred_id, r_recs_b.json()["records"][0])
    assert plain["rpId"] == "localhost"
    assert plain["userName"] == "alice"

    # 9. Concurrent CAS conflict: Device B updates rev 1->2, Device A tries stale rev 1 -> 409 with current_record.
    sealed_2 = _seal_record(vault_key_e1, vault_id, 1, cred_id, {"rpId": "localhost", "userName": "alice", "signCount": 2})
    r_put2 = _send(
        client,
        dev_b,
        user_a,
        "PUT",
        f"/api/passkeys/records/{cred_id}",
        {"vault_id": vault_id, "key_epoch": 1, "expected_revision": 1, "deleted": False, **sealed_2},
    )
    assert r_put2.status_code == 200
    assert r_put2.json()["record"]["revision"] == 2

    sealed_stale = _seal_record(vault_key_e1, vault_id, 1, cred_id, {"rpId": "localhost", "userName": "alice", "signCount": 3})
    r_conflict = _send(
        client,
        dev_a,
        user_a,
        "PUT",
        f"/api/passkeys/records/{cred_id}",
        {"vault_id": vault_id, "key_epoch": 1, "expected_revision": 1, "deleted": False, **sealed_stale},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["detail"]["error"] == "revision_conflict"
    assert r_conflict.json()["detail"]["current_record"]["revision"] == 2

    # 10. Soft-delete tombstone syncs cleanly at expected_revision=2 -> 3.
    sealed_del = _seal_record(vault_key_e1, vault_id, 1, cred_id, {"deleted": True, "deletedAt": 123456})
    r_del = _send(
        client,
        dev_a,
        user_a,
        "PUT",
        f"/api/passkeys/records/{cred_id}",
        {"vault_id": vault_id, "key_epoch": 1, "expected_revision": 2, "deleted": True, **sealed_del},
    )
    assert r_del.status_code == 200
    assert r_del.json()["record"]["deleted"] is True

    # 11. Enroll & approve Device C, then Device A revokes Device B with atomic key_epoch 1 -> 2 rotation!
    assert _send(
        client,
        dev_c,
        user_a,
        "POST",
        "/api/passkeys/devices/enroll",
        {
            "device_id": dev_c.device_id,
            "device_name": dev_c.name,
            "platform": dev_c.platform,
            "sign_pub_key": dev_c.sign_pub_b64,
            "enc_pub_key": dev_c.enc_pub_b64,
        },
    ).status_code == 200
    env_for_c_e1 = dev_a.wrap_vault_key(user_id=user_a, vault_id=vault_id, key_epoch=1, vault_key=vault_key_e1, target=dev_c)
    assert _send(client, dev_a, user_a, "POST", f"/api/passkeys/devices/{dev_c.device_id}/approve", env_for_c_e1).status_code == 200

    vault_key_e2 = os.urandom(32)
    env_for_c_e2 = dev_a.wrap_vault_key(user_id=user_a, vault_id=vault_id, key_epoch=2, vault_key=vault_key_e2, target=dev_c)
    reenc_rec = _seal_record(vault_key_e2, vault_id, 2, cred_id, {"deleted": True, "deletedAt": 123456})
    r_rev = _send(
        client,
        dev_a,
        user_a,
        "POST",
        f"/api/passkeys/devices/{dev_b.device_id}/revoke",
        {
            "vault_id": vault_id,
            "new_key_epoch": 2,
            "envelopes": [env_for_c_e2],
            "reencrypted_records": [{"credential_id": cred_id, "deleted": True, **reenc_rec}],
        },
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["vault"]["key_epoch"] == 2
    assert r_rev.json()["device"]["status"] == "revoked"

    # Device B is now rejected immediately!
    assert _send(client, dev_b, user_a, "GET", "/api/passkeys/records").status_code == 403
    # Device B cannot re-enroll using its revoked key.
    r_reenr = _send(
        client,
        dev_b,
        user_a,
        "POST",
        "/api/passkeys/devices/enroll",
        {
            "device_id": dev_b.device_id,
            "device_name": dev_b.name,
            "platform": dev_b.platform,
            "sign_pub_key": dev_b.sign_pub_b64,
            "enc_pub_key": dev_b.enc_pub_b64,
        },
    )
    assert r_reenr.status_code == 409

    # Device C unwraps epoch 2 vault key cleanly!
    r_env_c = _send(client, dev_c, user_a, "GET", "/api/passkeys/devices/me/envelope")
    assert r_env_c.status_code == 200
    assert r_env_c.json()["envelope"]["key_epoch"] == 2
    assert dev_c.unwrap_vault_key(user_id=user_a, envelope=r_env_c.json()["envelope"]) == vault_key_e2

    # 12. Strict cross-account isolation: user_b cannot see user_a's vault or devices.
    user_b = f"pk_test_user_{uuid.uuid4().hex[:10]}"
    active["user_id"] = user_b
    assert client.get("/api/passkeys/status").json()["vault"]["exists"] is False
    assert _send(client, dev_a, user_b, "GET", "/api/passkeys/records").status_code == 403

    # 13. Lost-recovery boundary: explicit vault reset wipes old vault/devices and starts fresh.
    active["user_id"] = user_a
    dev_d = SyntheticDevice("dev_fresh_delta_04", "Fresh Mac", "darwin")
    new_vault_id = f"pkv_{uuid.uuid4().hex}"
    r_reset = _send(
        client,
        dev_d,
        user_a,
        "POST",
        "/api/passkeys/vault/reset",
        {
            "confirm_reset": True,
            "new_vault_id": new_vault_id,
            "device_id": dev_d.device_id,
            "device_name": dev_d.name,
            "platform": dev_d.platform,
            "sign_pub_key": dev_d.sign_pub_b64,
            "enc_pub_key": dev_d.enc_pub_b64,
        },
    )
    assert r_reset.status_code == 200
    assert r_reset.json()["vault"]["vault_id"] == new_vault_id
    assert r_reset.json()["vault"]["key_epoch"] == 1
    assert _send(client, dev_a, user_a, "GET", "/api/passkeys/records").status_code == 403
    assert _send(client, dev_d, user_a, "GET", "/api/passkeys/records").json()["records"] == []
