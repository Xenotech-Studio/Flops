"""Independent Codex browser PKCE (pasted callback) and optional device login.

Protocol references / license: CODEX-OAUTH-NOTICE.txt. Callback URLs are parsed
locally, never fetched. No localhost listener or CLI credential discovery.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import time
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import httpx

from . import codex_tokens as store
from .codex_tokens import CodexError, Record
from agent.llm_system.proxy_config import get_proxy_url

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
ISSUER = "https://auth.openai.com"
VERIFY_URI = f"{ISSUER}/codex/device"
DEVICE_CALLBACK = f"{ISSUER}/deviceauth/callback"
BROWSER_CALLBACK = "http://localhost:1455/auth/callback"
BROWSER_SCOPES = "openid profile email offline_access api.connectors.read api.connectors.invoke"
SESSION_SECONDS = 15 * 60
ACTIVE = {"starting", "pending", "exchanging"}


def _number(value: Any, default: float = 0) -> float:
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (ValueError, TypeError):
        return default


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _post(path: str, payload: dict[str, str], *, form: bool = False) -> tuple[int, Record, int]:
    """No redirects, inherited cookies, credential logs, impersonation or retries."""
    try:
        with httpx.Client(proxy=get_proxy_url(), trust_env=False, timeout=20,
                          follow_redirects=False, headers={
                              "User-Agent": "Flops/0.1 (Codex OAuth)",
                              "originator": "flops", "Accept": "application/json",
                          }) as client:
            with client.stream("POST", ISSUER + path, data=payload if form else None,
                               json=None if form else payload) as response:
                content = bytearray()
                for part in response.iter_bytes():
                    content.extend(part)
                    if len(content) > 256 * 1024:
                        raise CodexError("invalid_provider_response", 502)
                try:
                    decoded: Any = json.loads(content)
                except ValueError:
                    decoded = {}
                data = cast(Record, decoded) if isinstance(decoded, dict) else {}
                retry = min(300, max(0, int(_number(response.headers.get("retry-after")))))
                return response.status_code, data, retry
    except (httpx.ConnectError, httpx.ConnectTimeout):
        raise CodexError("provider_unreachable", 502) from None
    except httpx.HTTPError:
        raise CodexError("provider_response_uncertain", 502) from None


def _error(data: Record) -> str:
    value = data.get("error")
    return _text(cast(Record, value).get("code") or cast(Record, value).get("type")) if isinstance(value, dict) else _text(value)


def _pending_view(p: Record | None) -> Record | None:
    if p is None:
        return None
    state = _text(p.get("state"))
    if state in ACTIVE and _number(p.get("expires_at")) <= time.time():
        state = "expired"
    flow = p.get("flow", "device")
    result: Record = {"session_id": p.get("session_id"), "state": state, "flow": flow,
                      "expires_at": p.get("expires_at"), "error": p.get("error")}
    if state == "pending" and flow == "browser":
        verifier = _text(p.get("code_verifier"))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        result["authorization_url"] = ISSUER + "/oauth/authorize?" + urlencode({
            "response_type": "code", "client_id": CLIENT_ID,
            "redirect_uri": BROWSER_CALLBACK, "scope": BROWSER_SCOPES,
            "code_challenge": challenge, "code_challenge_method": "S256",
            "state": p.get("oauth_state"), "nonce": p.get("nonce"),
            "id_token_add_organizations": "true", "codex_cli_simplified_flow": "true",
            "originator": "flops",
        })
    elif state == "pending":
        result.update(user_code=p.get("user_code"), verification_uri=VERIFY_URI,
                      poll_after=max(1, math.ceil(_number(p.get("next_poll_at")) - time.time())))
    return result


def status(user_id: str) -> Record:
    _, credential = store.read(user_id, "credentials")
    _, pending = store.read(user_id, "pending")
    cred = credential or {}
    refreshing = bool(cred.get("refreshing"))
    locked_now = store.is_locked(user_id)
    interrupted = refreshing and not locked_now
    view = _pending_view(pending)
    if view and view["state"] in {"starting", "exchanging"} and not locked_now:
        view.update(state="interrupted", error="operation_interrupted")
    connected = bool(cred.get("access_token")) and not cred.get("needs_reauth") and not interrupted
    return {"connected": connected,
            "needs_reauth": bool(cred.get("needs_reauth")) or interrupted,
            "plan": cred.get("plan"), "display_name": cred.get("display_name"),
            "expires_at": cred.get("expires_at"), "refreshing": refreshing and locked_now,
            "model_count": len(cred.get("models") or []), "models_at": cred.get("models_at"),
            "model_ready": connected and bool(cred.get("models")),
            "catalog_error": cred.get("catalog_error"),
            "catalog_error_status": cred.get("catalog_error_status"),
            "catalog_checked_at": cred.get("catalog_checked_at"),
            "error": "refresh_interrupted" if interrupted else cred.get("error"), "pending": view}


def _pending_write(user_id: str, raw: bytes | None, p: Record) -> bytes:
    ttl = max(60, math.ceil(_number(p.get("expires_at")) - time.time()) + 60)
    if not store.compare_write(user_id, {"pending": raw}, {"pending": (p, ttl)}):
        raise CodexError("session_changed", 409)
    written, current = store.read(user_id, "pending")
    if written is None or current != p:
        raise CodexError("session_changed", 409)
    return written  # Never accidentally adopt a cancellation's newer ciphertext.


def start(user_id: str) -> Record:
    """Optional device flow; existing endpoint stays compatible."""
    with store.locked(user_id) as lease:
        raw, previous = store.read(user_id, "pending")
        if previous and previous.get("flow", "device") == "device" and previous.get("state") == "pending" and _number(previous.get("expires_at")) > time.time():
            return status(user_id)
        p: Record = {"session_id": secrets.token_urlsafe(32), "state": "starting", "flow": "device",
                     "expires_at": int(time.time()) + SESSION_SECONDS}
        raw = _pending_write(user_id, raw, p)
        try:
            code, data, _ = _post("/api/accounts/deviceauth/usercode", {"client_id": CLIENT_ID})
            lease.check()
            if code != 200:
                raise CodexError("device_auth_unavailable" if code in {401, 403, 404} else
                                 "provider_rate_limited" if code == 429 else "provider_error", 502)
            device_id, user_code = _text(data.get("device_auth_id")), _text(data.get("user_code") or data.get("usercode"))
            if not device_id or not user_code or len(device_id) > 4096 or len(user_code) > 128:
                raise CodexError("invalid_provider_response", 502)
            interval = min(300, max(5, int(_number(data.get("interval"), 5))))
            lifetime = min(SESSION_SECONDS, max(1, int(_number(data.get("expires_in"), SESSION_SECONDS))))
            p.update(state="pending", device_auth_id=device_id, user_code=user_code,
                     interval=interval, next_poll_at=time.time() + interval,
                     expires_at=int(time.time()) + lifetime)
            _pending_write(user_id, raw, p)
        except CodexError as exc:
            failed = {k: p[k] for k in ("session_id", "expires_at")}
            failed.update(state="failed", error=exc.code)
            store.compare_write(user_id, {"pending": raw}, {"pending": (failed, 60)})
            raise
    return status(user_id)


def start_browser(user_id: str) -> Record:
    with store.locked(user_id) as lease:
        raw, previous = store.read(user_id, "pending")
        if previous and previous.get("flow") == "browser" and previous.get("state") == "pending" and _number(previous.get("expires_at")) > time.time():
            return status(user_id)  # Double click / page reload resumes the same attempt.
        p: Record = {"session_id": uuid4().hex, "state": "pending", "flow": "browser",
                     "expires_at": int(time.time()) + SESSION_SECONDS,
                     "redirect_uri": BROWSER_CALLBACK, "code_verifier": secrets.token_urlsafe(64),
                     "oauth_state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32)}
        lease.check()
        _pending_write(user_id, raw, p)  # Supersedes any old device pending, never its credentials.
    return status(user_id)


def _callback_params(callback_url: str, pending: Record) -> dict[str, str]:
    value = callback_url.strip()
    try:
        if not value or len(value) > 16_384 or any(ord(c) <= 32 or ord(c) >= 127 for c in value) or "\\" in value:
            raise ValueError("url")
        parsed = urlsplit(value)
        if (parsed.scheme, parsed.netloc, parsed.path) != ("http", "localhost:1455", "/auth/callback") or parsed.fragment:
            raise ValueError("redirect")
        if pending.get("redirect_uri") != BROWSER_CALLBACK or re.search(r"%(?![0-9a-fA-F]{2})", parsed.query):
            raise ValueError("encoding")
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=20, errors="strict")
        params = dict(pairs)
        if len(params) != len(pairs):
            raise ValueError("duplicate")
        state = params.get("state", "")
        if not state.isascii() or not secrets.compare_digest(state, _text(pending.get("oauth_state"))):
            raise CodexError("callback_state_mismatch")
        if "iss" in params and params["iss"] != ISSUER:
            raise CodexError("callback_issuer_mismatch")
        if "nonce" in params and params["nonce"] != pending.get("nonce"):
            raise CodexError("callback_nonce_mismatch")
        code = params.get("code", "")
        if (bool(code) == bool(params.get("error"))) or len(code) > 8192 or any(ord(c) <= 32 or ord(c) >= 127 for c in code):
            raise ValueError("code")
        return params
    except (ValueError, UnicodeError):
        raise CodexError("invalid_callback_url") from None


def complete_browser(user_id: str, session_id: str, callback_url: str) -> Record:
    with store.locked(user_id) as lease:
        raw, p = store.read(user_id, "pending")
        if p is None or not secrets.compare_digest(_text(p.get("session_id")), session_id):
            raise CodexError("session_not_found", 404)
        if p.get("flow") != "browser":
            raise CodexError("session_flow_mismatch", 409)
        if p.get("state") != "pending":
            raise CodexError("session_already_consumed", 409)
        if _number(p.get("expires_at")) <= time.time():
            _finish_failure(user_id, raw, p, "expired", "expired_token")
            raise CodexError("expired_token", 410)
        params = _callback_params(callback_url, p)
        if params.get("error"):
            error = "access_denied" if params["error"] == "access_denied" else "authorization_failed"
            _finish_failure(user_id, raw, p, "denied", error)
            return status(user_id)  # Never echo error_description / error_uri.
        _exchange_code(user_id, raw, p, params["code"], _text(p.get("code_verifier")),
                       BROWSER_CALLBACK, lease, nonce=_text(p.get("nonce")))
    return status(user_id)


def token_claims(token: str) -> Record:
    """Issuer response display/expiry only, never a Flops authentication decision."""
    try:
        part = token.split(".")[1]
        value: Any = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return cast(Record, value) if isinstance(value, dict) else {}
    except (ValueError, IndexError):
        return {}


def _credential(data: Record, previous: Record | None = None) -> Record:
    prev = previous or {}
    if _text(data.get("token_type", "Bearer")).lower() != "bearer":
        raise CodexError("invalid_token_response", 502)
    access = _text(data.get("access_token"))
    refresh_token = _text(data.get("refresh_token")) or _text(prev.get("refresh_token"))
    if not access or not refresh_token:
        raise CodexError("invalid_token_response", 502)
    claims = token_claims(access)
    identity = token_claims(_text(data.get("id_token")))
    auth = claims.get("https://api.openai.com/auth") or identity.get("https://api.openai.com/auth")
    plan = _text(cast(Record, auth).get("chatgpt_plan_type")) if isinstance(auth, dict) else ""
    # Display allowlist: do not expose arbitrary claims returned by the issuer.
    if plan not in {"free", "go", "plus", "pro", "team", "business", "enterprise", "edu"}:
        plan = ""
    email = _text(identity.get("email"))
    display = ""
    if "@" in email:
        local, domain = email.rsplit("@", 1)
        if local and domain and len(domain) < 120:
            display = f"{local[0]}***@{domain}"
    expiry = int(time.time() + _number(data.get("expires_in"))) if _number(data.get("expires_in")) > 0 else int(_number(claims.get("exp"))) or None
    return {**{k: prev[k] for k in ("models", "models_at", "catalog_schema_version", "catalog_error", "catalog_error_status", "catalog_checked_at") if k in prev},
            "access_token": access, "refresh_token": refresh_token, "expires_at": expiry,
            "plan": plan or prev.get("plan"), "display_name": display or prev.get("display_name"),
            "obtained_at": int(time.time()), "needs_reauth": False}


def _finish_failure(user_id: str, raw: bytes | None, p: Record, state: str, error: str) -> None:
    safe = {k: p[k] for k in ("session_id", "expires_at")}
    safe.update(state=state, error=error, flow=p.get("flow", "device"))
    _pending_write(user_id, raw, safe)


def _exchange_code(user_id: str, raw: bytes | None, pending: Record, authorization_code: str,
                   verifier: str, redirect_uri: str, lease: store.Lease, *, nonce: str = "") -> None:
    # Destroy state/verifier before any network IO; a crash/timeout cannot replay a code.
    p: Record = {k: pending[k] for k in ("session_id", "expires_at")}
    p.update(state="exchanging", flow=pending.get("flow", "device"))
    raw = _pending_write(user_id, raw, p)
    old_cred, _ = store.read(user_id, "credentials")
    try:
        lease.check()
        code, data, _ = _post("/oauth/token", {
            "grant_type": "authorization_code", "client_id": CLIENT_ID,
            "code": authorization_code, "code_verifier": verifier,
            "redirect_uri": redirect_uri}, form=True)
        if code != 200:
            raise CodexError("provider_rate_limited" if code == 429 else "token_exchange_failed", 502)
        if nonce:
            # ID token comes directly from the fixed HTTPS issuer's TLS-authenticated
            # code exchange, never from the pasted URL. Bind OIDC claims to this attempt.
            identity = token_claims(_text(data.get("id_token")))
            aud = identity.get("aud")
            actual_nonce = _text(identity.get("nonce"))
            if (identity.get("iss") != ISSUER or not (aud == CLIENT_ID or isinstance(aud, list) and CLIENT_ID in aud)
                    or identity.get("azp", CLIENT_ID) != CLIENT_ID
                    or _number(identity.get("exp")) <= time.time()
                    or not actual_nonce.isascii() or not secrets.compare_digest(actual_nonce, nonce)):
                raise CodexError("invalid_identity_response", 502)
        credential = _credential(data)
        lease.check()
        p["state"] = "completed"
        if not store.compare_write(user_id, {"pending": raw, "credentials": old_cred},
                                   {"pending": (p, 60), "credentials": (credential, None),
                                    "subscription_usage": (None, None), "subscription_usage_lock": (None, None)}):
            raise CodexError("session_changed", 409)
    except CodexError as exc:
        _finish_failure(user_id, raw, p, "failed", exc.code)
        raise


def poll(user_id: str, session_id: str) -> Record:
    with store.locked(user_id) as lease:
        raw, p = store.read(user_id, "pending")
        if p is None or not secrets.compare_digest(_text(p.get("session_id")), session_id):
            raise CodexError("session_not_found", 404)
        if p.get("flow", "device") != "device":
            raise CodexError("session_flow_mismatch", 409)
        if p.get("state") not in ACTIVE:
            return status(user_id)
        if _number(p.get("expires_at")) <= time.time():
            _finish_failure(user_id, raw, p, "expired", "expired_token")
            return status(user_id)
        if p.get("state") != "pending":
            _finish_failure(user_id, raw, p, "interrupted", "operation_interrupted")
            return status(user_id)
        if _number(p.get("next_poll_at")) > time.time():
            return status(user_id)
        p["next_poll_at"] = time.time() + _number(p.get("interval"), 5)
        raw = _pending_write(user_id, raw, p)
        try:
            code, data, retry = _post("/api/accounts/deviceauth/token", {
                "device_auth_id": _text(p.get("device_auth_id")), "user_code": _text(p.get("user_code"))})
        except CodexError:
            p["misses"] = int(_number(p.get("misses"))) + 1
            if p["misses"] >= 5:
                _finish_failure(user_id, raw, p, "failed", "provider_unreachable")
            else:
                _pending_write(user_id, raw, p)
            return status(user_id)
        lease.check()
        err = _error(data)
        if err in {"access_denied", "authorization_declined", "expired_token"}:
            _finish_failure(user_id, raw, p, "expired" if err == "expired_token" else "denied", err)
        elif err == "slow_down" or code == 429:
            p["interval"] = min(300, max(_number(p.get("interval"), 5) + 5, retry))
            p["next_poll_at"] = time.time() + p["interval"]
            _pending_write(user_id, raw, p)
        elif err == "authorization_pending" or (code in {403, 404} and not err):
            p["misses"] = 0
            _pending_write(user_id, raw, p)
            return status(user_id)
        elif code >= 500:
            p["misses"] = int(_number(p.get("misses"))) + 1
            if p["misses"] >= 5:
                _finish_failure(user_id, raw, p, "failed", "provider_error")
            else:
                _pending_write(user_id, raw, p)
        elif code != 200:
            _finish_failure(user_id, raw, p, "failed", "provider_error")
        else:
            authorization_code, verifier = _text(data.get("authorization_code")), _text(data.get("code_verifier"))
            challenge = _text(data.get("code_challenge"))
            expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if not authorization_code or not verifier or (challenge and not secrets.compare_digest(challenge, expected)):
                _finish_failure(user_id, raw, p, "failed", "invalid_provider_response")
                return status(user_id)
            _exchange_code(user_id, raw, p, authorization_code, verifier, DEVICE_CALLBACK, lease)
    return status(user_id)


def cancel(user_id: str, session_id: str) -> Record:
    for _ in range(8):
        raw, p = store.read(user_id, "pending")
        if p is None or not secrets.compare_digest(_text(p.get("session_id")), session_id):
            raise CodexError("session_not_found", 404)
        if p.get("state") not in ACTIVE:
            return status(user_id)
        safe = {"session_id": session_id, "state": "cancelled", "expires_at": p.get("expires_at"), "flow": p.get("flow", "device")}
        if store.compare_write(user_id, {"pending": raw}, {"pending": (safe, 60)}):
            return status(user_id)
    raise CodexError("operation_in_progress", 409)


def disconnect(user_id: str) -> Record:
    for _ in range(8):
        p, _ = store.read(user_id, "pending")
        c, _ = store.read(user_id, "credentials")
        if store.compare_write(user_id, {"pending": p, "credentials": c},
                               {"pending": (None, None), "credentials": (None, None),
                                "subscription_usage": (None, None), "subscription_usage_lock": (None, None)}):
            return status(user_id)
    raise CodexError("operation_in_progress", 409)


def refresh(user_id: str) -> Record:
    with store.locked(user_id) as lease:
        raw, cred = store.read(user_id, "credentials")
        if not cred or not cred.get("refresh_token") or cred.get("needs_reauth"):
            raise CodexError("reconnect_required", 409)
        if cred.get("refreshing"):
            raise CodexError("refresh_interrupted", 409)
        if _number(cred.get("expires_at")) > time.time() + 120:
            return status(user_id)
        cred["refreshing"] = True  # Crash/ambiguous delivery must not reuse this rotating token.
        if not store.compare_write(user_id, {"credentials": raw}, {"credentials": (cred, None)}):
            raise CodexError("session_changed", 409)
        raw, _ = store.read(user_id, "credentials")
        try:
            lease.check()
            code, data, _ = _post("/oauth/token", {"grant_type": "refresh_token",
                "client_id": CLIENT_ID, "refresh_token": _text(cred.get("refresh_token"))})
            if code == 200:
                new = _credential(data, cred)
            elif code == 401 or _error(data) in {"invalid_grant", "refresh_token_reused", "refresh_token_expired", "refresh_token_invalidated"}:
                new = {k: cred.get(k) for k in ("plan", "display_name", "expires_at")}
                new.update(needs_reauth=True, error="reconnect_required")
            else:
                cred.pop("refreshing", None)
                store.compare_write(user_id, {"credentials": raw}, {"credentials": (cred, None)})
                raise CodexError("provider_rate_limited" if code == 429 else "provider_error", 502)
            lease.check()
            if not store.compare_write(user_id, {"credentials": raw}, {"credentials": (new, None)}):
                raise CodexError("session_changed", 409)
        except CodexError as exc:
            if exc.code == "provider_unreachable":
                cred.pop("refreshing", None)  # Connect failed before sending; safe to keep old credentials.
                store.compare_write(user_id, {"credentials": raw}, {"credentials": (cred, None)})
            # Other uncertain errors leave the in-flight marker; require reauthorization.
            raise
    return status(user_id)
