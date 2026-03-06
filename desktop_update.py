"""
桌面端自动更新：版本元数据与安装包托管、API 路由。
Redis：desktop_releases（集合）、desktop_release:{version}（详情）、desktop_release_published（当前发布版本）。
"""

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

DESKTOP_COS_FOLDER = "flops-desktop"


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


def get_latest_yml_content(redis_client) -> str:
    """返回当前已发布版本的 latest.yml 正文。无发布版本时抛出 HTTPException。"""
    if not redis_client:
        raise HTTPException(status_code=503, detail="Service unavailable")
    published_raw = redis_client.get("desktop_release_published")
    if not published_raw:
        raise HTTPException(status_code=404, detail="No published desktop release")
    version = _decode_str(published_raw)
    key = f"desktop_release:{version}"
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Published release not found")
    data = json.loads(redis_client.get(key))
    release_date = data.get("release_date") or data.get("uploaded_at") or datetime.now(timezone.utc).isoformat()
    path_val = data.get("filename") or f"FlopsDesktop-{version}.exe"
    lines = [
        f"version: {version}",
        f"releaseDate: '{release_date}'",
        f"path: {path_val}",
    ]
    if data.get("sha512"):
        lines.append(f"sha512: {data['sha512']}")
    return "\n".join(lines)


def get_download_url(redis_client, filename: str) -> Optional[str]:
    """根据安装包文件名查找 COS 下载 URL，未找到返回 None。"""
    if not redis_client or not filename or ".." in filename:
        return None
    versions_raw = redis_client.smembers("desktop_releases")
    if not versions_raw:
        return None
    for raw in versions_raw:
        v = _decode_str(raw)
        key = f"desktop_release:{v}"
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        if (data.get("filename") or f"FlopsDesktop-{v}.exe") == filename:
            return data.get("cos_url")
    return None


def parse_version_from_filename(filename: str) -> Optional[str]:
    """从文件名解析版本号，如 FlopsDesktop-1.0.1.exe 或 FlopsDesktop Setup 1.0.1.exe。"""
    if not filename or not filename.endswith(".exe"):
        return None
    match = re.search(r"FlopsDesktop(?:\s+Setup)?-?\s*([\d.]+)\.exe", filename, re.IGNORECASE)
    return match.group(1) if match else None


async def upload_release(redis_client, file: UploadFile, version: Optional[str], file_to_url_fn) -> dict:
    """
    上传安装包到 COS 并写入 Redis。file_to_url_fn 为 user_system.file_to_url，需在调用方传入以避免循环依赖。
    返回 {"version", "cos_url", "published"} 等。
    """
    import asyncio
    import logging

    logger = logging.getLogger(__name__)
    ver = (version or "").strip() or parse_version_from_filename(file.filename or "")
    if not ver:
        raise HTTPException(
            status_code=400,
            detail="version required or filename must be FlopsDesktop-x.y.z.exe",
        )
    cos_filename = f"FlopsDesktop-{ver}.exe"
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
        "cos_url": cos_url,
        "filename": cos_filename,
        "release_date": now,
        "uploaded_at": now,
        "published": False,
        "sha512": None,
    }
    rkey = f"desktop_release:{ver}"
    redis_client.set(rkey, json.dumps(release_data))
    redis_client.sadd("desktop_releases", ver)
    return {"message": "Uploaded", "version": ver, "cos_url": cos_url, "published": False}


def list_releases(redis_client) -> list:
    """列出所有桌面端版本（含 published 标记）。"""
    if not redis_client:
        return []
    published_raw = redis_client.get("desktop_release_published")
    published_ver = _decode_str(published_raw) if published_raw else None
    versions_raw = redis_client.smembers("desktop_releases")
    releases = []
    for raw in versions_raw:
        v = _decode_str(raw)
        key = f"desktop_release:{v}"
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        data["published"] = v == published_ver
        releases.append(data)
    releases.sort(key=lambda r: r.get("uploaded_at") or r.get("version") or "", reverse=True)
    return releases


def set_release_published(redis_client, version: str, published: bool) -> dict:
    """设置某版本的发布状态。同一时间仅能有一个已发布版本。返回 {"message", "version", "published"}。"""
    key = f"desktop_release:{version}"
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    data = json.loads(redis_client.get(key))
    if published:
        redis_client.set("desktop_release_published", version)
        for raw in redis_client.smembers("desktop_releases"):
            v = _decode_str(raw)
            if v == version:
                continue
            k = f"desktop_release:{v}"
            if redis_client.exists(k):
                d = json.loads(redis_client.get(k))
                d["published"] = False
                redis_client.set(k, json.dumps(d))
        data["published"] = True
    else:
        current = redis_client.get("desktop_release_published")
        if _decode_str(current) == version:
            redis_client.delete("desktop_release_published")
        data["published"] = False
    redis_client.set(key, json.dumps(data))
    return {"message": "Updated", "version": version, "published": data["published"]}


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
        """桌面端 electron-updater 拉取：当前已发布版本的 latest.yml（匿名可访问）。"""
        content = get_latest_yml_content(redis_client)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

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
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员上传桌面端安装包（仅 steven）。默认未发布。"""
        require_admin(redis_client, user_id)
        if not file.filename or not file.filename.endswith(".exe"):
            raise HTTPException(status_code=400, detail="Only .exe file is accepted")
        return await upload_release(redis_client, file, version, file_to_url_fn)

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
        """管理员：设置某版本已发布/未发布（仅 steven）。body: {"published": true|false}。"""
        require_admin(redis_client, user_id)
        try:
            body = await request.json()
        except Exception:
            body = {}
        return set_release_published(redis_client, version, body.get("published") is True)
