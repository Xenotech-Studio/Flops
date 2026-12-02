"""
Android 应用自动更新：版本元数据与 APK 托管、API 路由。
与桌面端（releasing_system.desktop）独立：单独 Redis 集合与 key，独立代码与 API。
Redis：android_releases（集合，成员为版本号）、android_release:{version}（单条版本 JSON，含 cos_url/filename/sha512/size/published 等）。
"""

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

try:
    # config.py 被 gitignore，真实管理员列表应只放这里
    from config import ADMIN_USER_IDS as _ADMIN_USER_IDS
except Exception:
    # 未配置时只允许 steven，避免在没有本地 config.py 的环境里直接报错
    _ADMIN_USER_IDS = ("steven",)  # pyright: ignore[reportConstantRedefinition]

ADMIN_USER_IDS = tuple(_ADMIN_USER_IDS)

ANDROID_COS_FOLDER = "flops-android"


def _decode_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def require_admin(redis_client: "Optional[SyncRedisLike]", user_id: str) -> None:
    """仅管理员可访问；否则 raise 403。"""
    if not redis_client:
        raise HTTPException(status_code=404, detail="User not found")
    key = f"user:{user_id}"
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = cast(Dict[str, Any], json.loads(redis_client.get(key)))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")


def _release_key(version: str) -> str:
    return f"android_release:{version}"


def _version_tuple(version: str) -> Tuple[int, ...]:
    """将 x.y.z 转为 (x,y,z) 便于比较，非数字部分视为 0。"""
    parts: List[int] = []
    for s in (version or "").strip().split("."):
        try:
            parts.append(int(s))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def parse_version_from_filename(filename: str) -> Optional[str]:
    """从 APK 文件名解析版本号，支持常见命名如 app-release.apk、FlopsMobile-1.2.3.apk 等。"""
    if not filename:
        return None
    match = re.search(r"([\d.]+)\.apk$", filename, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"FlopsMobile[-_]?([\d.]+)", filename, re.IGNORECASE)
    return match.group(1) if match else None


def _mget_values(redis_client: "SyncRedisLike", keys: List[str]) -> List[Any]:
    """Batch-fetch Redis string values in 1 MGET (fallback for minimal test fakes)."""
    if not keys:
        return []
    if hasattr(redis_client, "mget"):
        raw = redis_client.mget(keys)
        return list(cast(List[Any], raw)) if raw is not None else []
    return [redis_client.get(k) if redis_client.exists(k) else None for k in keys]


def _load_android_release_entries(
    redis_client: "SyncRedisLike",
) -> List[Tuple[str, Dict[str, Any]]]:
    """Load Android release payloads in 1 SMEMBERS + 1 MGET, skipping missing keys."""
    entries: List[Tuple[str, str]] = []
    for raw in redis_client.smembers("android_releases"):
        version = _decode_str(raw).strip()
        if not version:
            continue
        entries.append((version, _release_key(version)))
    if not entries:
        return []
    raw_payloads = _mget_values(redis_client, [key for _, key in entries])
    loaded: List[Tuple[str, Dict[str, Any]]] = []
    for (version, _key), raw_payload in zip(entries, raw_payloads):
        if raw_payload is None:
            continue
        data = cast(Dict[str, Any], json.loads(raw_payload))
        loaded.append((version, data))
    return loaded


def get_latest_release(redis_client: "Optional[SyncRedisLike]") -> Optional[Dict[str, Any]]:
    """返回已发布版本中最新的一条（用于客户端检查更新）。无则返回 None。"""
    if not redis_client:
        return None
    versions: List[Tuple[str, Dict[str, Any]]] = []
    for version, data in _load_android_release_entries(redis_client):
        if data.get("closed") is True:
            continue
        if not data.get("published"):
            continue
        versions.append((version, data))
    if not versions:
        return None
    version, data = max(versions, key=lambda t: _version_tuple(t[0]))
    return {
        "version": version,
        "filename": data.get("filename") or f"FlopsMobile-{version}.apk",
        "url": data.get("cos_url"),
        "size": data.get("size") or 0,
        "release_date": data.get("release_date") or data.get("uploaded_at") or "",
    }


