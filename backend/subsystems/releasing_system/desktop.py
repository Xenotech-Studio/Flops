"""
桌面端自动更新：版本元数据与安装包托管、API 路由。
- win32：单文件 .exe。
- darwin-arm64 / darwin-x64：Mac 分架构；均需同时上传 .zip（应用内更新）与 .dmg（Web 下载），artifact=zip / artifact=dmg；
  仅当两者都存在时该版本才展示且参与更新。历史键 darwin 在进程启动时迁移为 darwin-arm64（视为 Apple 芯片）。
- /api/desktop-update/latest-mac.yml → Apple 芯片；/api/desktop-update-mac-x64/latest-mac.yml → Intel（electron-updater 仍拉 latest-mac.yml）。
Redis：desktop_releases（集合）、desktop_release:{version}:{platform}（Mac 时 filename/cos_url 为 zip，filename_dmg/cos_url_dmg 为 dmg）。
"""

import asyncio
import functools
import json
import re
import threading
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

DESKTOP_COS_FOLDER = "flops-desktop"
PLATFORM_WIN32 = "win32"
PLATFORM_LEGACY_DARWIN = "darwin"
PLATFORM_DARWIN_ARM64 = "darwin-arm64"
PLATFORM_DARWIN_X64 = "darwin-x64"
PLATFORMS = (PLATFORM_WIN32, PLATFORM_DARWIN_ARM64, PLATFORM_DARWIN_X64)
STRICT_DESKTOP_PLATFORMS = frozenset(PLATFORMS)
# 与 electron-updater（semver.parse 严格模式）及桌面客户端适配器完全对齐：
# 仅严格三段正式 SemVer x.y.z（无前导零、无两段/四段、无预发布/build 后缀）。
_OFFICIAL_VERSION_RE = re.compile(r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$")
_OFFICIAL_RELEASE_CHANNELS = frozenset(
    {"", "stable", "official", "release", "latest", "prod", "production"}
)
EXT_TO_PLATFORM = {".exe": PLATFORM_WIN32}
PLATFORM_LABEL = {
    PLATFORM_WIN32: "Windows",
    PLATFORM_DARWIN_ARM64: "Mac（Apple 芯片）",
    PLATFORM_DARWIN_X64: "Mac（Intel）",
}
ARTIFACT_ZIP = "zip"
ARTIFACT_DMG = "dmg"

_desktop_legacy_migrate_lock = threading.Lock()
_desktop_legacy_migrated = False


def ensure_desktop_darwin_migrated(redis_client: "Optional[SyncRedisLike]") -> None:
    """进程内至多执行一次：将历史 darwin 键迁到 darwin-arm64。"""
    global _desktop_legacy_migrated
    if not redis_client or _desktop_legacy_migrated:
        return
    with _desktop_legacy_migrate_lock:
        if _desktop_legacy_migrated:
            return
        migrate_legacy_desktop_darwin_to_arm64(redis_client)
        _desktop_legacy_migrated = True


def _is_darwin_platform(platform: str) -> bool:
    return platform in (PLATFORM_DARWIN_ARM64, PLATFORM_DARWIN_X64)


def normalize_desktop_platform_param(plat: str) -> str:
    """将 API 入参中的历史值 darwin 视为 darwin-arm64。"""
    p = (plat or "").strip().lower()
    if p == PLATFORM_LEGACY_DARWIN:
        return PLATFORM_DARWIN_ARM64
    return p


def resolve_desktop_stream_platform(
    query_platform: Optional[str] = None,
    header_platform: Optional[str] = None,
    client_platform: Optional[str] = None,
) -> Optional[str]:
    """解析实时推送订阅声明的桌面端目标平台/架构（严格白名单，绝不猜测）。

    - 仅接受精确平台：win32 / darwin-arm64 / darwin-x64；历史值 darwin 存在架构歧义，拒绝订阅。
    - 若声明了 X-Client-Platform 且不为 desktop（如 web / mobile / cli），拒绝订阅。
    - 若 query 与 header 同时提供但取值不一致，fail closed 返回 None。
    - 缺省或无效值返回 None：连接仍保持正常 inbox SSE，兼容旧客户端/Web/Mobile。
    """
    client_plat = client_platform.strip().lower() if isinstance(client_platform, str) else ""
    if client_plat and client_plat != "desktop":
        return None
    q = query_platform.strip().lower() if isinstance(query_platform, str) else ""
    h = header_platform.strip().lower() if isinstance(header_platform, str) else ""
    if q and h and q != h:
        return None
    candidate = q or h
    if candidate in STRICT_DESKTOP_PLATFORMS:
        return candidate
    return None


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
    """Load desktop release payloads in 1 SMEMBERS + 1 MGET, skipping missing keys."""
    entries: List[Tuple[str, str, str]] = []
    for raw in redis_client.smembers("desktop_releases"):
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


def migrate_legacy_desktop_darwin_to_arm64(redis_client: "Optional[SyncRedisLike]") -> None:
    """将 Redis 中 desktop_release:{v}:darwin 与集合成员 v:darwin 迁移为 darwin-arm64（已有 darwin-arm64 时仅删除遗留键）。"""
    if not redis_client:
        return
    try:
        members = list(redis_client.smembers("desktop_releases"))
    except Exception:
        return
    for raw in members:
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, suffix = comp.split(":", 1)
        if suffix != PLATFORM_LEGACY_DARWIN:
            continue
        old_key = _release_key(version, PLATFORM_LEGACY_DARWIN)
        new_member = f"{version}:{PLATFORM_DARWIN_ARM64}"
        new_key = _release_key(version, PLATFORM_DARWIN_ARM64)
        if not redis_client.exists(old_key):
            try:
                redis_client.srem("desktop_releases", raw)
            except Exception:
                pass
            continue
        if redis_client.exists(new_key):
            try:
                redis_client.delete(old_key)
                redis_client.srem("desktop_releases", raw)
            except Exception:
                pass
            continue
        try:
            payload = redis_client.get(old_key)
            data = cast(Dict[str, Any], json.loads(payload)) if payload else {}
        except Exception:
            data = {}
        data["platform"] = PLATFORM_DARWIN_ARM64
        try:
            redis_client.set(new_key, json.dumps(data))
            redis_client.delete(old_key)
            redis_client.srem("desktop_releases", raw)
            redis_client.sadd("desktop_releases", new_member)
        except Exception:
            pass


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
    return f"desktop_release:{version}:{platform}"


def _version_tuple(version: str) -> Tuple[int, ...]:
    """将 x.y.z 转为 (x,y,z) 便于比较，非数字部分视为 0。"""
    parts: List[int] = []
    for s in (version or "").strip().split("."):
        try:
            parts.append(int(s))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def is_official_desktop_version(version: Any) -> bool:
    """仅严格三段 SemVer x.y.z（无前导零，如 0.6.1）视为正式版；与 electron-updater semver.parse 对齐。"""
    if not isinstance(version, str):
        return False
    return bool(_OFFICIAL_VERSION_RE.fullmatch(version.strip()))


def compare_desktop_versions(a: str, b: str) -> int:
    """比较两个桌面版本号：a < b -> -1, a == b -> 0, a > b -> 1（右补 0 对齐长度）。"""
    ta, tb = _version_tuple(a), _version_tuple(b)
    max_len = max(len(ta), len(tb))
    pa = ta + (0,) * (max_len - len(ta))
    pb = tb + (0,) * (max_len - len(tb))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def is_official_desktop_release_record(
    platform: str, version: str, data: Dict[str, Any]
) -> bool:
    """判定某条桌面发布记录是否为可向客户端分发的正式版本。"""
    if platform not in STRICT_DESKTOP_PLATFORMS:
        return False
    if not is_official_desktop_version(version):
        return False
    if data.get("closed") is True:
        return False
    if data.get("published") is not True:
        return False
    if data.get("is_beta") is True or data.get("prerelease") is True:
        return False
    channel = str(data.get("channel") or "").strip().lower()
    if channel not in _OFFICIAL_RELEASE_CHANNELS:
        return False
    if _is_darwin_platform(platform) and not _is_darwin_release_complete(data):
        return False
    return True


def _compare_desktop_version_deterministic(a: str, b: str) -> int:
    """确定性版本比较：先按补零语义版本比较，相等时再按段数与字典序消解 Redis SMEMBERS 乱序。"""
    cmp = compare_desktop_versions(a, b)
    if cmp != 0:
        return cmp
    la, lb = len(_version_tuple(a)), len(_version_tuple(b))
    if la != lb:
        return -1 if la < lb else 1
    if a < b:
        return -1
    if a > b:
        return 1
    return 0


def get_latest_official_release(
    redis_client: "Optional[SyncRedisLike]", platform: str
) -> Optional[Dict[str, Any]]:
    """返回指定平台的最新正式发布记录（单真源，供 latest*.yml 与实时推送共用）。"""
    if not redis_client or platform not in STRICT_DESKTOP_PLATFORMS:
        return None
    ensure_desktop_darwin_migrated(redis_client)
    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for version, _p, data in _load_release_entries(redis_client, platform_filter=platform):
        if not is_official_desktop_release_record(platform, version, data):
            continue
        candidates.append((version, data))
    if not candidates:
        return None
    version, data = max(
        candidates,
        key=functools.cmp_to_key(
            lambda left, right: _compare_desktop_version_deterministic(left[0], right[0])
        ),
    )
    out = dict(data)
    out["version"] = version.strip()
    out["platform"] = platform
    return out


def get_platform_from_filename(filename: str) -> Optional[str]:
    """根据文件名后缀仅能可靠识别 .exe → win32。.dmg/.zip 必须随表单传 platform（darwin-arm64 / darwin-x64）。"""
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
    data = get_latest_official_release(redis_client, platform)
    if data is None:
        raise HTTPException(status_code=404, detail=f"No published desktop release for {platform}")
    version = str(data["version"])
    ext = ".exe" if platform == PLATFORM_WIN32 else ".zip"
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


def get_download_url(redis_client: "Optional[SyncRedisLike]", filename: str) -> Optional[str]:
    """根据安装包文件名查找 COS 下载 URL。macOS 支持按 zip 或 dmg 文件名分别返回对应 URL（更新用 zip，Web 下载用 dmg）。"""
    if not redis_client or not filename or ".." in filename:
        return None
    ensure_desktop_darwin_migrated(redis_client)
    entries = _load_release_entries(redis_client)
    if not entries:
        return None
    filename = filename.strip()
    # 同一文件名可能跨多条记录复现，而 smembers 顺序任意——必须挑「版本号最大的
    # 已发布且未作废」那条，别拿到第一个匹配就返回（否则会随机撞到历史版本/作废版本）。
    best: Optional[Tuple[Tuple[int, ...], Dict[str, Any], str]] = None
    fallback: Optional[Tuple[Tuple[int, ...], Dict[str, Any], str]] = None
    closed_hit: Optional[Tuple[str, str]] = None
    for version, platform, data in entries:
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
            detail=f"Desktop release {version} ({platform}) has been closed and is no longer available for download.",
        )
    return None


