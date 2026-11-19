"""Per-owner Codex catalog, with real Flops identity and no CLI discovery."""
from __future__ import annotations

import time
from typing import Any, cast

import httpx

from agent.llm_system.context_window import ContextWindowInfo, window_info
from agent.llm_system.model_identity import OFFICIAL_OWNER, split_owner
from agent.llm_system.proxy_config import get_proxy_url
from . import codex_oauth as oauth, codex_tokens as store
from .codex_tokens import CodexError, Record

API_BASE = "https://chatgpt.com/backend-api/codex"
PROVIDER_KEY = "codex"
MARKET_PREFIX = "codex/"
# Keep our application identity distinct from the catalog wire-schema selector.
FLOPS_VERSION = "0.1.5"
# OpenAI's gateway contract uses this query to select ModelsResponse/ModelInfo.
# Our parser follows the public rust-v0.170.0 schema, not an installed CLI:
# https://learn.chatgpt.com/docs/enterprise/roll-out-a-gateway.md
# No Codex UA, originator, installation discovery or version header is sent.
CATALOG_SCHEMA_VERSION = "0.170.0"
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def is_codex_market_id(value: str) -> bool:
    return value.startswith(MARKET_PREFIX)


def credential(user_id: str) -> Record:
    _, cred = store.read(user_id, "credentials")
    if not cred or not cred.get("access_token") or cred.get("needs_reauth"):
        raise CodexError("reconnect_required", 401)
    expiry = cred.get("expires_at")
    if cred.get("refreshing"):
        if not store.is_locked(user_id):
            raise CodexError("refresh_interrupted", 401)
        # A single holder is rotating. Other requests can still use an unexpired
        # access token; they never reuse/refresh the old rotating refresh token.
        if isinstance(expiry, (int, float)) and expiry > time.time() + 5:
            return cred
        raise CodexError("operation_in_progress", 503)
    if not isinstance(expiry, (int, float)) or expiry <= time.time() + 120:
        oauth.refresh(user_id)
        _, cred = store.read(user_id, "credentials")
        if not cred or not cred.get("access_token") or cred.get("needs_reauth"):
            raise CodexError("reconnect_required", 401)
    return cred


def auth_headers(access_token: str) -> dict[str, str]:
    headers = {"User-Agent": f"Flops/{FLOPS_VERSION} (Codex integration)", "originator": "flops",
               "OpenAI-Beta": "responses=experimental"}
    # Authenticated issuer data; no caller-controlled account/header override.
    claims = oauth.token_claims(access_token)
    auth = claims.get("https://api.openai.com/auth")
    account = cast(Record, auth).get("chatgpt_account_id") if isinstance(auth, dict) else None
    if isinstance(account, str) and account.isascii() and 0 < len(account) <= 256 and all(32 <= ord(c) < 127 for c in account):
        headers["chatgpt-account-id"] = account
    return headers


