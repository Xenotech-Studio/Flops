"""
客户端（前端 App）最低支持版本表：与 executor_compat.py 平行——
那个管 Core 执行器；这里管 web / desktop / mobile 等需要用户主动升级的前端。

数据源 backend/min_supported_versions.json：按 mtime 热加载，不需重启 server。
阈值 0.0.0 视作不强制，便于运维临时放行。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, cast

from subsystems.releasing_system.catalog import compare_semver

_CONFIG_PATH = Path(__file__).resolve().parent.parent / "min_supported_versions.json"
_DEFAULT_TABLE: Dict[str, str] = {
    "web": "0.0.0",
    "desktop": "0.0.0",
    "mobile": "0.0.0",
    "cli": "0.0.0",
}

_lock = threading.Lock()
_cache: Dict[str, str] = dict(_DEFAULT_TABLE)
_loaded_mtime: float = 0.0


def _load_from_disk() -> Dict[str, str]:
    try:
        raw = _CONFIG_PATH.read_text(encoding="utf-8")
        data: Any = json.loads(raw)
    except (OSError, ValueError):
        return dict(_DEFAULT_TABLE)
    platforms: Any = cast(Dict[str, Any], data).get("platforms") if isinstance(data, dict) else None
    if not isinstance(platforms, dict):
        return dict(_DEFAULT_TABLE)
    out: Dict[str, str] = {}
    for k, v in cast(Dict[Any, Any], platforms).items():
        if not isinstance(k, str):
            continue
        s = (str(v) or "").strip()
        out[k.strip().lower()] = s if s else "0.0.0"
    for k, v in _DEFAULT_TABLE.items():
        out.setdefault(k, v)
    return out


def get_min_supported_versions() -> Dict[str, str]:
    """返回当前 min 表。按文件 mtime 热加载，避免改 json 还要 reload server。"""
    global _cache, _loaded_mtime
    with _lock:
        try:
            mtime = _CONFIG_PATH.stat().st_mtime
        except OSError:
            mtime = 0.0
        if mtime != _loaded_mtime:
            _cache = _load_from_disk()
            _loaded_mtime = mtime
        return dict(_cache)


def normalize_platform(platform: Optional[str]) -> str:
    return (platform or "").strip().lower()


def is_client_version_supported(
    platform: Optional[str], reported_version: Optional[str]
) -> Tuple[bool, str, str]:
    """
    返回 (ok, min_version, error_message)。
    - platform 未知或未上报视为已知不在管控内 → ok=True
    - min=0.0.0 视为不强制 → ok=True
    - 未上报版本号但 platform 在表内 → 视为旧端 0.0.0 与 min 比较
    """
    plat = normalize_platform(platform)
    if not plat:
        return True, "", ""
    table = get_min_supported_versions()
    minimum = table.get(plat) or "0.0.0"
    if compare_semver(minimum, "0.0.0") == 0:
        return True, minimum, ""
    reported = (reported_version or "").strip() or "0.0.0"
    if compare_semver(reported, minimum) >= 0:
        return True, minimum, ""
    return (
        False,
        minimum,
        f"Client {plat} too old (reported {reported}, minimum supported is {minimum}). Please update.",
    )
