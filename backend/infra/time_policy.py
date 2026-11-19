"""Timezone rules shared by the product layer.

Absolute instants are represented in UTC (or as numeric Unix epochs).  The
only compatibility exception is an old ISO value without an offset: it is a
wall-clock value in ``Asia/Shanghai``.  This module deliberately never asks
the operating system for its timezone, so a request has the same result on a
Shanghai, Los Angeles, or UTC host.

The identity-scoped preference is stored in Redis db 7 alongside the user
record.  FlowTaskServer uses the same key directly, which keeps the setting
consistent for web, desktop, standalone FlowTask, and server-side memory.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


LEGACY_NAIVE_TIME_ZONE = "Asia/Shanghai"
DEFAULT_USER_TIME_ZONE = LEGACY_NAIVE_TIME_ZONE
USER_TIME_ZONE_KEY = "user_timezone:{user_id}"


def normalize_time_zone(value: Any, default: str = DEFAULT_USER_TIME_ZONE) -> str:
    """Return a valid IANA name, falling back only for stored/missing values."""
    candidate = str(value or "").strip() or default
    try:
        return ZoneInfo(candidate).key
    except ZoneInfoNotFoundError:
        if candidate == LEGACY_NAIVE_TIME_ZONE:
            return LEGACY_NAIVE_TIME_ZONE
        return normalize_time_zone(default, LEGACY_NAIVE_TIME_ZONE)


def require_time_zone(value: Any) -> str:
    """Validate an API-supplied IANA name without accepting a typo silently."""
    candidate = str(value or "").strip()
    if not candidate:
        raise ValueError("time_zone is required")
    try:
        return ZoneInfo(candidate).key
    except ZoneInfoNotFoundError as exc:
        raise ValueError("time_zone must be a valid IANA timezone") from exc


def zone_for(value: Any, default: str = DEFAULT_USER_TIME_ZONE) -> ZoneInfo:
    return ZoneInfo(normalize_time_zone(value, default))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(value: datetime | None = None, *, timespec: str = "microseconds") -> str:
    """Encode an absolute instant with an explicit UTC offset (``Z``)."""
    current = parse_instant(value) if value is not None else utc_now()
    text = current.isoformat() if timespec == "auto" else current.isoformat(timespec=timespec)
    return text.replace("+00:00", "Z")


def parse_instant(value: Any, *, naive_time_zone: str | None = LEGACY_NAIVE_TIME_ZONE) -> datetime:
    """Parse an absolute instant to UTC without consulting the process timezone.

    Numeric values are Unix epochs.  Values with an absolute magnitude of at
    least 10^11 are interpreted as epoch milliseconds, matching browser
    ``Date`` values; smaller values are epoch seconds.  This preserves the
    instant represented by historical epoch data instead of retiming it.
    """
    if isinstance(value, bool):
        raise ValueError("boolean is not a datetime")
    if isinstance(value, (int, float)):
        seconds = float(value)
        if abs(seconds) >= 100_000_000_000:
            seconds /= 1000.0
        return datetime.fromtimestamp(seconds, timezone.utc)
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty datetime")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    else:
        raise ValueError("datetime must be ISO-8601 or a Unix epoch")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        if naive_time_zone is None:
            raise ValueError("persisted instant is missing an offset")
        parsed = parsed.replace(tzinfo=zone_for(naive_time_zone, LEGACY_NAIVE_TIME_ZONE))
    return parsed.astimezone(timezone.utc)


def normalize_instant(value: Any, *, naive_time_zone: str = LEGACY_NAIVE_TIME_ZONE) -> Any:
    """Canonicalize ISO values while retaining a numeric epoch's representation.

    An epoch already declares an absolute instant.  Keeping it numeric avoids
    needless write churn and, more importantly, prevents a future reader from
    mistaking a rewritten wall-clock string for legacy local time.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        parse_instant(value, naive_time_zone=naive_time_zone)  # validate range
        return value
    return utc_iso(parse_instant(value, naive_time_zone=naive_time_zone), timespec="auto")


def naive_clock_matches_utc(value: Any, epoch: Any) -> bool:
    """Recognize a legacy UTC clock using a corresponding numeric epoch."""
    if not isinstance(value, str) or not isinstance(epoch, (int, float)) or isinstance(epoch, bool):
        return False
    try:
        clock = datetime.fromisoformat(value.strip())
        return clock.utcoffset() is None and abs(
            clock.replace(tzinfo=timezone.utc).timestamp() - epoch
        ) <= 2
    except (ValueError, OSError, OverflowError):
        return False



def _decode_redis_text(raw: Any) -> str:
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")


def get_user_time_zone(redis_client: Any, user_id: str) -> str:
    """Read a user's setting; old/missing users retain Shanghai compatibility."""
    uid = str(user_id or "").strip()
    if not uid:
        return DEFAULT_USER_TIME_ZONE
    try:
        raw = redis_client.get(USER_TIME_ZONE_KEY.format(user_id=uid))
    except Exception:
        raw = None
    return normalize_time_zone(_decode_redis_text(raw)) if raw else DEFAULT_USER_TIME_ZONE


def set_user_time_zone(redis_client: Any, user_id: str, time_zone: Any) -> str:
    """Persist only the caller's validated IANA timezone preference."""
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    normalized = require_time_zone(time_zone)
    redis_client.set(USER_TIME_ZONE_KEY.format(user_id=uid), normalized)
    return normalized


def user_local_date(redis_client: Any, user_id: str, now: datetime | None = None) -> date:
    """Calendar-day boundary for user-scoped features such as daily memory."""
    instant = parse_instant(now) if now is not None else utc_now()
    return instant.astimezone(zone_for(get_user_time_zone(redis_client, user_id))).date()


__all__ = [
    "DEFAULT_USER_TIME_ZONE",
    "LEGACY_NAIVE_TIME_ZONE",
    "USER_TIME_ZONE_KEY",
    "get_user_time_zone",
    "normalize_instant",
    "normalize_time_zone",
    "parse_instant",
    "require_time_zone",
    "set_user_time_zone",
    "user_local_date",
    "utc_iso",
    "utc_now",
    "zone_for",
]
