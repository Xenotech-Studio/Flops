"""
聚合接口 GET /api/about/components：把 desktop / cli / core 三家"已发布最新版本 + 完整 changelog"
打包给 Web 设置页「关于 Flops」面板的「查看历史版本」modal。

数据来源是各 releasing_system 模块在 Redis 里维护的发行表，与管理员后台同源；这里只读、只过滤 published。
Mobile (android) 暂时未在 upload 接口存 changelog，本轮跳过；后端接口补齐后再加进来。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

from fastapi import Depends, FastAPI, HTTPException, Request

from subsystems.releasing_system.catalog import (
    CORE_RELEASE_META_VERSIONS_SET,
    get_core_release_meta,
    parse_changelog_json_array,
    semver_tuple,
)

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike


def _get_redis_user(request: Request) -> "SyncRedisLike":
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return cast("SyncRedisLike", r)


def _decode(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def _latest_published(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """rows: dict 列表，每项含 'version' 与 'published'；返回 published 中 semver 最大的一条。"""
    pub = [r for r in (rows or []) if r.get("published")]
    if not pub:
        return None
    return max(pub, key=lambda r: semver_tuple(r.get("version") or ""))


def _component_desktop(redis_client: "Optional[SyncRedisLike]") -> Dict[str, Any]:
    from subsystems.releasing_system.desktop import list_releases as list_desktop_releases

    rows = list_desktop_releases(redis_client) or []
    latest = _latest_published(rows)
    if not latest:
        return {"latest_version": "", "changelog": []}
    cl = latest.get("artifact_changelog")
    if not isinstance(cl, list):
        cl = []
    return {"latest_version": latest.get("version") or "", "changelog": cl}


def _component_cli(redis_client: "Optional[SyncRedisLike]") -> Dict[str, Any]:
    from subsystems.releasing_system.cli import list_cli_releases

    rows = list_cli_releases(redis_client) or []
    latest = _latest_published(rows)
    if not latest:
        return {"latest_version": "", "changelog": []}
    cl = latest.get("artifact_changelog")
    if not isinstance(cl, list):
        cl = []
    return {"latest_version": latest.get("version") or "", "changelog": cl}


def _component_core(redis_client: "Optional[SyncRedisLike]") -> Dict[str, Any]:
    if not redis_client:
        return {"latest_version": "", "changelog": []}
    versions: List[str] = []
    for raw in redis_client.smembers(CORE_RELEASE_META_VERSIONS_SET) or []:
        v = _decode(raw).strip()
        if v:
            versions.append(v)
    if not versions:
        return {"latest_version": "", "changelog": []}
    latest_ver = max(versions, key=semver_tuple)
    meta = get_core_release_meta(redis_client, latest_ver) or {}
    return {
        "latest_version": latest_ver,
        "changelog": parse_changelog_json_array(meta.get("changelog_json")),
    }


def _build_about_components(redis_client: "SyncRedisLike") -> Dict[str, Any]:
    return {
        "desktop": _component_desktop(redis_client),
        "cli": _component_cli(redis_client),
        "core": _component_core(redis_client),
    }


def register_about_components_routes(app: FastAPI) -> None:
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/about/components")
    async def get_about_components(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """公开：返回 desktop / cli / core 三家的最新已发布版本号与 changelog 列表。"""
        return await asyncio.to_thread(_build_about_components, redis_client)
