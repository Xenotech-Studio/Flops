"""
FlopsResourceNode 桌面应用自动更新：版本元数据与安装包托管、API 路由。
- win32：单文件 .exe。
- darwin：需同时上传 .zip（应用内更新）与 .dmg（Web 下载），artifact=zip / artifact=dmg；仅当两者都存在时该版本才展示且参与更新；latest-mac.yml 返回 zip，Web 下载按钮返回 dmg。
Redis：resource_node_releases（集合）、releasing_system.resource_node.app:{version}:{platform}（darwin 时存 filename/cos_url 为 zip，filename_dmg/cos_url_dmg 为 dmg）。
"""

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

try:
    # config.py 被 gitignore，真实管理员列表应只放这里
    from config import ADMIN_USER_IDS as _ADMIN_USER_IDS  # type: ignore
except Exception:
    # 未配置时只允许 steven，避免在没有本地 config.py 的环境里直接报错
    _ADMIN_USER_IDS = ("steven",)

ADMIN_USER_IDS = tuple(_ADMIN_USER_IDS)

RESOURCE_NODE_COS_FOLDER = "flops-resource-node"
PLATFORM_WIN32 = "win32"
PLATFORM_DARWIN = "darwin"
PLATFORMS = (PLATFORM_WIN32, PLATFORM_DARWIN)
EXT_TO_PLATFORM = {".exe": PLATFORM_WIN32, ".dmg": PLATFORM_DARWIN, ".zip": PLATFORM_DARWIN}
PLATFORM_LABEL = {PLATFORM_WIN32: "Windows", PLATFORM_DARWIN: "Mac"}
ARTIFACT_ZIP = "zip"
ARTIFACT_DMG = "dmg"


def _merge_optional_desktop_metadata(
    redis_client,
    release_data: dict,
    existing: dict,
    bundled_core_version: Optional[str],
    artifact_changelog_json: Optional[str],
    core_changelog_json: Optional[str],
) -> None:
    """合并随包 Core 版本与 changelog 字段，并在提供 core_changelog_json 时 upsert Core 元数据。"""
    from releasing_system.catalog import upsert_core_release_meta

    if bundled_core_version is not None and str(bundled_core_version).strip():
        release_data["bundled_core_version"] = str(bundled_core_version).strip()
    elif existing.get("bundled_core_version"):
        release_data["bundled_core_version"] = existing["bundled_core_version"]
    if artifact_changelog_json is not None:
        release_data["artifact_changelog_json"] = str(artifact_changelog_json)
    elif existing.get("artifact_changelog_json"):
        release_data["artifact_changelog_json"] = existing["artifact_changelog_json"]
    if core_changelog_json is not None:
        release_data["core_changelog_json"] = str(core_changelog_json)
    elif existing.get("core_changelog_json"):
        release_data["core_changelog_json"] = existing["core_changelog_json"]
    bcv = (release_data.get("bundled_core_version") or "").strip()
    ccj = (release_data.get("core_changelog_json") or "").strip()
    if bcv and ccj:
        upsert_core_release_meta(redis_client, bcv, ccj)


def _decorate_desktop_release_row(redis_client, data: dict) -> dict:
    from releasing_system.catalog import enrich_record_with_core_meta

    row = dict(data)
    acj = row.get("artifact_changelog_json") or ""
    try:
        row["artifact_changelog"] = json.loads(acj) if str(acj).strip() else None
    except Exception:
        row["artifact_changelog"] = None
    return enrich_record_with_core_meta(redis_client, row)


def _decode_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def require_admin(redis_client, user_id: str) -> None:
    """仅管理员可访问；否则 raise 403。"""
    if not redis_client:
        raise HTTPException(status_code=404, detail="User not found")
    key = f"user:{user_id}"
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")


def _release_key(version: str, platform: str) -> str:
    return f"releasing_system.resource_node.app:{version}:{platform}"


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
    """根据文件名后缀返回 win32 或 darwin，无法识别返回 None。.zip 视为 darwin（mac 应用内更新用）。"""
    if not filename:
        return None
    fn = filename.lower()
    for ext, plat in EXT_TO_PLATFORM.items():
        if fn.endswith(ext):
            return plat
    return None


def _is_darwin_release_complete(data: dict) -> bool:
    """macOS 版本仅当同时存在 zip（应用内更新）与 dmg（Web 下载）时为完整。"""
    return bool(data.get("cos_url") and data.get("cos_url_dmg"))