def get_download_url(redis_client: "Optional[SyncRedisLike]", filename: str) -> Optional[str]:
    """根据 APK 文件名查找 COS 下载 URL。"""
    if not redis_client or not filename or ".." in filename:
        return None
    fn = filename.strip()
    # smembers 顺序任意：同名文件跨记录复现时，要挑「版本号最大的已发布且未作废」那条，
    # 不能首个匹配就返回（否则会随机撞到历史/作废版本）。
    best: Optional[Tuple[Tuple[int, ...], Dict[str, Any]]] = None
    fallback: Optional[Tuple[Tuple[int, ...], Dict[str, Any]]] = None
    closed_hit: Optional[str] = None
    for version, data in _load_android_release_entries(redis_client):
        if (data.get("filename") or "").strip() != fn:
            continue
        if data.get("closed") is True:
            closed_hit = version
            continue
        vt = _version_tuple(version)
        if data.get("published") is True:
            if best is None or vt > best[0]:
                best = (vt, data)
        elif fallback is None or vt > fallback[0]:
            fallback = (vt, data)
    if best is not None:
        return best[1].get("cos_url")
    if fallback is not None:
        return fallback[1].get("cos_url")
    if closed_hit is not None:
        raise HTTPException(
            status_code=410,
            detail=f"Android release {closed_hit} has been closed and is no longer available for download.",
        )
    return None


async def upload_release(
    redis_client: "SyncRedisLike",
    file: UploadFile,
    version: Optional[str],
    file_to_url_fn: Callable[..., Any],
) -> Dict[str, Any]:
    """上传 APK 到 COS 并写入 Redis。版本默认未发布。"""
    import asyncio
    import base64
    import hashlib
    import logging

    logger = logging.getLogger(__name__)
    fname = (file.filename or "").strip()
    if not fname.lower().endswith(".apk"):
        raise HTTPException(status_code=400, detail="Only .apk file is accepted")
    ver = (version or "").strip() or parse_version_from_filename(fname)
    if not ver:
        raise HTTPException(
            status_code=400,
            detail="version required or filename must contain version (e.g. x.y.z.apk)",
        )

    rkey = _release_key(ver)
    if redis_client.exists(rkey):
        try:
            prev = cast(Dict[str, Any], json.loads(redis_client.get(rkey)))
        except Exception:
            prev = {}
        if prev.get("closed") is True:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Android release {ver} is closed and cannot be overwritten. "
                    "Reopen it in the admin UI first, or upload under a new version number."
                ),
            )
        if prev.get("published") is True:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Android release {ver} is published and locked. "
                    "Unpublish in the admin UI before uploading again."
                ),
            )

    file_content = await file.read()
    file_size = len(file_content)
    sha512_digest = base64.b64encode(hashlib.sha512(file_content).digest()).decode("ascii")
    await file.seek(0)
    # COS 默认域名禁止直接分发 .apk/.ipa，存储为 .apk1 规避
    cos_filename = fname[:-4] + ".apk1" if fname.lower().endswith(".apk") else fname
    # COS 键带版本段（放 folder，_resolve_cos_key 会对 object_name 取 basename）
    versioned_folder = f"{ANDROID_COS_FOLDER}/{ver}"

    try:
        cos_url = await asyncio.to_thread(
            file_to_url_fn,
            file,
            folder_name=versioned_folder,
            cos_filename=cos_filename,
        )
    except Exception as e:
        logger.exception("android release upload to COS failed")
        raise HTTPException(status_code=502, detail=f"Upload to COS failed: {e}") from e

    now = datetime.now(timezone.utc).isoformat()
    # Redis 中 filename 保持 .apk，供客户端本地保存为 .apk 以便系统安装器识别
    release_data = {
        "version": ver,
        "cos_url": cos_url,
        "filename": fname,
        "release_date": now,
        "uploaded_at": now,
        "published": False,
        "sha512": sha512_digest,
        "size": file_size,
    }
    redis_client.set(rkey, json.dumps(release_data))
    redis_client.sadd("android_releases", ver)
    return {
        "message": "Uploaded",
        "version": ver,
        "cos_url": cos_url,
        "published": False,
    }


def list_releases(redis_client: "Optional[SyncRedisLike]") -> List[Dict[str, Any]]:
    """列出所有 Android 版本（含 published 标记），按版本号倒序。"""
    if not redis_client:
        return []
    releases: List[Dict[str, Any]] = []
    for _version, data in _load_android_release_entries(redis_client):
        data["published"] = data.get("published") is True
        data["closed"] = data.get("closed") is True
        data["close_reason"] = data.get("close_reason") or ""
        releases.append(data)
    releases.sort(key=lambda r: _version_tuple(r.get("version") or ""), reverse=True)
    return releases


