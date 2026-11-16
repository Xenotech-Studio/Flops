"""Current user's Codex quota, separate from inference usage and SIWC.

Only allowlisted numbers leave this module. The encrypted, short-lived Redis
cache and query lease are user/provider scoped. Credential rotation/reconnection
invalidates the snapshot without persisting any token or upstream account ID.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from typing import Any, Literal, cast
from typing_extensions import TypedDict

import httpx
from fastapi import APIRouter, Depends, Response

from subsystems.auth_system.current_user import get_current_user_id
from . import codex_catalog as catalog, codex_tokens as store
from .codex_tokens import CodexError, Record
from .proxy_config import get_proxy_url

QUOTA_URL = "https://chatgpt.com/backend-api/wham/usage"
CACHE_SECONDS = 60
MAX_STALE_SECONDS = 86400
QUERY_LEASE_SECONDS = 60
WAIT_SECONDS = 32
CACHE_KIND = "subscription_usage"
LOCK_KIND = "subscription_usage_lock"


class SubscriptionWindow(TypedDict):
    kind: Literal["weekly", "primary", "secondary"]
    window_seconds: int
    used_percent: float | None
    remaining_percent: float | None
    resets_at: int | None


class SubscriptionUsage(TypedDict):
    provider: Literal["codex"]
    label: str
    status: Literal["ok", "unknown", "error"]
    queried_at: int | None
    stale: bool
    windows: list[SubscriptionWindow]


def _empty(status: Literal["unknown", "error"] = "unknown") -> SubscriptionUsage:
    return {"provider": "codex", "label": "Codex", "status": status,
            "queried_at": None, "stale": False, "windows": []}


def _integer(value: Any, minimum: int = 0) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= minimum else None


def normalize_quota(raw: Record, queried_at: int) -> SubscriptionUsage:
    """Codex's main rate_limit pool only; code review and credits are distinct."""
    result = _empty()
    result["queried_at"] = queried_at
    limits = raw.get("rate_limit")
    if not isinstance(limits, dict):
        return result
    limits = cast(Record, limits)
    for name in ("primary", "secondary"):
        window = limits.get(name + "_window")
        if not isinstance(window, dict):
            continue
        window = cast(Record, window)
        seconds = _integer(window.get("limit_window_seconds"), 1)
        if seconds is None:
            continue  # No invented duration or assumed secondary=weekly mapping.
        reported = window.get("used_percent")
        used = float(reported) if isinstance(reported, (int, float)) and not isinstance(reported, bool) and 0 <= reported <= 100 else None
        kind: Literal["weekly", "primary", "secondary"] = "weekly" if seconds == 604800 else name
        result["windows"].append({"kind": kind, "window_seconds": seconds,
            "used_percent": used, "remaining_percent": round(100 - used, 8) if used is not None else None,
            "resets_at": _integer(window.get("reset_at"))})
    if any(window["used_percent"] is not None for window in result["windows"]):
        result["status"] = "ok"
    return result


def query_codex_quota(access_token: str) -> Record:
    """One authenticated GET, existing headers/proxy, no inference or retries."""
    headers = {**catalog.auth_headers(access_token), "Authorization": "Bearer " + access_token,
               "Accept": "application/json"}
    async def fetch() -> Record:
        async with httpx.AsyncClient(proxy=get_proxy_url(), trust_env=False, timeout=10, follow_redirects=False) as client:
            async with client.stream("GET", QUOTA_URL, headers=headers) as response:
                if response.status_code != 200:
                    raise CodexError("quota_unavailable", response.status_code)
                media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media != "application/json" and not media.endswith("+json"):
                    raise CodexError("invalid_quota_response", 502)
                body = bytearray()
                async for part in response.aiter_bytes():
                    body.extend(part)
                    if len(body) > 128 * 1024:
                        raise CodexError("invalid_quota_response", 502)
                data: Any = json.loads(body)
                if not isinstance(data, dict):
                    raise CodexError("invalid_quota_response", 502)
                data = cast(Record, data)
                if data.get("error"):
                    raise CodexError("invalid_quota_response", 502)
                return data

    async def bounded() -> Record:
        return await asyncio.wait_for(fetch(), timeout=20)

    try:
        # This helper runs in the request's worker thread. The total deadline also
        # covers headers/trickling responses; closing the client releases its socket.
        return asyncio.run(bounded())
    except (asyncio.TimeoutError, httpx.HTTPError, ValueError):
        raise CodexError("quota_unavailable", 502) from None