def get_latest_yml_content(redis_client, platform: str) -> str:
    """返回指定平台已发布版本中最新版本的 latest.yml 正文。无发布版本时抛出 HTTPException。macOS 仅返回 zip 的地址（应用内更新必须用 zip）。"""
    if not redis_client:
        raise HTTPException(status_code=503, detail="Service unavailable")
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="Invalid platform")
    candidates = []
    for raw in redis_client.smembers("resource_node_releases"):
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
        if platform == PLATFORM_DARWIN and not _is_darwin_release_complete(data):
            continue
        candidates.append((version, data))
    if not candidates:
        raise HTTPException(status_code=404, detail=f"No published desktop release for {platform}")
    version, data = max(candidates, key=lambda t: _version_tuple(t[0]))
    ext = ".exe" if platform == PLATFORM_WIN32 else ".zip"
    release_date = data.get("release_date") or data.get("uploaded_at") or datetime.now(timezone.utc).isoformat()
    path_val = data.get("filename") or f"FlopsResourceNode-{version}{ext}"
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
    """根据安装包文件名查找 COS 下载 URL。macOS 支持按 zip 或 dmg 文件名分别返回对应 URL（更新用 zip，Web 下载用 dmg）。"""
    if not redis_client or not filename or ".." in filename:
        return None
    composite_keys = redis_client.smembers("resource_node_releases")
    if not composite_keys:
        return None
    filename = filename.strip()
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
        if (data.get("filename_dmg") or "").strip() == filename:
            return data.get("cos_url_dmg")
    return None


def parse_version_from_filename(filename: str) -> Optional[str]:
    """从文件名解析版本号，支持 .exe、.dmg、.zip（含 -arm64/-mac 等后缀）。"""
    if not filename:
        return None
    match = re.search(r"FlopsResourceNode(?:\s+Setup)?-?\s*([\d.]+)(?:[-_](?:arm64|mac|x64))?\.(exe|dmg|zip)", filename, re.IGNORECASE)
    return match.group(1) if match else None