def parse_version_from_filename(filename: str) -> Optional[str]:
    """从文件名解析版本号，支持 .exe、.dmg、.zip（含 -arm64/-mac 等后缀）。"""
    if not filename:
        return None
    match = re.search(r"FlopsDesktop(?:\s+Setup)?-?\s*([\d.]+)(?:[-_](?:arm64|mac|x64))?\.(exe|dmg|zip)", filename, re.IGNORECASE)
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
    - macOS: 需两次上传，artifact=zip 与 artifact=dmg，合并为同一 version:darwin-arm64|darwin-x64 记录；仅当 zip 与 dmg 都存在时该版本视为完整。
    """
    import asyncio
    import base64
    import hashlib
    import logging

    logger = logging.getLogger(__name__)
    ensure_desktop_darwin_migrated(redis_client)
    fname = (file.filename or "").strip()
    plat = normalize_desktop_platform_param((platform or "").strip().lower()) or get_platform_from_filename(fname)
    if plat not in PLATFORMS:
        raise HTTPException(
            status_code=400,
            detail="platform required (win32, darwin-arm64, darwin-x64), or upload .exe with inferred platform",
        )
    ver = (version or "").strip() or parse_version_from_filename(fname)
    if not ver:
        raise HTTPException(
            status_code=400,
            detail="version required or filename must be FlopsDesktop-x.y.z.(exe|dmg|zip)",
        )
    artifact = (artifact or "").strip().lower() or None
    if _is_darwin_platform(plat):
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
            raise HTTPException(status_code=400, detail="artifact is only for macOS (darwin-arm64 / darwin-x64)")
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
                f"Desktop {ver} ({plat_label}) is closed and cannot be overwritten. "
                "Reopen it in the admin UI first, or upload under a new version number."
            ),
        )
    if existing and existing.get("published") is True:
        plat_label = PLATFORM_LABEL.get(plat, plat)
        raise HTTPException(
            status_code=409,
            detail=(
                f"Desktop {ver} ({plat_label}) is published and locked. "
                "Unpublish this release in the admin UI before uploading again."
            ),
        )

    file_content = await file.read()
    file_size = len(file_content)
    sha512_digest = base64.b64encode(hashlib.sha512(file_content).digest()).decode("ascii")
    await file.seek(0)
    cos_filename = fname
    # COS 键带版本段（放 folder，_resolve_cos_key 会对 object_name 取 basename）
    versioned_folder = f"{DESKTOP_COS_FOLDER}/{ver}"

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
    redis_client.sadd("desktop_releases", f"{ver}:{plat}")
    return {"message": "Uploaded", "version": ver, "platform": plat, "cos_url": cos_url, "published": release_data.get("published") is True}


def list_releases(redis_client: "Optional[SyncRedisLike]") -> List[Dict[str, Any]]:
    """列出所有桌面端版本（含 platform、published 标记）。macOS 仅当 zip 与 dmg 均存在时才展示，否则视为损坏不展示。"""
    ensure_desktop_darwin_migrated(redis_client)
    if not redis_client:
        return []
    prepared: List[Dict[str, Any]] = []
    core_versions: List[str] = []
    for _version, platform, data in _load_release_entries(redis_client):
        if _is_darwin_platform(platform) and not _is_darwin_release_complete(data):
            continue
        data["published"] = data.get("published") is True
        data["closed"] = data.get("closed") is True
        data["close_reason"] = data.get("close_reason") or ""
        data["platform_label"] = PLATFORM_LABEL.get(platform, platform)
        if _is_darwin_platform(platform) and data.get("cos_url_dmg"):
            data["cos_url"] = data["cos_url_dmg"]
        bcv = (data.get("bundled_core_version") or "").strip()
        if bcv:
            core_versions.append(bcv)
        prepared.append(data)
    core_changelogs = _load_core_changelogs(redis_client, core_versions) if core_versions else {}
    releases = [
        _decorate_desktop_release_row(redis_client, data, core_changelogs=core_changelogs)
        for data in prepared
    ]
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
    ensure_desktop_darwin_migrated(redis_client)
    platform = normalize_desktop_platform_param(platform)
    if platform not in PLATFORMS or redis_client is None:
        raise HTTPException(status_code=400, detail="platform must be win32, darwin-arm64, or darwin-x64")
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
                f"Cannot set published=true and closed=true at the same time for Desktop {version} ({platform}). "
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

    should_check_advance = new_published and not new_closed
    prev_latest = get_latest_official_release(redis_client, platform) if should_check_advance else None
    redis_client.set(key, json.dumps(data))
    if should_check_advance:
        new_latest = get_latest_official_release(redis_client, platform)
        if new_latest is not None and (
            prev_latest is None
            or compare_desktop_versions(str(new_latest["version"]), str(prev_latest["version"])) > 0
        ):
            from subsystems.releasing_system.desktop_events import publish_desktop_release

            publish_desktop_release(redis_client, platform, new_latest)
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
    ensure_desktop_darwin_migrated(redis_client)
    platform = normalize_desktop_platform_param(platform)
    if platform not in PLATFORMS or redis_client is None:
        raise HTTPException(status_code=400, detail="platform must be win32, darwin-arm64, or darwin-x64")
    key = _release_key(version, platform)
    if not redis_client.exists(key):
        raise HTTPException(status_code=404, detail="Release not found")
    redis_client.delete(key)
    redis_client.srem("desktop_releases", f"{version}:{platform}")
    return {"message": "Deleted", "version": version, "platform": platform}


# -------------------- API 路由注册 --------------------


def _get_redis_user(request: Request) -> "SyncRedisLike":
    """依赖：从 app.state 取 redis_user（用户库），未就绪时 503。"""
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return cast("SyncRedisLike", r)


def register_desktop_update_routes(
    app: FastAPI,
    get_current_user_id: Callable[..., str],
    file_to_url_fn: Callable[..., Any],
) -> None:
    """
    在 FastAPI app 上注册桌面端更新相关路由。
    应在 server 中在 get_current_user_id、file_to_url 就绪后调用。
    """
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/desktop-update/latest.yml")
    async def get_desktop_update_latest_yml(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """Windows 客户端拉取：当前已发布版本的 latest.yml（匿名可访问）。"""
        content = await asyncio.to_thread(get_latest_yml_content, redis_client, PLATFORM_WIN32)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/desktop-update/latest-mac.yml")
    async def get_desktop_update_latest_mac_yml(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """Apple 芯片 Mac：已发布版本的 latest-mac.yml（匿名可访问）。Intel 客户端请将 feed 指向 /api/desktop-update-mac-x64。"""
        content = await asyncio.to_thread(get_latest_yml_content, redis_client, PLATFORM_DARWIN_ARM64)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/desktop-update-mac-x64/latest-mac.yml")
    async def get_desktop_update_latest_mac_intel_yml(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """Intel Mac：将 autoUpdater generic url 设为 …/api/desktop-update-mac-x64 后拉取本路径（仍为 latest-mac.yml 文件名）。"""
        content = await asyncio.to_thread(get_latest_yml_content, redis_client, PLATFORM_DARWIN_X64)
        return PlainTextResponse(content, media_type="text/plain; charset=utf-8")

    @app.get("/api/desktop-update/releases")
    async def list_published_releases(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        platform: Optional[str] = None,
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        """公开接口：列出所有已发布的桌面端版本。可选 ?platform=win32|darwin-arm64|darwin-x64（darwin 视为 darwin-arm64）。"""
        all_releases = await asyncio.to_thread(list_releases, redis_client)
        published = [r for r in all_releases if r.get("published")]
        if platform:
            plat = normalize_desktop_platform_param(platform.strip().lower())
            if plat in PLATFORMS:
                published = [r for r in published if r.get("platform") == plat]
        for r in published:
            r.pop("cos_url", None)
            r.pop("cos_url_dmg", None)
        return published

    @app.get("/api/desktop-update/{filename:path}")
    async def redirect_desktop_update_file(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """桌面端下载安装包：按文件名重定向到 COS。"""
        url = await asyncio.to_thread(get_download_url, redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.get("/api/desktop-update-mac-x64/{filename:path}")
    async def redirect_desktop_update_file_intel_mac(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """与上同：Intel Mac 的 generic feed 基址为 …/api/desktop-update-mac-x64，yml 内相对 url 会请求本路径。"""
        url = await asyncio.to_thread(get_download_url, redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/desktop-releases/upload")
    async def upload_desktop_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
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
        """管理员上传桌面端安装包（仅限管理员）。Windows: .exe；macOS: 表单 platform=darwin-arm64|darwin-x64，且需上传两次 .zip（artifact=zip）与 .dmg（artifact=dmg）。"""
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

    @app.get("/api/admin/desktop-releases")
    async def list_desktop_releases(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        """管理员：列出所有桌面端版本（仅限管理员）。"""
        require_admin(redis_client, user_id)
        return list_releases(redis_client)

    @app.patch("/api/admin/desktop-releases/{version}")
    async def set_desktop_release_published(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员：设置某版本在某平台下已发布/未发布，或作废/解除作废。
        body: {"platform": "win32"|"darwin-arm64"|"darwin-x64", "published"?: bool, "closed"?: bool, "close_reason"?: str}。
        published/closed/close_reason 缺省的字段维持原值；不允许结果状态同时 published=true 且 closed=true。"""
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        plat = normalize_desktop_platform_param((body.get("platform") or "").strip().lower())
        if plat not in PLATFORMS:
            raise HTTPException(status_code=400, detail="body.platform is required (win32, darwin-arm64, darwin-x64)")
        if "published" not in body and "closed" not in body and "close_reason" not in body:
            raise HTTPException(
                status_code=400, detail="body must include at least one of: published, closed, close_reason"
            )
        published = bool(body.get("published")) if "published" in body else None
        closed = bool(body.get("closed")) if "closed" in body else None
        close_reason = str(body.get("close_reason") or "") if "close_reason" in body else None
        return await asyncio.to_thread(
            set_release_published, redis_client, version, plat, published, closed, close_reason
        )

    @app.delete("/api/admin/desktop-releases/{version}")
    async def delete_desktop_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """管理员：删除某版本在某平台下的记录。body: {"platform": "win32"|"darwin-arm64"|"darwin-x64"}。"""
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        plat = normalize_desktop_platform_param((body.get("platform") or "").strip().lower())
        if plat not in PLATFORMS:
            raise HTTPException(status_code=400, detail="body.platform is required (win32, darwin-arm64, darwin-x64)")
        return delete_release(redis_client, version, plat)