def _get(path: str, access_token: str) -> Record:
    headers = {**auth_headers(access_token), "Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    try:
        with httpx.Client(proxy=get_proxy_url(), trust_env=False, timeout=30, follow_redirects=False) as client:
            with client.stream("GET", API_BASE + path, headers=headers) as response:
                if response.status_code != 200:
                    raise CodexError("catalog_unauthorized" if response.status_code == 401 else
                                     "catalog_access_denied" if response.status_code == 403 else
                                     "provider_rate_limited" if response.status_code == 429 else "catalog_unavailable", response.status_code)
                media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json" and not media_type.endswith("+json"):
                    raise CodexError("invalid_catalog", 502)
                body = bytearray()
                for part in response.iter_bytes():
                    body.extend(part)
                    if len(body) > 8 * 1024 * 1024:
                        raise CodexError("invalid_catalog", 502)
                import json
                value: Any = json.loads(body)
                if not isinstance(value, dict):
                    raise CodexError("invalid_catalog", 502)
                value = cast(Record, value)
                if value.get("error"):
                    raise CodexError("catalog_unavailable", 502)
                return value
    except (httpx.HTTPError, ValueError):
        raise CodexError("catalog_unavailable", 502) from None


def refresh_models(user_id: str) -> Record:
    cred = credential(user_id)
    # A catalog GET never rotates a token. CAS guards disconnect/reconnect while it runs.
    raw, current = store.read(user_id, "credentials")
    if not current or current.get("access_token") != cred.get("access_token"):
        raise CodexError("session_changed", 409)
    try:
        result = _get(f"/models?client_version={CATALOG_SCHEMA_VERSION}", str(cred["access_token"]))
        models = _parse_models(result)
    except CodexError as exc:
        # Only fixed local codes/status are stored. Preserve the last successful
        # directory and authorization; a racing refresh/disconnect wins the CAS.
        current.update(catalog_error=exc.code, catalog_error_status=exc.status,
                       catalog_checked_at=int(time.time()))
        store.compare_write(user_id, {"credentials": raw}, {"credentials": (current, None)})
        raise
    current.pop("catalog_error", None)
    current.pop("catalog_error_status", None)
    current.update(models=models, models_at=int(time.time()), catalog_schema_version=CATALOG_SCHEMA_VERSION)
    current["catalog_checked_at"] = current["models_at"]
    if not store.compare_write(user_id, {"credentials": raw}, {"credentials": (current, None)}):
        raise CodexError("session_changed", 409)
    return {"models": models, "queried_at": current["models_at"]}


def _parse_models(result: Record) -> list[Record]:
    items = result.get("models")
    if not isinstance(items, list):
        raise CodexError("invalid_catalog", 502)
    if not items:
        raise CodexError("catalog_empty", 502)
    models: list[Record] = []
    for candidate in cast(list[Any], items):
        if not isinstance(candidate, dict):
            continue
        row = cast(Record, candidate)
        slug = row.get("slug")
        if not isinstance(slug, str) or not slug.strip() or row.get("visibility") == "hide":
            continue
        safe: Record = {"slug": slug, "display_name": row.get("display_name") or slug}
        for name in ("context_window", "max_context_window", "max_input_tokens", "max_output_tokens"):
            value = row.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                safe[name] = value
        levels = row.get("supported_reasoning_levels")
        supported = [cast(Record, level).get("effort") for level in cast(list[Any], levels)
                     if isinstance(level, dict)] if isinstance(levels, list) else []
        safe["supported_reasoning_levels"] = [e for e in EFFORTS if e in supported]
        default = row.get("default_reasoning_level")
        if default in safe["supported_reasoning_levels"]:
            safe["default_reasoning_level"] = default
        # Official ModelInfo omits this field when true (serde default_true);
        # absence is an explicit Codex protocol default, not a guessed capability.
        safe["supports_reasoning_summaries"] = row.get("supports_reasoning_summary_parameter", True) is True
        modalities = row.get("input_modalities")
        safe["input_modalities"] = [v for v in cast(list[Any], modalities) if v in ("text", "image")] if isinstance(modalities, list) else []
        if row.get("web_search_tool_type") in ("text", "text_and_image"):
            safe["web_search_tool_type"] = row["web_search_tool_type"]
        models.append(safe)
    if not models:
        raise CodexError("catalog_no_visible_models", 502)
    return models


def _connection_usable(user_id: str, cred: Record | None) -> bool:
    # Match OAuth status after a worker exits during a rotating-token exchange.
    # The catalog must not advertise callable models until that account reconnects.
    return bool(cred and cred.get("access_token") and not cred.get("needs_reauth")
                and not (cred.get("refreshing") and not store.is_locked(user_id)))


def has_connection(user_id: str) -> bool:
    try:
        _, cred = store.read(user_id, "credentials")
        return _connection_usable(user_id, cred)
    except CodexError:
        return False


def cached_models(user_id: str) -> list[Record]:
    if not user_id or user_id == OFFICIAL_OWNER:
        return []
    try:
        _, cred = store.read(user_id, "credentials")
    except CodexError:
        return []
    if not _connection_usable(user_id, cred):
        return []
    assert cred is not None
    models = cred.get("models")
    return cast(list[Record], models) if isinstance(models, list) else []


def model_metadata(model_id: str) -> Record:
    owner, market = split_owner(model_id)
    if not owner or not market.startswith(MARKET_PREFIX):
        return {}
    slug = market[len(MARKET_PREFIX):]
    return next((dict(row) for row in cached_models(owner) if row.get("slug") == slug), cast(Record, {}))


def model_reasoning_efforts(model_id: str) -> list[str]:
    return [e for e in EFFORTS if e in (model_metadata(model_id).get("supported_reasoning_levels") or [])]


def model_window_info(model_id: str) -> ContextWindowInfo:
    meta = model_metadata(model_id)
    value = meta.get("context_window") or meta.get("max_context_window")
    # Codex ModelInfo::resolved_context_window explicitly uses max only when base is absent.
    # This is channel-specific and does not change SIWC semantics.
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return window_info(32768, "default")
    info = window_info(value, "provider")
    owner, _ = split_owner(model_id)
    if owner:
        _, cred = store.read(owner, "credentials")
        when = (cred or {}).get("models_at")
        if isinstance(when, int) and when > 0:
            info["queried_at"] = when
    return info
