"""
执行器（Core）与服务器兼容策略：最低支持的 Core 版本，可从 config 覆盖。
"""

from __future__ import annotations

from typing import Optional

try:
    from config import MIN_SUPPORTED_CORE_VERSION as _CFG_MIN  # type: ignore
except Exception:
    _CFG_MIN = None

from releasing_system.catalog import compare_semver

_DEFAULT_MIN = "0.0.0"

MIN_SUPPORTED_CORE_VERSION = str(_CFG_MIN).strip() if _CFG_MIN else _DEFAULT_MIN
if not MIN_SUPPORTED_CORE_VERSION:
    MIN_SUPPORTED_CORE_VERSION = _DEFAULT_MIN


def core_version_reported_effective(reported: Optional[str]) -> str:
    """未上报时视为 0.0.0（旧客户端）；与 MIN 比较时由运维将 MIN 设为 0.0.0 可放行全部旧端。"""
    s = (reported or "").strip()
    return s if s else "0.0.0"


def is_core_version_supported(reported: Optional[str]):
    """
    返回 (ok, effective_version, error_message)。
    error_message 仅在 ok=False 时供 auth_fail 使用。
    """
    eff = core_version_reported_effective(reported)
    if compare_semver(eff, MIN_SUPPORTED_CORE_VERSION) >= 0:
        return True, eff, ""
    return (
        False,
        eff,
        f"Executor Core too old (reported {eff}, minimum supported is {MIN_SUPPORTED_CORE_VERSION}). Please update Flops Desktop or headless bundle.",
    )
