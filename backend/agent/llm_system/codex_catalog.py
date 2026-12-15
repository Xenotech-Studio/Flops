"""Per-owner Codex catalog, with real Flops identity and no CLI discovery."""
from __future__ import annotations

from collections.abc import Mapping
import re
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
_SCHEMA_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def catalog_schema_version(user_id: str) -> str:
    """Resolve the catalog wire-schema selector for an owner (default 0.170.0)."""
    if not user_id or user_id == OFFICIAL_OWNER:
        return CATALOG_SCHEMA_VERSION
    try:
        import config as _config
    except ImportError:
        return CATALOG_SCHEMA_VERSION
    overrides: Any = getattr(_config, "CODEX_CATALOG_SCHEMA_VERSION_BY_OWNER", None)
    if not isinstance(overrides, Mapping):
        return CATALOG_SCHEMA_VERSION
    raw = cast(Mapping[Any, Any], overrides).get(user_id)
    if isinstance(raw, str):
        candidate = raw.strip()
        if _SCHEMA_VERSION_RE.fullmatch(candidate):
            return candidate
    return CATALOG_SCHEMA_VERSION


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
    schema_version = catalog_schema_version(user_id)
    try:
        result = _get(f"/models?client_version={schema_version}", str(cred["access_token"]))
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
    current.update(models=models, models_at=int(time.time()), catalog_schema_version=schema_version)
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
        safe["service_tiers"] = _parse_service_tiers(row.get("service_tiers"))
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


SPEED_MODES = ("fast", "ultrafast")
SPEED_PREFERENCES = ("standard", "fast", "ultrafast")
SPEED_TO_WIRE_TIER: dict[str, str] = {"fast": "priority", "ultrafast": "ultrafast"}
_WIRE_TIER_TO_SPEED: dict[str, str] = {"priority": "fast", "fast": "fast", "ultrafast": "ultrafast"}
_WIRE_TIER_ORDER = ("priority", "ultrafast")


def _parse_service_tiers(raw: Any) -> list[Record]:
    """Parse official Codex ModelInfo.service_tiers into canonical wire tier entries.

    Only explicit service_tiers declared by the owner's /models response are trusted;
    deprecated additional_speed_tiers and reasoning efforts (e.g. ultra) are never inferred here.
    """
    if not isinstance(raw, list):
        return []
    by_wire_id: dict[str, Record] = {}
    for candidate in cast(list[Any], raw):
        if not isinstance(candidate, dict):
            continue
        item = cast(Record, candidate)
        raw_id = item.get("id")
        if not isinstance(raw_id, str):
            continue
        speed = _WIRE_TIER_TO_SPEED.get(raw_id.strip().lower())
        if speed is None:
            continue
        wire_id = SPEED_TO_WIRE_TIER[speed]
        if wire_id in by_wire_id:
            continue
        entry: Record = {"id": wire_id}
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            entry["name"] = name.strip()[:64]
        desc = item.get("description")
        if isinstance(desc, str) and desc.strip():
            entry["description"] = desc.strip()[:256]
        by_wire_id[wire_id] = entry
    return [by_wire_id[tid] for tid in _WIRE_TIER_ORDER if tid in by_wire_id]


def model_speed_modes(model_id: str) -> list[str]:
    """Return speed modes ('fast', 'ultrafast') explicitly declared in this owner's catalog."""
    raw_tiers = model_metadata(model_id).get("service_tiers")
    if not isinstance(raw_tiers, list):
        return []
    found: set[str] = set()
    for item in cast(list[Any], raw_tiers):
        if not isinstance(item, dict):
            continue
        tid = cast(Record, item).get("id")
        if isinstance(tid, str):
            speed = _WIRE_TIER_TO_SPEED.get(tid.strip().lower())
            if speed is not None:
                found.add(speed)
    return [mode for mode in SPEED_MODES if mode in found]


class SpeedPreferenceError(ValueError):
    """Explicit rejection for invalid, cross-owner, or unsupported speed preferences."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def normalize_speed_preference(raw: Any) -> str:
    """Normalize client speed_preference; None/empty/'standard' -> 'standard'."""
    if raw is None:
        return "standard"
    if not isinstance(raw, str):
        raise SpeedPreferenceError(
            "invalid_speed_preference",
            "speed_preference 须为 'standard'、'fast' 或 'ultrafast'。",
            400,
        )
    value = raw.strip().lower()
    if not value or value == "standard":
        return "standard"
    if value in SPEED_MODES:
        return value
    raise SpeedPreferenceError(
        "invalid_speed_preference",
        f"不支持的速度偏好 '{raw.strip()}'，仅支持 'standard'、'fast' 或 'ultrafast'。",
        400,
    )


def resolve_speed_preference(user_id: str, model_id: str, raw: Any) -> tuple[str, str | None]:
    """Validate speed_preference against the actual owner, provider, and cached catalog.

    Returns (normalized_preference, wire_service_tier_or_none). Never downgrades silently.
    """
    pref = normalize_speed_preference(raw)
    if pref == "standard":
        return ("standard", None)
    owner, market = split_owner(str(model_id or "").strip())
    if not is_codex_market_id(market):
        raise SpeedPreferenceError(
            "speed_preference_unsupported_provider",
            f"当前模型不支持速度偏好 '{pref}'（仅支持已声明该加速档的 Codex 订阅模型）。",
            400,
        )
    if not owner or owner == OFFICIAL_OWNER or owner != user_id:
        raise SpeedPreferenceError(
            "speed_preference_owner_mismatch",
            "Codex 模型归属与当前账号不匹配，无法使用加速档位。",
            403,
        )
    if not has_connection(user_id):
        raise SpeedPreferenceError(
            "speed_preference_codex_disconnected",
            "Codex 订阅未连接或授权已失效，无法使用加速档位。",
            400,
        )
    supported = model_speed_modes(model_id)
    if pref not in supported:
        raise SpeedPreferenceError(
            "speed_preference_unsupported_model",
            f"当前账号下的模型 {market} 未声明支持 '{pref}' 速度档位。",
            400,
        )
    return (pref, SPEED_TO_WIRE_TIER[pref])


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
