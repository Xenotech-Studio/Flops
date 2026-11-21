"""Whitelisted Codex subscription rate-limit projection and formatting.

Server-side boundary for Codex subscription quota reported by executors.
Strictly strips non-whitelisted fields, never fabricates zero percentages or
unreported windows, and never affects Claude / AGY / Cursor / Flops subagents.
"""
from __future__ import annotations

import math
from typing import Any, cast

from .api import redact

QUOTA_CAPABILITY = "executor.codex.quota.v1"

_VALID_STATUSES = frozenset({"ok", "stale", "unknown", "unsupported"})
_VALID_BUCKETS = frozenset({"primary", "secondary"})
_VALID_PLAN_TYPES = frozenset({
    "free", "go", "plus", "pro", "prolite", "team",
    "self_serve_business_prolite", "self_serve_business_usage_based",
    "business", "ent26", "enterprise_cbp_automation", "enterprise_cbp_usage_based",
    "enterprise", "edu", "edu_plus", "edu_pro", "unknown",
})


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clean_percent(value: Any) -> int | float | None:
    if not _is_finite_number(value):
        return None
    num = float(value)
    if num < 0:
        return None
    return int(num) if num.is_integer() else round(num, 2)


def _clean_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer() and value > 0:
        return int(value)
    return None


def _clean_str(value: Any, max_len: int = 128) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return redact(cleaned)[:max_len]


def unsupported_codex_subscription_quota(source: str, error_code: str, reason: str) -> dict[str, Any]:
    return {
        "provider": "codex",
        "kind": "subscription_rate_limits",
        "status": "unsupported",
        "stale": True,
        "source": _clean_str(source, 64) or "unsupported",
        "observed_at": None,
        "windows": [],
        "error_code": _clean_str(error_code, 64) or "unsupported",
        "reason": redact(str(reason or ""))[:300],
    }


def sanitize_codex_subscription_quota(raw: Any) -> dict[str, Any] | None:
    """Validate and whitelist a Codex subscription_quota object at the backend boundary."""
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    provider = _clean_str(data.get("provider"), 32)
    if provider is not None and provider.lower() != "codex":
        return None
    kind = _clean_str(data.get("kind"), 64)
    if kind is not None and kind != "subscription_rate_limits":
        return None
    status = str(data.get("status") or "").strip().lower()
    if status not in _VALID_STATUSES:
        return None

    windows_out: list[dict[str, Any]] = []
    raw_windows = data.get("windows")
    if isinstance(raw_windows, list):
        for item in cast(list[Any], raw_windows)[:16]:
            if not isinstance(item, dict):
                continue
            w = cast(dict[str, Any], item)
            bucket = str(w.get("bucket") or "").strip().lower()
            if bucket not in _VALID_BUCKETS:
                continue
            used = _clean_percent(w.get("used_percent"))
            if used is None:
                continue
            row: dict[str, Any] = {"bucket": bucket, "used_percent": used}
            limit_id = _clean_str(w.get("limit_id"), 128)
            if limit_id:
                row["limit_id"] = limit_id
            limit_name = _clean_str(w.get("limit_name"), 128)
            if limit_name:
                row["limit_name"] = limit_name
            rem = _clean_percent(w.get("remaining_percent"))
            if rem is not None and 0 <= rem <= 100:
                row["remaining_percent"] = rem
            elif 0 <= used <= 100:
                calc = 100 - used
                row["remaining_percent"] = int(calc) if isinstance(used, int) else round(calc, 2)
            dur = _clean_positive_int(w.get("window_duration_mins"))
            if dur is not None:
                row["window_duration_mins"] = dur
            resets = _clean_positive_int(w.get("resets_at"))
            if resets is not None:
                row["resets_at"] = resets
            resets_iso = _clean_str(w.get("resets_at_iso"), 64)
            if resets_iso:
                row["resets_at_iso"] = resets_iso
            windows_out.append(row)

    observed_at = _clean_str(data.get("observed_at"), 64)
    queried_at = _clean_str(data.get("queried_at"), 64)
    stale = bool(data.get("stale")) if isinstance(data.get("stale"), bool) else (status != "ok")
    if status == "ok" and not windows_out:
        status = "unknown"
    if status == "stale" and not windows_out:
        status = "unknown"

    out: dict[str, Any] = {
        "provider": "codex",
        "kind": "subscription_rate_limits",
        "status": status,
        "stale": stale,
        "source": _clean_str(data.get("source"), 64) or "unavailable",
        "observed_at": observed_at,
        "windows": windows_out,
    }
    if queried_at:
        out["queried_at"] = queried_at
    plan_raw = _clean_str(data.get("plan_type"), 64)
    if plan_raw and plan_raw.lower() in _VALID_PLAN_TYPES:
        out["plan_type"] = plan_raw.lower()
    if isinstance(data.get("ordinary_usage_allowed"), bool):
        out["ordinary_usage_allowed"] = data["ordinary_usage_allowed"]
    error_code = _clean_str(data.get("error_code"), 64)
    if error_code:
        out["error_code"] = error_code
    reason = _clean_str(data.get("reason"), 300)
    if reason:
        out["reason"] = reason
    return out


