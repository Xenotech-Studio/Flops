"""
桌面端自动更新：版本元数据与安装包托管、API 路由。
按平台区分：win32（Windows .exe）、darwin（Mac .dmg）。
发布为验证标记：同平台可多版本同时为已发布；客户端拉取 latest.yml 时取该平台已发布中的最新版本。
Redis：desktop_releases（集合，成员 version:platform）、desktop_release:{version}:{platform}（详情含 published 字段）。
"""

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

DESKTOP_COS_FOLDER = "flops-desktop"
PLATFORM_WIN32 = "win32"
PLATFORM_DARWIN = "darwin"
PLATFORMS = (PLATFORM_WIN32, PLATFORM_DARWIN)
EXT_TO_PLATFORM = {".exe": PLATFORM_WIN32, ".dmg": PLATFORM_DARWIN}
PLATFORM_LABEL = {PLATFORM_WIN32: "Windows", PLATFORM_DARWIN: "Mac"}


def _decode_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def require_admin(redis_client, user_id: str) -> None:
    """仅 steven 可访问；否则 raise 403。"""
    if not redis_client:
        raise HTTPException(status_code=404, detail="User not found")
    key = f"user:{user_id}"
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client.get(key))
    if user.get("id") != "steven":
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")


def _release_key(version: str, platform: str) -> str:
    return f"desktop_release:{version}:{platform}"


def _version_tuple(version: str) -> tuple:
    """将 x.y.z 转为 (x,y,z) 便于比较，非数字部分视为 0。"""
    parts = []
    for s in (version or "").strip().split("."):
        try:
            parts.append(int(s))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def get_platform_from_filename(filename: str) -> Optional[str]:
    """根据文件名后缀返回 win32 或 darwin，无法识别返回 None。"""
    if not filename:
        return None
    fn = filename.lower()
    for ext, plat in EXT_TO_PLATFORM.items():
        if fn.endswith(ext):
            return plat
    return None


def get_latest_yml_content(redis_client, platform: str) -> str:
    """返回指定平台已发布版本中最新版本的 latest.yml 正文。无发布版本时抛出 HTTPException。"""
    if not redis_client:
        raise HTTPException(status_code=503, detail="Service unavailable")
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="Invalid platform")
    # 该平台下所有已发布的版本，取版本号最大者
    candidates = []
    for raw in redis_client.smembers("desktop_releases"):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, p = comp.split(":", 1)
        if p != platform:
            continue
        key = _release_key(version, platform)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        if not data.get("published"):
            continue
        candidates.append((version, data))
    if not candidates:
        raise HTTPException(status_code=404, detail=f"No published desktop release for {platform}")
    version, data = max(candidates, key=lambda t: _version_tuple(t[0]))
    ext = ".exe" if platform == PLATFORM_WIN32 else ".dmg"
    release_date = data.get("release_date") or data.get("uploaded_at") or datetime.now(timezone.utc).isoformat()
    path_val = data.get("filename") or f"FlopsDesktop-{version}{ext}"
    sha512 = data.get("sha512") or ""
    size = data.get("size") or 0
    is_admin = "true" if platform == PLATFORM_WIN32 else "false"
    lines = [
        f"version: {version}",
        f"files:",
        f"  - url: {path_val}",
        f"    sha512: {sha512}",
        f"    size: {size}",
        f"    isAdminRightsRequired: {is_admin}",
        f"path: {path_val}",
        f"sha512: {sha512}",
        f"releaseDate: '{release_date}'",
    ]
    return "\n".join(lines)


def get_download_url(redis_client, filename: str) -> Optional[str]:
    """根据安装包文件名查找 COS 下载 URL，未找到返回 None。"""
    if not redis_client or not filename or ".." in filename:
        return None
    composite_keys = redis_client.smembers("desktop_releases")
    if not composite_keys:
        return None
    for raw in composite_keys:
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, platform = comp.split(":", 1)
        key = _release_key(version, platform)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        if (data.get("filename") or "").strip() == filename:
            return data.get("cos_url")
    return None


