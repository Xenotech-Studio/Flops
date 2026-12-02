"""
FlopsResourceNode 桌面应用自动更新：版本元数据与安装包托管、API 路由。
- win32：单文件 .exe。
- darwin：需同时上传 .zip（应用内更新）与 .dmg（Web 下载），artifact=zip / artifact=dmg；仅当两者都存在时该版本才展示且参与更新；latest-mac.yml 返回 zip，Web 下载按钮返回 dmg。
Redis：resource_node_releases（集合）、resource_node_release:{version}:{platform}（darwin 时存 filename/cos_url 为 zip，filename_dmg/cos_url_dmg 为 dmg）。
"""

import asyncio
import json
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

try:
    # config.py 被 gitignore，真实管理员列表应只放这里
    from config import ADMIN_USER_IDS as _ADMIN_USER_IDS
except Exception:
    # 未配置时只允许 steven，避免在没有本地 config.py 的环境里直接报错
    _ADMIN_USER_IDS = ("steven",)  # pyright: ignore[reportConstantRedefinition]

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
    redis_client: "Optional[SyncRedisLike]",
    release_data: Dict[str, Any],
    existing: Dict[str, Any],
    bundled_core_version: Optional[str],
    artifact_changelog_json: Optional[str],
    core_changelog_json: Optional[str],
) -> None:
    """合并随包 Core 版本与 changelog 字段，并在提供 core_changelog_json 时 upsert Core 元数据。"""
    from subsystems.releasing_system.catalog import upsert_core_release_meta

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


def _mget_values(redis_client: "SyncRedisLike", keys: List[str]) -> List[Any]:
    """Batch-fetch Redis string values in 1 MGET (fallback for minimal test fakes)."""
    if not keys:
        return []
    if hasattr(redis_client, "mget"):
        raw = redis_client.mget(keys)
        return list(cast(List[Any], raw)) if raw is not None else []
    return [redis_client.get(k) if redis_client.exists(k) else None for k in keys]