def _format_window_duration(mins: Any) -> str:
    if not isinstance(mins, int) or isinstance(mins, bool) or mins <= 0:
        return ""
    if mins % 1440 == 0:
        return f"{mins // 1440}d"
    if mins % 60 == 0:
        return f"{mins // 60}h"
    return f"{mins}m"


def format_codex_subscription_quota_line(raw: Any) -> str | None:
    """Format a concise Codex subscription quota line for subagent_done notifications.

    Never renders 0% for unknown/unsupported states, never confuses with model
    context tokens, and marks observation time and stale status explicitly.
    """
    quota = sanitize_codex_subscription_quota(raw)
    if quota is None:
        return None
    status = str(quota["status"])
    stale = bool(quota["stale"])
    observed_at = quota.get("observed_at")
    queried_at = quota.get("queried_at")
    plan_type = quota.get("plan_type")
    reason = quota.get("reason")
    windows = cast(list[dict[str, Any]], quota.get("windows") or [])

    if status == "unsupported":
        detail = f"（{reason}）" if reason else ""
        return f"- Codex 订阅额度: 未支持{detail}"

    if not windows:
        meta: list[str] = []
        if stale:
            meta.append("stale")
        if reason:
            meta.append(str(reason))
        if observed_at:
            meta.append(f"观测于 {observed_at}")
        elif queried_at:
            meta.append(f"查询于 {queried_at}")
        suffix = f"（{'；'.join(meta)}）" if meta else ""
        return f"- Codex 订阅额度: 未知{suffix}"

    parts: list[str] = []
    for w in windows:
        label_bits: list[str] = []
        if w.get("limit_name") or w.get("limit_id"):
            label_bits.append(str(w.get("limit_name") or w.get("limit_id")))
        label_bits.append(str(w["bucket"]))
        dur_str = _format_window_duration(w.get("window_duration_mins"))
        if dur_str:
            label_bits.append(dur_str)
        label = " ".join(label_bits)
        used = w["used_percent"]
        extra: list[str] = []
        if "remaining_percent" in w:
            extra.append(f"剩余 {w['remaining_percent']}%")
        if w.get("resets_at_iso"):
            extra.append(f"重置于 {w['resets_at_iso']}")
        elif w.get("resets_at"):
            extra.append(f"重置时间戳 {w['resets_at']}")
        detail = f"（{'，'.join(extra)}）" if extra else ""
        parts.append(f"{label} 已用 {used}%{detail}")

    meta_parts: list[str] = []
    if plan_type:
        meta_parts.append(f"plan={plan_type}")
    if observed_at:
        meta_parts.append(f"观测于 {observed_at}")
    if stale:
        meta_parts.append("stale/非最新")
        if reason:
            meta_parts.append(f"刷新失败: {reason}")
    meta_str = f"（{'；'.join(meta_parts)}）" if meta_parts else ""
    tag = "（stale）" if stale else ""
    return f"- Codex 订阅额度{tag}: {'；'.join(parts)}{meta_str}"