def parse_version_from_filename(filename: str) -> Optional[str]:
    """从文件名解析版本号，支持 .exe 与 .dmg。"""
    if not filename:
        return None
    match = re.search(r"FlopsDesktop(?:\s+Setup)?-?\s*([\d.]+)\.(exe|dmg)", filename, re.IGNORECASE)
    return match.group(1) if match else None


async def upload_release(
    redis_client, file: UploadFile, version: Optional[str], platform: Optional[str], file_to_url_fn
) -> dict:
    """
    上传安装包到 COS 并写入 Redis。platform 可由文件名推断（.exe→win32, .dmg→darwin）。
    上传时计算 sha512 与文件大小，供 electron-updater 校验。
    返回 {"version", "platform", "cos_url", "published"} 等。
    """
    import asyncio
    import base64
    import hashlib
    import logging

    logger = logging.getLogger(__name__)
    fname = (file.filename or "").strip()
    plat = (platform or "").strip().lower() or get_platform_from_filename(fname)
    if plat not in PLATFORMS:
        raise HTTPException(
            status_code=400,
            detail="platform required (win32 or darwin), or upload .exe / .dmg file",
        )
    ver = (version or "").strip() or parse_version_from_filename(fname)
    if not ver:
        raise HTTPException(
            status_code=400,
            detail="version required or filename must be FlopsDesktop-x.y.z.exe / .dmg",
        )
    ext = ".exe" if plat == PLATFORM_WIN32 else ".dmg"
    cos_filename = f"FlopsDesktop-{ver}{ext}"

    file_content = await file.read()
    file_size = len(file_content)
    sha512_digest = base64.b64encode(hashlib.sha512(file_content).digest()).decode("ascii")
    await file.seek(0)

    try:
        cos_url = await asyncio.to_thread(
            file_to_url_fn,
            file,
            folder_name=DESKTOP_COS_FOLDER,
            cos_filename=cos_filename,
        )
    except Exception as e:
        logger.exception("desktop release upload to COS failed")
        raise HTTPException(status_code=502, detail=f"Upload to COS failed: {e}") from e
    now = datetime.now(timezone.utc).isoformat()
    release_data = {
        "version": ver,
        "platform": plat,
        "cos_url": cos_url,
        "filename": cos_filename,
        "release_date": now,
        "uploaded_at": now,
        "published": False,
        "sha512": sha512_digest,
        "size": file_size,
    }
    rkey = _release_key(ver, plat)
    redis_client.set(rkey, json.dumps(release_data))
    redis_client.sadd("desktop_releases", f"{ver}:{plat}")
    return {"message": "Uploaded", "version": ver, "platform": plat, "cos_url": cos_url, "published": False}


def list_releases(redis_client) -> list:
    """列出所有桌面端版本（含 platform、published 标记）。published 以各条记录自身为准，同平台可多版本共存。"""
    if not redis_client:
        return []
    composite_keys = redis_client.smembers("desktop_releases")
    releases = []
    for raw in composite_keys:
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, platform = comp.split(":", 1)
        key = _release_key(version, platform)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        data["published"] = data.get("published") is True
        data["platform_label"] = PLATFORM_LABEL.get(platform, platform)
        releases.append(data)
    releases.sort(key=lambda r: r.get("uploaded_at") or r.get("version") or "", reverse=True)
    return releases


def set_release_published(redis_client, version: str, platform: str, published: bool) -> dict:
    """设置某版本在某平台下的发布状态（验证标记）。同平台可多版本同时为已发布，客户端取最新版本。"""
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="platform must be win32 or darwin")
    key = _release_key(version, platform)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    data = json.loads(redis_client.get(key))
    data["published"] = bool(published)
    redis_client.set(key, json.dumps(data))
    return {"message": "Updated", "version": version, "platform": platform, "published": data["published"]}


def delete_release(redis_client, version: str, platform: str) -> dict:
    """删除某版本在某平台下的记录（Redis + 集合成员）。COS 文件不删。"""
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="platform must be win32 or darwin")
    key = _release_key(version, platform)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    redis_client.delete(key)
    redis_client.srem("desktop_releases", f"{version}:{platform}")
    return {"message": "Deleted", "version": version, "platform": platform}