def set_release_published(
    redis_client: "SyncRedisLike",
    version: str,
    published: Optional[bool],
    closed: Optional[bool] = None,
    close_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """设置某版本的发布 / 作废状态。published、closed 为 None 表示本次请求未提供该字段，维持原值。
    不允许结果状态同时 published=true 且 closed=true。close_reason 为 None 表示本次请求未提供；
    随 closed 联动——解除作废时清空，避免残留脏数据；作废时若未提供 close_reason，则写入空串（不沿用历史值）。"""
    key = _release_key(version)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    data = cast(Dict[str, Any], json.loads(redis_client.get(key)))
    new_published = bool(published) if published is not None else (data.get("published") is True)
    new_closed = bool(closed) if closed is not None else (data.get("closed") is True)
    if new_published and new_closed:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot set published=true and closed=true at the same time for Android {version}. "
                'Un-close it first, or include "closed": false in this request.'
            ),
        )
    new_close_reason = data.get("close_reason") or ""
    if close_reason is not None:
        new_close_reason = close_reason.strip()
        if len(new_close_reason) > 500:
            raise HTTPException(status_code=400, detail="close_reason must be at most 500 characters")
    if not new_closed:
        new_close_reason = ""
    elif closed is not None and close_reason is None:
        new_close_reason = ""
    if published is not None:
        data["published"] = new_published
    if closed is not None:
        data["closed"] = new_closed
    data["close_reason"] = new_close_reason
    redis_client.set(key, json.dumps(data))
    return {
        "message": "Updated",
        "version": version,
        "published": data.get("published") is True,
        "closed": data.get("closed") is True,
        "close_reason": data.get("close_reason") or "",
    }


def delete_release(redis_client: "SyncRedisLike", version: str) -> Dict[str, Any]:
    """删除某版本记录（Redis）。COS 文件不删。"""
    key = _release_key(version)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    redis_client.delete(key)
    redis_client.srem("android_releases", version)
    return {"message": "Deleted", "version": version}


# -------------------- API 路由注册 --------------------


def _get_redis_user(request: Request) -> "SyncRedisLike":
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return cast("SyncRedisLike", r)


def register_android_update_routes(
    app: FastAPI,
    get_current_user_id: Callable[..., str],
    file_to_url_fn: Callable[..., Any],
) -> None:
    """在 FastAPI app 上注册 Android 更新相关路由。"""
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/android-update/latest")
    async def get_android_latest(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """公开：返回当前已发布的最新版本信息（版本号、下载 URL、文件名、大小等），供客户端检查更新。"""
        latest = await asyncio.to_thread(get_latest_release, redis_client)
        if not latest:
            raise HTTPException(status_code=404, detail="No published Android release")
        return latest

    @app.get("/api/android-update/releases")
    async def list_published_android_releases(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        """公开：列出所有已发布的 Android 版本（不含 cos_url，仅版本号/大小/日期等）。"""
        all_releases = await asyncio.to_thread(list_releases, redis_client)
        published = [r for r in all_releases if r.get("published")]
        for r in published:
            r.pop("cos_url", None)
        return published

    @app.get("/api/android-update/{filename:path}")
    async def redirect_android_apk(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """公开：按 APK 文件名重定向到 COS 下载。"""
        if not filename.strip().lower().endswith(".apk"):
            raise HTTPException(status_code=400, detail="Invalid filename")
        url = await asyncio.to_thread(get_download_url, redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/android-releases/upload")
    async def upload_android_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        file: UploadFile = File(...),
        version: Optional[str] = Form(None),
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员上传 Android APK（仅限管理员）。上传后默认未发布，需在后台发布。"""
        require_admin(redis_client, user_id)
        if not file.filename:
            raise HTTPException(status_code=400, detail="File is required")
        if not file.filename.lower().endswith(".apk"):
            raise HTTPException(status_code=400, detail="Only .apk is accepted")
        return await upload_release(redis_client, file, version, file_to_url_fn)

    @app.get("/api/admin/android-releases")
    async def list_android_releases_admin(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        """管理员：列出所有 Android 版本。"""
        require_admin(redis_client, user_id)
        return list_releases(redis_client)

    @app.patch("/api/admin/android-releases/{version}")
    async def set_android_release_published(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员：设置某版本已发布/未发布，或作废/解除作废。
        body: {"published"?: bool, "closed"?: bool, "close_reason"?: str}。
        published/closed/close_reason 缺省的字段维持原值；不允许结果状态同时 published=true 且 closed=true。"""
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        if "published" not in body and "closed" not in body and "close_reason" not in body:
            raise HTTPException(
                status_code=400, detail="body must include at least one of: published, closed, close_reason"
            )
        published = bool(body.get("published")) if "published" in body else None
        closed = bool(body.get("closed")) if "closed" in body else None
        close_reason = str(body.get("close_reason") or "") if "close_reason" in body else None
        return set_release_published(redis_client, version, published, closed, close_reason)

    @app.delete("/api/admin/android-releases/{version}")
    async def delete_android_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员：删除某版本记录。"""
        require_admin(redis_client, user_id)
        return delete_release(redis_client, version)
