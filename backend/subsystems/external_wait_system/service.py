"""Validation, limits and credentials for external waits (no HTTP, no Redis).

Credentials, all single-wait and stored only as SHA-256 digests:
  * ``fxc_…`` claim code — issued to the page after the user approves one wait.
    It is exchanged once; by itself it can never reopen the claim or obtain,
    rotate or invalidate a token.
  * ``registration_secret`` — generated and kept by the website backend, sent
    with ``register``. It is the retry proof: a lost-response retry presents
    the same claim code + secret and receives the identical token.
  * ``fxw_…`` wait token — derived from the secret (domain-separated hash), used
    as Bearer for heartbeat / complete / status of that one wait.
None of them carries a user id, conversation id or any key.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import secrets
import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, cast
from urllib.parse import urlsplit

from . import data, hpke
from .data import WaitError


@dataclass(frozen=True)
class Limits:
    claim_ttl_seconds: int = 600
    lease_default_seconds: int = 300
    lease_min_seconds: int = 30
    lease_max_seconds: int = 900
    max_duration_default_seconds: int = 3600
    max_duration_max_seconds: int = 86400
    heartbeat_min_interval_seconds: int = 10
    max_active_per_conversation: int = 20
    max_active_per_user: int = 100
    sweep_interval_seconds: int = 15


_LIMIT_ENV = {
    "claim_ttl_seconds": "FLOPS_EXTERNAL_WAIT_CLAIM_TTL_SECONDS",
    "lease_default_seconds": "FLOPS_EXTERNAL_WAIT_LEASE_DEFAULT_SECONDS",
    "lease_min_seconds": "FLOPS_EXTERNAL_WAIT_LEASE_MIN_SECONDS",
    "lease_max_seconds": "FLOPS_EXTERNAL_WAIT_LEASE_MAX_SECONDS",
    "max_duration_default_seconds": "FLOPS_EXTERNAL_WAIT_MAX_DURATION_DEFAULT_SECONDS",
    "max_duration_max_seconds": "FLOPS_EXTERNAL_WAIT_MAX_DURATION_MAX_SECONDS",
    "heartbeat_min_interval_seconds": "FLOPS_EXTERNAL_WAIT_HEARTBEAT_MIN_INTERVAL_SECONDS",
    "max_active_per_conversation": "FLOPS_EXTERNAL_WAIT_MAX_ACTIVE_PER_CONVERSATION",
    "max_active_per_user": "FLOPS_EXTERNAL_WAIT_MAX_ACTIVE_PER_USER",
    "sweep_interval_seconds": "FLOPS_EXTERNAL_WAIT_SWEEP_SECONDS",
}


def limits() -> Limits:
    """Env var, then ``config.EXTERNAL_WAIT_<FIELD>``, then the default."""
    try:
        import config as _cfg
    except Exception:
        _cfg = None
    values: Dict[str, int] = {}
    for field, env in _LIMIT_ENV.items():
        raw: Any = os.environ.get(env)
        if raw is None and _cfg is not None:
            raw = getattr(_cfg, "EXTERNAL_WAIT_" + field.upper(), None)
        if raw is None:
            continue
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n > 0:
            values[field] = n
    return Limits(**values)


# ── text & shape rules ───────────────────────────────────────────────────────

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COMPLETION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RESULT_REF = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CLAIM = re.compile(r"^fxc_[A-Za-z0-9_-]{40,64}$")
_TOKEN = re.compile(r"^fxw_[A-Za-z0-9_-]{40,64}$")
# ≥ 32 random bytes in base64url (43 chars) — the backend's own retry proof.
_REGISTRATION_SECRET = re.compile(r"^[A-Za-z0-9_-]{43,128}$")


def _token_for(secret: str) -> str:
    raw = hashlib.sha256(b"flops-external-wait/token/v1\0" + secret.encode("ascii")).digest()
    return "fxw_" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _proof_hash(secret: str) -> str:
    return hashlib.sha256(b"flops-external-wait/proof/v1\0" + secret.encode("ascii")).hexdigest()


def clean_text(value: Any, field: str, *, max_chars: int, required: bool = False, multiline: bool = False) -> str:
    if value is None:
        if required:
            raise WaitError(400, "invalid_params", field=field)
        return ""
    if not isinstance(value, str):
        raise WaitError(400, "invalid_params", field=field)
    out: List[str] = []
    for ch in value:
        if ch in ("\n", "\t") and multiline:
            out.append(ch)
        elif unicodedata.category(ch)[0] == "C":
            continue  # control / format / bidi overrides never reach the agent
        else:
            out.append(ch)
    text = "".join(out).strip()
    if required and not text:
        raise WaitError(400, "invalid_params", field=field)
    if len(text) > max_chars:
        raise WaitError(400, "invalid_params", field=field, max_chars=max_chars)
    return text


def normalize_origin(value: Any) -> str:
    raw = str(value or "").strip()
    try:
        u = urlsplit(raw)
        origin_port = u.port
    except ValueError:
        raise WaitError(400, "invalid_params", field="origin")
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise WaitError(400, "invalid_params", field="origin")
    if u.path not in ("", "/") or u.query or u.fragment:
        raise WaitError(400, "invalid_params", field="origin")
    host = u.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default = {"http": 80, "https": 443}[u.scheme]
    port = f":{origin_port}" if origin_port is not None and origin_port != default else ""
    return f"{u.scheme}://{host}{port}"


def _notification_ciphertext(
    body: Dict[str, Any], field: str = "notification_ciphertext", *, max_len: int = 14_000,
) -> Optional[str]:
    if field not in body:
        return None
    value = body[field]
    if isinstance(value, str) and len(value) <= max_len:
        try:
            decoded = base64.b64decode(value, validate=True)
            if len(decoded) > 28 and base64.b64encode(decoded).decode("ascii") == value:
                return value
        except (ValueError, binascii.Error):
            pass
    raise WaitError(400, "invalid_params", field=field)


def _completion_seal_key(body: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    has_pub = "notification_completion_pubkey" in body
    has_ct = "notification_completion_key_ciphertext" in body
    if not has_pub and not has_ct:
        return None, None
    if not (has_pub and has_ct):
        raise WaitError(400, "invalid_params", field="notification_completion_pubkey")
    try:
        pubkey = hpke.validate_pubkey(body["notification_completion_pubkey"])
    except hpke.HpkeError:
        raise WaitError(400, "invalid_params", field="notification_completion_pubkey") from None
    key_ct = _notification_ciphertext(
        body, "notification_completion_key_ciphertext", max_len=hpke.MAX_KEY_CIPHERTEXT_B64_LEN,
    )
    return pubkey, key_ct


def _agent_notification(body: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    if "notification_agent_id" not in body and "notification_agent_ciphertext" not in body:
        return None, None
    agent_id = body.get("notification_agent_id")
    if not isinstance(agent_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", agent_id):
        raise WaitError(400, "invalid_params", field="notification_agent_id")
    if any(field in body for field in ("notification", "notification_encrypted", "notification_ciphertext")):
        raise WaitError(400, "invalid_params", field="notification_agent_ciphertext")
    return agent_id, _notification_ciphertext(body, "notification_agent_ciphertext")


def notification_fields(value: Any, origin: str) -> Dict[str, str]:
    if not isinstance(value, dict):
        raise WaitError(400, "invalid_params", field="notification")
    fields = cast(Dict[str, Any], value)
    if set(fields) - {"title", "subtitle", "agentText", "url"}:
        raise WaitError(400, "invalid_params", field="notification")
    result: Dict[str, str] = {}
    for name, limit in (("title", 120), ("subtitle", 240), ("agentText", 600), ("url", 2048)):
        if name not in fields:
            continue
        raw = fields[name]
        if not isinstance(raw, str):
            raise WaitError(400, "invalid_params", field="notification." + name)
        field = "notification." + name
        if name == "url":
            try:
                u = urlsplit(raw)
                if (len(raw) > limit or any(not 33 <= ord(ch) <= 126 for ch in raw)
                        or "\\" in raw or "@" in u.netloc or not u.netloc
                        or normalize_origin(f"{u.scheme}://{u.netloc}") != origin
                        or (u.scheme != "https" and not _development_host(u.hostname))):
                    raise ValueError
            except (ValueError, WaitError):
                raise WaitError(400, "invalid_params", field=field) from None
            result[name] = raw
        else:
            text = clean_text(raw, field, max_chars=limit)
            if text:
                result[name] = text
    return result


def _development_host(host: Optional[str]) -> bool:
    return host in ("localhost", "127.0.0.1", "::1")


def _bounded_int(value: Any, field: str, *, default: int, lo: int, hi: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WaitError(400, "invalid_params", field=field)
    if not lo <= value <= hi:
        raise WaitError(400, "invalid_params", field=field, min=lo, max=hi)
    if isinstance(value, float) and not value.is_integer():
        raise WaitError(400, "invalid_params", field=field, min=lo, max=hi)
    return int(value)


def _new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


# ── operations ───────────────────────────────────────────────────────────────

def cancel_frontend_authorization(user_id: str, body: Dict[str, Any], *, now: float) -> List[str]:
    conversation_id = clean_text(body.get("conversation_id"), "conversation_id", max_chars=128, required=True)
    origin = normalize_origin(body.get("origin"))
    request_id = body.get("request_id")
    if not isinstance(request_id, str) or not re.fullmatch(r"auto_[0-9a-f]{24}", request_id):
        raise WaitError(400, "invalid_params", field="requestId")
    return data.cancel_frontend_authorization(user_id=user_id, conversation_id=conversation_id,
                                              origin=origin, request_id=request_id, now=now)


def authorize(user_id: str, body: Dict[str, Any], *, encrypted: bool, now: float,
              probe: Optional[data.NotificationProbe] = None,
              notification_binding_revision: Optional[Tuple[str, str, str]] = None) -> Tuple[Dict[str, Any], List[str]]:
    lim = limits()
    mode = body.get("mode")
    if mode not in ("backend", "frontend"):
        raise WaitError(400, "unsupported_mode")
    conversation_id = clean_text(body.get("conversation_id"), "conversation_id", max_chars=128, required=True)
    origin = normalize_origin(body.get("origin"))
    request_id = body.get("request_id")
    if request_id is None:
        request_id = "auto_" + secrets.token_hex(12)
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise WaitError(400, "invalid_params", field="requestId")
    clean_text(body.get("title"), "title", max_chars=120, required=True)
    clean_text(body.get("description"), "description", max_chars=1000, multiline=True)
    lease = _bounded_int(body.get("lease_seconds"), "leaseSeconds", default=lim.lease_default_seconds,
                         lo=lim.lease_min_seconds, hi=lim.lease_max_seconds)
    if mode == "frontend" and lease <= lim.heartbeat_min_interval_seconds:
        raise WaitError(400, "invalid_params", field="leaseSeconds", min=lim.heartbeat_min_interval_seconds + 1)
    max_duration = _bounded_int(body.get("max_duration_seconds"), "maxDurationSeconds",
                                default=lim.max_duration_default_seconds, lo=max(lease, 60),
                                hi=lim.max_duration_max_seconds)
    notification = None
    sealed = body.get("notification_encrypted") is True
    ciphertext = _notification_ciphertext(body)
    agent_id, agent_ciphertext = _agent_notification(body)
    completion_pubkey, completion_key_ciphertext = _completion_seal_key(body)
    if agent_id is not None and body.get("notification_consent") is not True:
        raise WaitError(400, "invalid_params", field="notification_consent")
    if sealed or ciphertext is not None:
        if not sealed or "notification" in body or body.get("notification_consent") is not True:
            raise WaitError(400, "invalid_params", field="notification_consent")
    if completion_pubkey is not None:
        if mode != "backend" or body.get("notification_consent") is not True or not (sealed or agent_id is not None):
            raise WaitError(400, "invalid_params", field="notification_completion_pubkey")
    if "notification" in body:
        if body.get("notification_consent") is not True:
            raise WaitError(400, "invalid_params", field="notification_consent")
        notification = notification_fields(body["notification"], origin)
    code = _new_secret("fxc_") if mode == "backend" else None
    expires = now + lim.claim_ttl_seconds
    old_id = data.wait_id_for_request(user_id, origin, request_id)
    settled = data.settle(old_id, now) if old_id else []
    try:
        view, reused, events = data.authorize(
            user_id=user_id, conversation_id=conversation_id, mode=str(mode), origin=origin, request_id=request_id,
            encrypted=encrypted, lease_seconds=lease,
            max_duration_seconds=max_duration, claim_hash=data.digest(code) if code else None,
            claim_expires_at=expires if code else None,
            max_active_per_conversation=lim.max_active_per_conversation, max_active_per_user=lim.max_active_per_user,
            now=now, notification=notification, probe=probe,
            notification_encrypted=sealed, notification_ciphertext=agent_ciphertext or ciphertext,
            notification_agent_id=agent_id, notification_binding_revision=notification_binding_revision,
            completion_pubkey=completion_pubkey, completion_key_ciphertext=completion_key_ciphertext,
        )
    except WaitError as exc:
        exc.extra["_events"] = settled
        raise
    if mode == "frontend":
        return {
            "wait_id": view["wait_id"], "mode": mode, "state": view["state"],
            "lease_expires_at": view["lease_expires_at"],
            "heartbeat_interval_ms": max(lim.heartbeat_min_interval_seconds, lease // 2) * 1000,
        }, settled + events
    return {
        "wait_id": view["wait_id"],
        "state": view["state"],
        "claim_code": code,
        "claim_expires_at": view["claim_expires_at"],
        "lease_seconds": lease,
        "max_duration_seconds": max_duration,
        "request_id": request_id,
        "reused": reused,
    }, settled + events


def register(claim_code: Any, registration_secret: Any, *, now: float,
             client_finish: bool = False, probe: Optional[data.NotificationProbe] = None,
             binding_probe: Optional[data.NotificationBindingProbe] = None) -> Tuple[Dict[str, Any], List[str]]:
    lim = limits()
    if not isinstance(claim_code, str) or not _CLAIM.match(claim_code):
        raise WaitError(404, "not_found")
    if not isinstance(registration_secret, str) or not _REGISTRATION_SECRET.match(registration_secret):
        raise WaitError(400, "invalid_params", field="registration_secret")
    claim_hash = data.digest(claim_code)
    settled: List[str] = []
    wid = data.wait_id_for_claim(claim_hash)
    if wid:
        settled = data.settle(wid, now)
    token = _token_for(registration_secret)
    try:
        view, events, idempotent = data.register(
            claim_hash=claim_hash, proof_hash=_proof_hash(registration_secret),
            token_hash=data.digest(token), now=now, client_finish=client_finish,
            probe=probe, binding_probe=binding_probe)
    except WaitError as exc:
        exc.extra["_events"] = settled
        raise
    except sqlite3.IntegrityError:
        # The same secret already backs another wait's token: secrets must be fresh per registration.
        raise WaitError(409, "registration_secret_reused", _events=settled)
    return ({**view, "wait_token": token, "idempotent": idempotent,
             "min_heartbeat_interval_seconds": lim.heartbeat_min_interval_seconds}, settled + events)


def parse_bearer(header: Optional[str]) -> str:
    raw = (header or "").strip()
    if not raw.lower().startswith("bearer "):
        raise WaitError(401, "unauthorized")
    token = raw[7:].strip()
    if not _TOKEN.match(token):
        raise WaitError(404, "not_found")
    return data.digest(token)


def heartbeat(wait_id: str, token_hash: Optional[str], body: Dict[str, Any], *, now: float,
              user_id: Optional[str] = None) -> Tuple[Dict[str, Any], List[str]]:
    lim = limits()
    settled = _settle_owned(wait_id, token_hash, now, user_id)
    try:
        progress = body.get("progress")
        if progress is not None and not isinstance(progress, dict):
            raise WaitError(400, "invalid_params", field="progress")
        view, events = data.heartbeat(wait_id=wait_id, token_hash=token_hash,
                                      min_interval_seconds=lim.heartbeat_min_interval_seconds, now=now, user_id=user_id)
    except WaitError as exc:
        exc.extra["_events"] = settled
        raise
    return view, settled + events


def _settle_owned(wait_id: str, token_hash: Optional[str], now: float, user_id: Optional[str]) -> List[str]:
    """Prove access before settling deadlines or inspecting the wait."""
    _, events = data.status(wait_id=wait_id, token_hash=token_hash, now=now, user_id=user_id)
    return events


def _result_fields(body: Dict[str, Any]) -> Tuple[str, str]:
    """Discard legacy report bodies without inspecting or fingerprinting them."""
    result_raw = body.get("result")
    if result_raw is not None and not isinstance(result_raw, dict):
        raise WaitError(400, "invalid_params", field="result")
    result = cast(Dict[str, Any], result_raw or {})
    if set(result) - {"url", "data", "ref"}:
        raise WaitError(400, "invalid_params", field="result")
    ref = result.get("ref")
    if ref is not None and (not isinstance(ref, str) or not _RESULT_REF.fullmatch(ref)):
        raise WaitError(400, "invalid_params", field="result.ref")
    has_body = body.get("summary") is not None or any(result.get(key) is not None for key in ("url", "data"))
    return str(ref or ""), "not_retained" if has_body else "none"


def complete(wait_id: str, token_hash: Optional[str], body: Dict[str, Any], *, now: float,
              user_id: Optional[str] = None,
              probe: Optional[data.NotificationProbe] = None,
              binding_probe: Optional[data.NotificationBindingProbe] = None) -> Tuple[Dict[str, Any], List[str]]:
    completion_id = body.get("completion_id")
    if not isinstance(completion_id, str) or not _COMPLETION_ID.fullmatch(completion_id):
        raise WaitError(400, "invalid_params", field="completion_id")
    outcome = body.get("outcome")
    if outcome not in data.SITE_OUTCOMES:
        raise WaitError(400, "invalid_params", field="outcome")
    settled = _settle_owned(wait_id, token_hash, now, user_id)
    try:
        ref, marker = _result_fields(body)
        agent_id, agent_ciphertext = _agent_notification(body)
        if user_id is None and (agent_id is not None or "notification_ciphertext" in body
                                or "notification_encrypted" in body):
            raise WaitError(400, "invalid_params", field="notification_ciphertext")
        ciphertext = _notification_ciphertext(body)
        if ciphertext is not None and "notification" in body:
            raise WaitError(400, "invalid_params", field="notification")
        notification_sealed: Optional[Dict[str, Any]] = None
        if "notification_sealed" in body:
            if user_id is not None:
                raise WaitError(400, "invalid_params", field="notification_sealed")
            if any(field in body for field in ("notification", "notification_ciphertext",
                                               "notification_encrypted", "notification_agent_id",
                                               "notification_agent_ciphertext")):
                raise WaitError(400, "invalid_params", field="notification_sealed")
            try:
                notification_sealed = hpke.validate_sealed_payload(body["notification_sealed"])
            except hpke.HpkeError:
                raise WaitError(400, "invalid_params", field="notification_sealed") from None
        view, events, idempotent = data.complete(
            wait_id=wait_id, token_hash=token_hash, completion_id=completion_id, outcome=str(outcome),
            result_ref=ref, result_body=marker, now=now, user_id=user_id, probe=probe,
            binding_probe=binding_probe,
            notification_ciphertext=agent_ciphertext or ciphertext, notification_agent_id=agent_id,
            notification_sealed=notification_sealed,
            parse_notification=(lambda origin: notification_fields(body["notification"], origin))
            if "notification" in body else None)
    except WaitError as exc:
        exc.extra["_events"] = settled
        raise
    return {**view, "idempotent": idempotent}, settled + events
