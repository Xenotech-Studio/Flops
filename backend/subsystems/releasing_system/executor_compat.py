"""
执行器（Core）与服务器兼容策略：最低支持的 Core 版本，可从 config 覆盖。
"""

from __future__ import annotations

from typing import Any, Optional, Tuple, cast

try:
    from config import MIN_SUPPORTED_CORE_VERSION as _CFG_MIN  # type: ignore
except Exception:
    _CFG_MIN = None  # pyright: ignore[reportConstantRedefinition] —— 模块加载期一次性初始化

from subsystems.releasing_system.catalog import compare_semver

_DEFAULT_MIN = "0.0.0"

# config 可选常量：未定义时上方 except 置 None；import 行带 type: ignore 故类型为 Unknown，在此收口
_cfg_min_value = cast(Any, _CFG_MIN)
_cfg_min_str: str = str(_cfg_min_value).strip() if _cfg_min_value else ""
MIN_SUPPORTED_CORE_VERSION: str = _cfg_min_str or _DEFAULT_MIN


def core_version_reported_effective(reported: Optional[str]) -> str:
    """未上报时视为 0.0.0（旧客户端）；与 MIN 比较时由运维将 MIN 设为 0.0.0 可放行全部旧端。"""
    s = (reported or "").strip()
    return s if s else "0.0.0"


def is_core_version_supported(reported: Optional[str]) -> Tuple[bool, str, str]:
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