# -------------------- API 路由注册 --------------------


def _get_redis_user(request: Request):
    """依赖：从 app.state 取 redis_user（用户库），未就绪时 503。"""
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return r


def register_desktop_update_routes(
    app,
    get_current_user_id: Callable,
    file_to_url_fn: Callable,
) -> None:
    """
    在 FastAPI app 上注册桌面端更新相关路由。
    应在 server 中在 get_current_user_id、file_to_url 就绪后调用。
    """
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/desktop-update/latest.yml")
    async def get_desktop_update_latest_yml(redis_client=redis_dep):
        """Windows 客户端拉取：当前已发布版本的 latest.yml（匿名可访问）。"""
        content = get_latest_yml_content(redis_client, PLATFORM_WIN32)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/desktop-update/latest-mac.yml")
    async def get_desktop_update_latest_mac_yml(redis_client=redis_dep):
        """Mac 客户端拉取：当前已发布版本的 latest-mac.yml（匿名可访问）。"""
        content = get_latest_yml_content(redis_client, PLATFORM_DARWIN)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/desktop-update/releases")
    async def list_published_releases(
        platform: Optional[str] = None,
        redis_client=redis_dep,
    ):
        """公开接口：列出所有已发布的桌面端版本。可选 ?platform=win32|darwin 筛选。"""
        all_releases = list_releases(redis_client)
        published = [r for r in all_releases if r.get("published")]
        if platform:
            plat = platform.strip().lower()
            if plat in PLATFORMS:
                published = [r for r in published if r.get("platform") == plat]
        for r in published:
            r.pop("cos_url", None)
        return published

    @app.get("/api/desktop-update/{filename:path}")
    async def redirect_desktop_update_file(filename: str, redis_client=redis_dep):
        """桌面端下载安装包：按文件名重定向到 COS。"""
        url = get_download_url(redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/desktop-releases/upload")
    async def upload_desktop_release(
        file: UploadFile = File(...),
        version: Optional[str] = Form(None),
        platform: Optional[str] = Form(None),
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员上传桌面端安装包（仅 steven）。支持 .exe（Windows）、.dmg（Mac）。platform 可省略，由文件名推断。"""
        require_admin(redis_client, user_id)
        if not file.filename:
            raise HTTPException(status_code=400, detail="File is required")
        ext = file.filename.lower().split(".").pop() if "." in file.filename else ""
        if ext not in ("exe", "dmg"):
            raise HTTPException(status_code=400, detail="Only .exe (Windows) or .dmg (Mac) is accepted")
        return await upload_release(redis_client, file, version, platform or None, file_to_url_fn)

    @app.get("/api/admin/desktop-releases")
    async def list_desktop_releases(
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员：列出所有桌面端版本（仅 steven）。"""
        require_admin(redis_client, user_id)
        return list_releases(redis_client)

    @app.patch("/api/admin/desktop-releases/{version}")
    async def set_desktop_release_published(
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员：设置某版本在某平台下已发布/未发布。body: {"published": true|false, "platform": "win32"|"darwin"}。"""
        require_admin(redis_client, user_id)
        try:
            body = await request.json()
        except Exception:
            body = {}
        plat = (body.get("platform") or "").strip().lower()
        if plat not in PLATFORMS:
            raise HTTPException(status_code=400, detail="body.platform is required (win32 or darwin)")
        return set_release_published(redis_client, version, plat, body.get("published") is True)

    @app.delete("/api/admin/desktop-releases/{version}")
    async def delete_desktop_release(
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员：删除某版本在某平台下的记录。body: {"platform": "win32"|"darwin"}。"""
        require_admin(redis_client, user_id)
        try:
            body = await request.json()
        except Exception:
            body = {}
        plat = (body.get("platform") or "").strip().lower()
        if plat not in PLATFORMS:
            raise HTTPException(status_code=400, detail="body.platform is required (win32 or darwin)")
        return delete_release(redis_client, version, plat)