def _load_release_entries(
    redis_client: "SyncRedisLike",
    *,
    platform_filter: Optional[str] = None,
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Load ResourceNode app release payloads in 1 SMEMBERS + 1 MGET, skipping missing keys."""
    entries: List[Tuple[str, str, str]] = []
    for raw in redis_client.smembers("resource_node_releases"):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, plat = comp.split(":", 1)
        if platform_filter is not None and plat != platform_filter:
            continue
        entries.append((version, plat, _release_key(version, plat)))
    if not entries:
        return []
    raw_payloads = _mget_values(redis_client, [key for _, _, key in entries])
    loaded: List[Tuple[str, str, Dict[str, Any]]] = []
    for (version, plat, _key), raw_payload in zip(entries, raw_payloads):
        if raw_payload is None:
            continue
        data = cast(Dict[str, Any], json.loads(raw_payload))
        loaded.append((version, plat, data))
    return loaded


def _load_core_changelogs(
    redis_client: "SyncRedisLike", core_versions: List[str]
) -> Dict[str, List[Any]]:
    """Batch-load unique bundled Core changelogs in 1 MGET."""
    from subsystems.releasing_system.catalog import core_meta_key, parse_changelog_json_array

    unique_versions: List[str] = list(dict.fromkeys(v for v in core_versions if v))
    if not unique_versions:
        return {}
    raw_metas = _mget_values(redis_client, [core_meta_key(v) for v in unique_versions])
    out: Dict[str, List[Any]] = {}
    for ver, raw_meta in zip(unique_versions, raw_metas):
        if raw_meta is None:
            continue
        try:
            meta: Any = json.loads(raw_meta)
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        meta_dict = cast(Dict[str, Any], meta)
        out[ver] = parse_changelog_json_array(meta_dict.get("changelog_json"))
    return out


def _decorate_desktop_release_row(
    redis_client: "Optional[SyncRedisLike]",
    data: Dict[str, Any],
    *,
    core_changelogs: Optional[Dict[str, List[Any]]] = None,
) -> Dict[str, Any]:
    from subsystems.releasing_system.catalog import enrich_record_with_core_meta

    row = dict(data)
    acj = row.get("artifact_changelog_json") or ""
    try:
        row["artifact_changelog"] = json.loads(acj) if str(acj).strip() else None
    except Exception:
        row["artifact_changelog"] = None
    if core_changelogs is not None:
        bcv = (row.get("bundled_core_version") or "").strip()
        if bcv and bcv in core_changelogs:
            row["core_changelog"] = list(core_changelogs[bcv])
        return row
    return enrich_record_with_core_meta(redis_client, row)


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


def _release_key(version: str, platform: str) -> str:
    return f"resource_node_release:{version}:{platform}"


def _version_tuple(version: str) -> Tuple[int, ...]:
    """将 x.y.z 转为 (x,y,z) 便于比较，非数字部分视为 0。"""
    parts: List[int] = []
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


def _is_darwin_release_complete(data: Dict[str, Any]) -> bool:
    """macOS 版本仅当同时存在 zip（应用内更新）与 dmg（Web 下载）时为完整。"""
    return bool(data.get("cos_url") and data.get("cos_url_dmg"))


def get_latest_yml_content(redis_client: "Optional[SyncRedisLike]", platform: str) -> str:
    """返回指定平台已发布版本中最新版本的 latest.yml 正文。无发布版本时抛出 HTTPException。macOS 仅返回 zip 的地址（应用内更新必须用 zip）。"""
    if not redis_client:
        raise HTTPException(status_code=503, detail="Service unavailable")
    if platform not in PLATFORMS:
        raise HTTPException(status_code=400, detail="Invalid platform")
    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for version, _p, data in _load_release_entries(redis_client, platform_filter=platform):
        if data.get("closed") is True:
            continue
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


def get_download_url(redis_client: "Optional[SyncRedisLike]", filename: str) -> Optional[str]:
    """根据安装包文件名查找 COS 下载 URL。macOS 支持按 zip 或 dmg 文件名分别返回对应 URL（更新用 zip，Web 下载用 dmg）。"""
    if not redis_client or not filename or ".." in filename:
        return None
    filename = filename.strip()
    # smembers 顺序任意：同名文件跨记录复现时，要挑「版本号最大的已发布且未作废」那条，
    # 不能首个匹配就返回（否则会随机撞到历史/作废版本）。
    best: Optional[Tuple[Tuple[int, ...], Dict[str, Any], str]] = None
    fallback: Optional[Tuple[Tuple[int, ...], Dict[str, Any], str]] = None
    closed_hit: Optional[Tuple[str, str]] = None
    for version, platform, data in _load_release_entries(redis_client):
        if (data.get("filename") or "").strip() == filename:
            url_field = "cos_url"
        elif (data.get("filename_dmg") or "").strip() == filename:
            url_field = "cos_url_dmg"
        else:
            continue
        if data.get("closed") is True:
            closed_hit = (version, platform)
            continue
        vt = _version_tuple(version)
        if data.get("published") is True:
            if best is None or vt > best[0]:
                best = (vt, data, url_field)
        elif fallback is None or vt > fallback[0]:
            fallback = (vt, data, url_field)
    if best is not None:
        return best[1].get(best[2])
    if fallback is not None:
        return fallback[1].get(fallback[2])
    if closed_hit is not None:
        version, platform = closed_hit
        raise HTTPException(
            status_code=410,
            detail=f"Resource Node release {version} ({platform}) has been closed and is no longer available for download.",
        )
    return None


def parse_version_from_filename(filename: str) -> Optional[str]:
    """从文件名解析版本号，支持 .exe、.dmg、.zip（含 -arm64/-mac 等后缀）。"""
    if not filename:
        return None
    match = re.search(r"FlopsResourceNode(?:\s+Setup)?-?\s*([\d.]+)(?:[-_](?:arm64|mac|x64))?\.(exe|dmg|zip)", filename, re.IGNORECASE)
    return match.group(1) if match else None


async def upload_release(
    redis_client: "SyncRedisLike",
    file: UploadFile,
    version: Optional[str],
    platform: Optional[str],
    file_to_url_fn: Callable[..., Any],
    artifact: Optional[str] = None,
    bundled_core_version: Optional[str] = None,
    artifact_changelog_json: Optional[str] = None,
    core_changelog_json: Optional[str] = None,
) -> Dict[str, Any]:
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
    existing: Dict[str, Any] = {}
    if redis_client.exists(rkey):
        try:
            existing = cast(Dict[str, Any], json.loads(redis_client.get(rkey)))
        except Exception:
            existing = {}
    if existing and existing.get("closed") is True:
        plat_label = PLATFORM_LABEL.get(plat, plat)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Resource Node {ver} ({plat_label}) is closed and cannot be overwritten. "
                "Reopen it in the admin UI first, or upload under a new version number."
            ),
        )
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
    # COS 键带版本段（放 folder，_resolve_cos_key 会对 object_name 取 basename）
    versioned_folder = f"{RESOURCE_NODE_COS_FOLDER}/{ver}"

    try:
        cos_url = await asyncio.to_thread(
            file_to_url_fn,
            file,
            folder_name=versioned_folder,
            cos_filename=cos_filename,
        )
    except Exception as e:
        logger.exception("desktop release upload to COS failed")
        raise HTTPException(status_code=502, detail=f"Upload to COS failed: {e}") from e
    now = datetime.now(timezone.utc).isoformat()

    release_data: Dict[str, Any]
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


def list_releases(redis_client: "Optional[SyncRedisLike]") -> List[Dict[str, Any]]:
    """列出所有Resource Node版本（含 platform、published 标记）。macOS 仅当 zip 与 dmg 均存在时才展示，否则视为损坏不展示。"""
    if not redis_client:
        return []
    loaded = [
        (version, platform, data)
        for version, platform, data in _load_release_entries(redis_client)
        if not (platform == PLATFORM_DARWIN and not _is_darwin_release_complete(data))
    ]
    core_versions = [
        str(data.get("bundled_core_version") or "").strip()
        for _, _, data in loaded
    ]
    core_changelogs = _load_core_changelogs(redis_client, core_versions)
    releases: List[Dict[str, Any]] = []
    for _version, platform, data in loaded:
        data["published"] = data.get("published") is True
        data["closed"] = data.get("closed") is True
        data["close_reason"] = data.get("close_reason") or ""
        data["platform_label"] = PLATFORM_LABEL.get(platform, platform)
        if platform == PLATFORM_DARWIN and data.get("cos_url_dmg"):
            data["cos_url"] = data["cos_url_dmg"]
        releases.append(_decorate_desktop_release_row(redis_client, data, core_changelogs=core_changelogs))
    releases.sort(key=lambda r: r.get("uploaded_at") or r.get("version") or "", reverse=True)
    return releases


def set_release_published(
    redis_client: "Optional[SyncRedisLike]",
    version: str,
    platform: str,
    published: Optional[bool],
    closed: Optional[bool] = None,
    close_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """设置某版本在某平台下的发布 / 作废状态。published、closed 为 None 表示本次请求未提供该字段，维持原值。
    同平台可多版本同时为已发布，客户端取最新版本。不允许结果状态同时 published=true 且 closed=true。
    close_reason 为 None 表示本次请求未提供；随 closed 联动——解除作废时清空，避免残留脏数据；
    作废时若未提供 close_reason，则写入空串（不沿用历史值）。"""
    if platform not in PLATFORMS or redis_client is None:
        raise HTTPException(status_code=400, detail="platform must be win32 or darwin")
    key = _release_key(version, platform)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    data = cast(Dict[str, Any], json.loads(redis_client.get(key)))
    new_published = bool(published) if published is not None else (data.get("published") is True)
    new_closed = bool(closed) if closed is not None else (data.get("closed") is True)
    if new_published and new_closed:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot set published=true and closed=true at the same time for Resource Node {version} ({platform}). "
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
        "platform": platform,
        "published": data.get("published") is True,
        "closed": data.get("closed") is True,
        "close_reason": data.get("close_reason") or "",
    }


def delete_release(
    redis_client: "Optional[SyncRedisLike]", version: str, platform: str
) -> Dict[str, Any]:
    """删除某版本在某平台下的记录（Redis + 集合成员）。COS 文件不删。"""
    if platform not in PLATFORMS or redis_client is None:
        raise HTTPException(status_code=400, detail="platform must be win32 or darwin")
    key = _release_key(version, platform)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    redis_client.delete(key)
    redis_client.srem("resource_node_releases", f"{version}:{platform}")
    return {"message": "Deleted", "version": version, "platform": platform}


# -------------------- API 路由注册 --------------------


def _get_redis_user(request: Request) -> "SyncRedisLike":
    """依赖：从 app.state 取 redis_user（用户库），未就绪时 503。"""
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return cast("SyncRedisLike", r)


def register_resource_node_release_routes(
    app: FastAPI,
    get_current_user_id: Callable[..., str],
    file_to_url_fn: Callable[..., Any],
) -> None:
    """
    在 FastAPI app 上注册Resource Node更新相关路由。
    应在 server 中在 get_current_user_id、file_to_url 就绪后调用。
    """
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/resource-node-update/latest.yml")
    async def get_resource_node_update_latest_yml(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """Windows 客户端拉取：当前已发布版本的 latest.yml（匿名可访问）。"""
        content = await asyncio.to_thread(get_latest_yml_content, redis_client, PLATFORM_WIN32)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/resource-node-update/latest-mac.yml")
    async def get_resource_node_update_latest_mac_yml(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """Mac 客户端拉取：当前已发布版本的 latest-mac.yml（匿名可访问）。"""
        content = await asyncio.to_thread(get_latest_yml_content, redis_client, PLATFORM_DARWIN)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/resource-node-update/releases")
    async def list_published_resource_node_releases(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        platform: Optional[str] = None,
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        """公开接口：列出所有已发布的Resource Node版本。可选 ?platform=win32|darwin 筛选。"""
        all_releases = await asyncio.to_thread(list_releases, redis_client)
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
    async def redirect_resource_node_update_file(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """Resource Node下载安装包：按文件名重定向到 COS。"""
        url = await asyncio.to_thread(get_download_url, redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/resource-node-releases/upload")
    async def upload_resource_node_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        file: UploadFile = File(...),
        version: Optional[str] = Form(None),
        platform: Optional[str] = Form(None),
        artifact: Optional[str] = Form(None),
        bundled_core_version: Optional[str] = Form(None),
        artifact_changelog_json: Optional[str] = Form(None),
        core_changelog_json: Optional[str] = Form(None),
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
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
    async def list_resource_node_releases(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        """管理员：列出所有Resource Node版本（仅限管理员）。"""
        require_admin(redis_client, user_id)
        return list_releases(redis_client)

    @app.patch("/api/admin/resource-node-releases/{version}")
    async def set_resource_node_release_published(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员：设置某版本在某平台下已发布/未发布，或作废/解除作废。
        body: {"platform": "win32"|"darwin", "published"?: bool, "closed"?: bool, "close_reason"?: str}。
        published/closed/close_reason 缺省的字段维持原值；不允许结果状态同时 published=true 且 closed=true。"""
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        plat = (body.get("platform") or "").strip().lower()
        if plat not in PLATFORMS:
            raise HTTPException(status_code=400, detail="body.platform is required (win32 or darwin)")
        if "published" not in body and "closed" not in body and "close_reason" not in body:
            raise HTTPException(
                status_code=400, detail="body must include at least one of: published, closed, close_reason"
            )
        published = bool(body.get("published")) if "published" in body else None
        closed = bool(body.get("closed")) if "closed" in body else None
        close_reason = str(body.get("close_reason") or "") if "close_reason" in body else None
        return set_release_published(redis_client, version, plat, published, closed, close_reason)

    @app.delete("/api/admin/resource-node-releases/{version}")
    async def delete_resource_node_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员：删除某版本在某平台下的记录。body: {"platform": "win32"|"darwin"}。"""
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        plat = (body.get("platform") or "").strip().lower()
        if plat not in PLATFORMS:
            raise HTTPException(status_code=400, detail="body.platform is required (win32 or darwin)")
        return delete_release(redis_client, version, plat)