async def upload_release(
    redis_client,
    file: UploadFile,
    version: Optional[str],
    platform: Optional[str],
    file_to_url_fn,
    artifact: Optional[str] = None,
    bundled_core_version: Optional[str] = None,
    artifact_changelog_json: Optional[str] = None,
    core_changelog_json: Optional[str] = None,
) -> dict:
    """
    上传安装包到 COS 并写入 Redis。
    - Windows: 单文件 .exe，一次上传即一条记录。
    - macOS: 需两次上传，artifact=zip（应用内更新用）与 artifact=dmg（Web 下载用），合并为同一 version:darwin 记录；仅当 zip 与 dmg 都存在时该版本视为完整。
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
            detail="platform required (win32 or darwin), or upload .exe / .dmg / .zip file",
        )
    ver = (version or "").strip() or parse_version_from_filename(fname)
    if not ver:
        raise HTTPException(
            status_code=400,
            detail="version required or filename must be FlopsResourceNode-x.y.z.(exe|dmg|zip)",
        )
    artifact = (artifact or "").strip().lower() or None
    if plat == PLATFORM_DARWIN:
        ext = (fname.lower().split(".")[-1] if "." in fname else "") or "zip"
        if ext == "zip":
            if artifact and artifact != ARTIFACT_ZIP:
                raise HTTPException(status_code=400, detail="macOS .zip upload must send artifact=zip")
            artifact = ARTIFACT_ZIP
        elif ext == "dmg":
            if artifact and artifact != ARTIFACT_DMG:
                raise HTTPException(status_code=400, detail="macOS .dmg upload must send artifact=dmg")
            artifact = ARTIFACT_DMG
        else:
            raise HTTPException(status_code=400, detail="macOS upload must be .zip or .dmg with artifact=zip or artifact=dmg")
    else:
        if artifact:
            raise HTTPException(status_code=400, detail="artifact is only for macOS (darwin)")
        artifact = None

    rkey = _release_key(ver, plat)
    existing: dict = {}
    if redis_client.exists(rkey):
        try:
            existing = json.loads(redis_client.get(rkey))
        except Exception:
            existing = {}
    if existing and existing.get("published") is True:
        plat_label = PLATFORM_LABEL.get(plat, plat)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Resource Node {ver} ({plat_label}) is published and locked. "
                "Unpublish this release in the admin UI before uploading again."
            ),
        )

    file_content = await file.read()
    file_size = len(file_content)
    sha512_digest = base64.b64encode(hashlib.sha512(file_content).digest()).decode("ascii")
    await file.seek(0)
    cos_filename = fname

    try:
        cos_url = await asyncio.to_thread(
            file_to_url_fn,
            file,
            folder_name=RESOURCE_NODE_COS_FOLDER,
            cos_filename=cos_filename,
        )
    except Exception as e:
        logger.exception("desktop release upload to COS failed")
        raise HTTPException(status_code=502, detail=f"Upload to COS failed: {e}") from e
    now = datetime.now(timezone.utc).isoformat()

    if plat == PLATFORM_WIN32:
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
    else:
        release_data = {
            "version": ver,
            "platform": plat,
            "release_date": existing.get("release_date") or now,
            "uploaded_at": existing.get("uploaded_at") or now,
            "published": existing.get("published") is True,
        }
        if artifact == ARTIFACT_ZIP:
            release_data["filename"] = cos_filename
            release_data["cos_url"] = cos_url
            release_data["sha512"] = sha512_digest
            release_data["size"] = file_size
            release_data["filename_dmg"] = existing.get("filename_dmg") or ""
            release_data["cos_url_dmg"] = existing.get("cos_url_dmg") or ""
        else:
            release_data["filename"] = existing.get("filename") or ""
            release_data["cos_url"] = existing.get("cos_url") or ""
            release_data["sha512"] = existing.get("sha512") or ""
            release_data["size"] = existing.get("size") or 0
            release_data["filename_dmg"] = cos_filename
            release_data["cos_url_dmg"] = cos_url

    _merge_optional_desktop_metadata(
        redis_client,
        release_data,
        existing,
        bundled_core_version,
        artifact_changelog_json,
        core_changelog_json,
    )

    redis_client.set(rkey, json.dumps(release_data))
    redis_client.sadd("resource_node_releases", f"{ver}:{plat}")
    return {"message": "Uploaded", "version": ver, "platform": plat, "cos_url": cos_url, "published": release_data.get("published") is True}


def list_releases(redis_client) -> list:
    """列出所有Resource Node版本（含 platform、published 标记）。macOS 仅当 zip 与 dmg 均存在时才展示，否则视为损坏不展示。"""
    if not redis_client:
        return []
    composite_keys = redis_client.smembers("resource_node_releases")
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
        if platform == PLATFORM_DARWIN and not _is_darwin_release_complete(data):
            continue
        data["published"] = data.get("published") is True
        data["platform_label"] = PLATFORM_LABEL.get(platform, platform)
        if platform == PLATFORM_DARWIN and data.get("cos_url_dmg"):
            data["cos_url"] = data["cos_url_dmg"]
        releases.append(_decorate_desktop_release_row(redis_client, data))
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
    redis_client.srem("resource_node_releases", f"{version}:{platform}")
    return {"message": "Deleted", "version": version, "platform": platform}


# -------------------- API 路由注册 --------------------


def _get_redis_user(request: Request):
    """依赖：从 app.state 取 redis_user（用户库），未就绪时 503。"""
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return r


def register_resource_node_release_routes(
    app,
    get_current_user_id: Callable,
    file_to_url_fn: Callable,
) -> None:
    """
    在 FastAPI app 上注册Resource Node更新相关路由。
    应在 server 中在 get_current_user_id、file_to_url 就绪后调用。
    """
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/resource-node-update/latest.yml")
    async def get_resource_node_update_latest_yml(redis_client=redis_dep):
        """Windows 客户端拉取：当前已发布版本的 latest.yml（匿名可访问）。"""
        content = get_latest_yml_content(redis_client, PLATFORM_WIN32)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/resource-node-update/latest-mac.yml")
    async def get_resource_node_update_latest_mac_yml(redis_client=redis_dep):
        """Mac 客户端拉取：当前已发布版本的 latest-mac.yml（匿名可访问）。"""
        content = get_latest_yml_content(redis_client, PLATFORM_DARWIN)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/resource-node-update/releases")
    async def list_published_resource_node_releases(
        platform: Optional[str] = None,
        redis_client=redis_dep,
    ):
        """公开接口：列出所有已发布的Resource Node版本。可选 ?platform=win32|darwin 筛选。"""
        all_releases = list_releases(redis_client)
        published = [r for r in all_releases if r.get("published")]
        if platform:
            plat = platform.strip().lower()
            if plat in PLATFORMS:
                published = [r for r in published if r.get("platform") == plat]
        for r in published:
            r.pop("cos_url", None)
            r.pop("cos_url_dmg", None)
        return published

    @app.get("/api/resource-node-update/{filename:path}")
    async def redirect_resource_node_update_file(filename: str, redis_client=redis_dep):
        """Resource Node下载安装包：按文件名重定向到 COS。"""
        url = get_download_url(redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/resource-node-releases/upload")
    async def upload_resource_node_release(
        file: UploadFile = File(...),
        version: Optional[str] = Form(None),
        platform: Optional[str] = Form(None),
        artifact: Optional[str] = Form(None),
        bundled_core_version: Optional[str] = Form(None),
        artifact_changelog_json: Optional[str] = Form(None),
        core_changelog_json: Optional[str] = Form(None),
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员上传Resource Node安装包（仅限管理员）。Windows: .exe；macOS: 需上传两次，.zip（artifact=zip）与 .dmg（artifact=dmg），合并为同一版本，缺一则该版本不展示且不参与更新。"""
        require_admin(redis_client, user_id)
        if not file.filename:
            raise HTTPException(status_code=400, detail="File is required")
        ext = file.filename.lower().split(".").pop() if "." in file.filename else ""
        if ext not in ("exe", "dmg", "zip"):
            raise HTTPException(status_code=400, detail="Only .exe (Windows), .dmg or .zip (Mac) is accepted")
        return await upload_release(
            redis_client,
            file,
            version,
            platform or None,
            file_to_url_fn,
            artifact=artifact,
            bundled_core_version=bundled_core_version,
            artifact_changelog_json=artifact_changelog_json,
            core_changelog_json=core_changelog_json,
        )

    @app.get("/api/admin/resource-node-releases")
    async def list_resource_node_releases(
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        """管理员：列出所有Resource Node版本（仅限管理员）。"""
        require_admin(redis_client, user_id)
        return list_releases(redis_client)

    @app.patch("/api/admin/resource-node-releases/{version}")
    async def set_resource_node_release_published(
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

    @app.delete("/api/admin/resource-node-releases/{version}")
    async def delete_resource_node_release(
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
