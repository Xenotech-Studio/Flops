"""
Redis 中 Core 发行说明的集中存储（按 Core 版本 upsert，多桌面/CLI 包可共用同一条）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, cast

from fastapi import Depends, FastAPI, HTTPException, Request

if TYPE_CHECKING:
    from common.redis_types import SyncRedisLike

CORE_RELEASE_META_PREFIX = "core_release_meta:"
CORE_RELEASE_META_VERSIONS_SET = "core_release_meta_versions"


def core_meta_key(version: str) -> str:
    return f"{CORE_RELEASE_META_PREFIX}{(version or '').strip()}"


def upsert_core_release_meta(
    redis_client: "Optional[SyncRedisLike]", core_version: str, changelog_json: Optional[str]
) -> None:
    """以 core_version 为键写入/覆盖 Core 的 changelog 全文（JSON 字符串）。"""
    ver = (core_version or "").strip()
    if not ver or not redis_client:
        return
    raw = (changelog_json or "").strip()
    now = datetime.now(timezone.utc).isoformat()
    payload = {"version": ver, "changelog_json": raw, "updated_at": now}
    redis_client.set(core_meta_key(ver), json.dumps(payload))
    redis_client.sadd(CORE_RELEASE_META_VERSIONS_SET, ver)


def get_core_release_meta(
    redis_client: "Optional[SyncRedisLike]", core_version: str
) -> Optional[Dict[str, Any]]:
    if not redis_client:
        return None
    ver = (core_version or "").strip()
    if not ver:
        return None
    key = core_meta_key(ver)
    if not redis_client.exists(key):
        return None
    try:
        data = json.loads(redis_client.get(key))
        return cast(Dict[str, Any], data) if isinstance(data, dict) else None
    except Exception:
        return None


def parse_changelog_json_array(raw: Optional[str]) -> List[Any]:
    if not raw or not str(raw).strip():
        return []
    try:
        data = json.loads(raw)
        return cast(List[Any], data) if isinstance(data, list) else []
    except Exception:
        return []


def enrich_record_with_core_meta(
    redis_client: "Optional[SyncRedisLike]", record: Dict[str, Any]
) -> Dict[str, Any]:
    """若 record 含 bundled_core_version，附加 core_changelog（解析后的列表）。"""
    out = dict(record)
    bcv = (out.get("bundled_core_version") or "").strip()
    if not bcv or not redis_client:
        return out
    meta = get_core_release_meta(redis_client, bcv)
    if not meta:
        return out
    out["core_changelog"] = parse_changelog_json_array(meta.get("changelog_json"))
    return out


def semver_tuple(version: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for s in (version or "").strip().split("."):
        try:
            parts.append(int(s))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def compare_semver(a: str, b: str) -> int:
    """a < b -> -1, a == b -> 0, a > b -> 1。"""
    ta, tb = semver_tuple(a), semver_tuple(b)
    len_max = max(len(ta), len(tb))
    pa = ta + (0,) * (len_max - len(ta))
    pb = tb + (0,) * (len_max - len(tb))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def register_release_catalog_routes(app: FastAPI) -> None:
    """公开：按 Core 版本查已登记的 changelog（Redis）。"""

    def _redis_user(request: Request) -> "SyncRedisLike":
        r = getattr(request.app.state, "redis_user", None)
        if r is None:
            raise HTTPException(status_code=503, detail="Service unavailable")
        return cast("SyncRedisLike", r)

    redis_dep = Depends(_redis_user)

    @app.get("/api/releases/core/{version}")
    async def get_core_release_changelog(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> Dict[str, Any]:
        meta = get_core_release_meta(redis_client, version)
        if not meta:
            raise HTTPException(status_code=404, detail="Unknown core version")
        return {
            "version": meta.get("version") or version.strip(),
            "changelog": parse_changelog_json_array(meta.get("changelog_json")),
            "updated_at": meta.get("updated_at"),
        }