def _snapshot(user_id: str) -> bytes | None:
    # Existing connection semantics include needs_reauth and interrupted rotation.
    if not catalog.has_connection(user_id):
        return None
    raw, _ = store.read(user_id, "credentials")
    return raw


def _binding(raw: bytes) -> str:
    # Deliberately also invalidates on refresh/catalog update. No account claim or
    # token is extracted; old authorization snapshots can never supply new usage.
    return hashlib.sha256(raw).hexdigest()


def _cached(user_id: str, raw: bytes) -> Record:
    _, cached = store.read(user_id, CACHE_KIND)
    return cached if cached and cached.get("binding") == _binding(raw) else {}


def _last_good(cached: Record) -> SubscriptionUsage | None:
    good = cached.get("last_good")
    if not isinstance(good, dict):
        return None
    good = cast(SubscriptionUsage, good)
    at = good.get("queried_at")
    return good if at is not None and 0 <= time.time() - at < MAX_STALE_SECONDS else None


def _fallback(cached: Record, status: Literal["unknown", "error"]) -> SubscriptionUsage:
    good = _last_good(cached)
    return {**good, "status": status, "stale": True} if good is not None else _empty(status)


def _fresh(cached: Record) -> SubscriptionUsage | None:
    checked = cached.get("checked_at")
    if isinstance(checked, (int, float)) and 0 <= time.time() - checked < CACHE_SECONDS:
        view = cached.get("view")
        if isinstance(view, dict):
            return cast(SubscriptionUsage, view)
    return None


def _query_and_cache(user_id: str, owner: bytes) -> SubscriptionUsage | None:
    raw = _snapshot(user_id)
    if raw is None:
        return None
    cached = _cached(user_id, raw)
    fresh = _fresh(cached)
    if fresh is not None:
        return fresh
    try:
        credential = catalog.credential(user_id)  # Existing rotating-token lease/CAS.
        current, current_credential = store.read(user_id, "credentials")
        if current is None or not current_credential or current_credential.get("access_token") != credential.get("access_token"):
            return None
        raw = current
        cached = _cached(user_id, raw)
        result = normalize_quota(query_codex_quota(str(credential["access_token"])), int(time.time()))
    except Exception:
        # Provider bodies, account claims and transport exceptions never leave this seam.
        result = _fallback(cached, "error")
    if _snapshot(user_id) != raw:
        return None  # Disconnect/reconnect/rotation won. Never return the former pool.
    record: Record = {"binding": _binding(raw), "checked_at": time.time(), "view": result,
                      "last_good": result if result["status"] == "ok" else _last_good(cached)}
    if not store.compare_write(user_id, {"credentials": raw, LOCK_KIND: owner},
                               {CACHE_KIND: (record, MAX_STALE_SECONDS)}):
        return None
    return result


def codex_subscription_usage(user_id: str) -> SubscriptionUsage | None:
    raw = _snapshot(user_id)
    if raw is None:
        return None
    cached = _cached(user_id, raw)
    fresh = _fresh(cached)
    if fresh is not None:
        return fresh if _snapshot(user_id) == raw else None
    nonce = secrets.token_hex(24)
    if store.compare_write(user_id, {LOCK_KIND: None}, {LOCK_KIND: ({"owner": nonce}, QUERY_LEASE_SECONDS)}):
        owner, lease = store.read(user_id, LOCK_KIND)
        if owner is None or not lease or lease.get("owner") != nonce:
            return None
        try:
            return _query_and_cache(user_id, owner)
        finally:
            # Exact owner compare: cannot release a replacement lease.
            store.compare_write(user_id, {LOCK_KIND: owner}, {LOCK_KIND: (None, None)})
    # Another worker is fetching. Warm readers get an explicitly stale snapshot;
    # cold readers join for a bounded time without issuing a duplicate GET.
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        if _snapshot(user_id) != raw:
            return None
        cached = _cached(user_id, raw)
        fresh = _fresh(cached)
        if fresh is not None:
            return fresh
        fallback = _fallback(cached, "unknown")
        if fallback["stale"] or time.monotonic() >= deadline or store.read(user_id, LOCK_KIND)[0] is None:
            return fallback
        time.sleep(0.05)  # Runs in the request's thread, never the event loop/background job.


router = APIRouter(prefix="/api/user")


@router.get("/subscription-usage")
async def subscription_usage(response: Response, user_id: str = Depends(get_current_user_id)) -> dict[str, list[SubscriptionUsage]]:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    try:
        item = await asyncio.to_thread(codex_subscription_usage, user_id)
    except Exception:
        # Storage/connection identity unavailable: do not expose an unverified pool.
        item = None
    return {"subscriptions": [item] if item is not None else []}
