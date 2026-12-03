"""
FlopsResourceNode CLI（Headless 压缩包）分发：COS + Redis，流程对齐桌面端发版（上传 → 后台发布 → 用户侧安装指令）。
- 按 variant 维度存储（如 linux-x64），与 frn-headless-{os}-{arch}.tar.gz 命名一致。
- 在线安装脚本：GET /api/resource-node-cli/install（bash），仅当包为 .tar.gz / .tgz 时自动解压并软链 ~/.local/bin/frn；zip 仅支持手动下载。
- 固定版本安装：GET /api/resource-node-cli/install?version=…&variant=…（须已发布），与无参「本机最新」脚本并存。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import quote
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

from subsystems.releasing_system.desktop import require_admin

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

RN_CLI_COS_FOLDER = "flops-resource-node-cli"
# 与 FlopsResourceNode 上传脚本中 frn-headless-{platform}-{arch}.tar.gz 命名对齐
CLI_VARIANTS = frozenset({"linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64"})
RN_CLI_RELEASES_SET = "resource_node_cli_releases"


def _decode_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def _cli_key(version: str, variant: str) -> str:
    return f"resource_node_cli_release:{version}:{variant}"


def _version_tuple(version: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for s in (version or "").strip().split("."):
        try:
            parts.append(int(s))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def _normalize_variant(raw: Any) -> Optional[str]:
    if not raw:
        return None
    v = str(raw).strip().lower().replace("_", "-")
    return v if v in CLI_VARIANTS else None


def _archive_ext_from_filename(filename: str) -> str:
    fn = (filename or "").lower().strip()
    if fn.endswith(".tar.gz") or fn.endswith(".tgz"):
        return "tar.gz"
    if fn.endswith(".zip"):
        return "zip"
    return ""


def _get_redis_user(request: Request) -> "SyncRedisLike":
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return cast("SyncRedisLike", r)


def _public_api_base(request: Request) -> str:
    configured = (os.environ.get("FLOPS_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return "https://flops.xenotech.studio"


def _mget_values(redis_client: "SyncRedisLike", keys: List[str]) -> List[Any]:
    """Batch-fetch Redis string values in 1 MGET (fallback for minimal test fakes)."""
    if not keys:
        return []
    if hasattr(redis_client, "mget"):
        raw = redis_client.mget(keys)
        return list(cast(List[Any], raw)) if raw is not None else []
    return [redis_client.get(k) if redis_client.exists(k) else None for k in keys]


def _get_cli_record(
    redis_client: "SyncRedisLike", key: str
) -> Optional[Dict[str, Any]]:
    raw = redis_client.get(key)
    if raw is None:
        return None
    return cast(Dict[str, Any], json.loads(raw))


def _load_cli_release_entries(
    redis_client: "SyncRedisLike",
    *,
    variant_filter: Optional[str] = None,
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Load ResourceNode CLI release payloads in 1 SMEMBERS + 1 MGET, skipping missing keys."""
    entries: List[Tuple[str, str, str]] = []
    for raw in redis_client.smembers(RN_CLI_RELEASES_SET):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        ver, vrt = comp.split(":", 1)
        if variant_filter is not None and vrt != variant_filter:
            continue
        entries.append((ver, vrt, _cli_key(ver, vrt)))
    if not entries:
        return []
    raw_payloads = _mget_values(redis_client, [key for _, _, key in entries])
    loaded: List[Tuple[str, str, Dict[str, Any]]] = []
    for (ver, vrt, _key), raw_payload in zip(entries, raw_payloads):
        if raw_payload is None:
            continue
        data = cast(Dict[str, Any], json.loads(raw_payload))
        loaded.append((ver, vrt, data))
    return loaded


def _parse_artifact_changelog(data: Dict[str, Any]) -> Any:
    acj = data.get("artifact_changelog_json") or ""
    try:
        return json.loads(acj) if str(acj).strip() else None
    except Exception:
        return None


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


def get_latest_published_record(
    redis_client: "Optional[SyncRedisLike]", variant: str
) -> Optional[Dict[str, Any]]:
    """返回某 variant 下已发布版本中版本号最大的一条原始 Redis 记录。"""
    if not redis_client:
        return None
    best: Optional[Tuple[Tuple[int, ...], Dict[str, Any]]] = None
    for ver, _vrt, data in _load_cli_release_entries(redis_client, variant_filter=variant):
        if data.get("closed") is True:
            continue
        if not data.get("published"):
            continue
        vt = _version_tuple(ver)
        if best is None or vt > best[0]:
            best = (vt, data)
    return best[1] if best else None


def get_download_url_for_filename(
    redis_client: "Optional[SyncRedisLike]", filename: str
) -> Optional[str]:
    """按文件名解析下载直链。

    ⚠️ 各版本文件名可能复用，而 Redis set 的 ``smembers`` 顺序任意——必须挑
    「版本号最大的已发布且未作废」那条。旧写法「首个匹配即返回、命中作废就抛 410」
    会随机解析到某个历史版本，导致下载/安装 410 或装错版本。
    """
    if not redis_client or not filename or ".." in filename or "/" in filename:
        return None
    fn = filename.strip()
    best: Optional[Tuple[Tuple[int, ...], Dict[str, Any]]] = None
    fallback: Optional[Tuple[Tuple[int, ...], Dict[str, Any]]] = None
    closed_hit: Optional[Tuple[str, str]] = None
    for version, variant, data in _load_cli_release_entries(redis_client):
        if (data.get("filename") or "").strip() != fn:
            continue
        if data.get("closed") is True:
            closed_hit = (version, variant)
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
        version, variant = closed_hit
        raise HTTPException(
            status_code=410,
            detail=f"FlopsResourceNode CLI release {version} ({variant}) has been closed and is no longer available for download.",
        )
    return None


def list_cli_releases(redis_client: "Optional[SyncRedisLike]") -> List[Dict[str, Any]]:
    if not redis_client:
        return []
    loaded = _load_cli_release_entries(redis_client)
    core_versions = [
        str(data.get("bundled_core_version") or "").strip()
        for _, _, data in loaded
    ]
    core_changelogs = _load_core_changelogs(redis_client, core_versions)
    out: List[Dict[str, Any]] = []
    for version, variant, data in loaded:
        data["published"] = data.get("published") is True
        data["closed"] = data.get("closed") is True
        data["close_reason"] = data.get("close_reason") or ""
        data["version"] = version
        data["variant"] = variant
        out.append(_decorate_cli_release_row(redis_client, data, core_changelogs=core_changelogs))
    out.sort(key=lambda r: (r.get("uploaded_at") or "", r.get("version") or ""), reverse=True)
    return out


def _install_bash_script(api_base: str) -> str:
    template_path = Path(__file__).resolve().parent / "templates" / "resource_node_cli_install.sh"
    tpl = template_path.read_text(encoding="utf-8")
    return tpl.replace("%%API_BASE%%", api_base)


def _shell_single_quote(s: str) -> str:
    """Wrap for use inside bash single-quoted string."""
    return str(s or "").replace("'", "'\\''")


def _install_bash_script_pinned(
    api_base: str,
    version: str,
    variant: str,
    filename: str,
    archive_ext: str,
) -> str:
    """安装指定已发布版本：tar.gz/tgz 走自动解压；其它格式仅提示手动下载 URL。"""
    ext = (archive_ext or "").strip().lower()
    fn = (filename or "").strip()
    if not fn:
        return (
            "#!/usr/bin/env bash\n"
            "echo \"FlopsResourceNode CLI: missing package filename for this release.\" >&2\n"
            "exit 1\n"
        )
    dl_url = f"{api_base.rstrip('/')}/api/resource-node-cli/download/{quote(fn, safe='')}"
    sq_ver = _shell_single_quote(version)
    sq_vrt = _shell_single_quote(variant)
    sq_url = _shell_single_quote(dl_url)
    if ext not in ("tar.gz", "tgz"):
        ext_disp = ext or "unknown"
        safe_url = dl_url.replace("\\", "\\\\").replace('"', '\\"')
        return (
            "#!/usr/bin/env bash\n"
            f'echo "FlopsResourceNode CLI {version} ({variant}): archive is {ext_disp} — download manually:" >&2\n'
            f'echo "{safe_url}" >&2\n'
            "exit 1\n"
        )
    sq_base = _shell_single_quote(api_base.rstrip("/"))
    return f"""#!/usr/bin/env bash
set -e
API_BASE='{sq_base}'
VERSION='{sq_ver}'
VARIANT='{sq_vrt}'
DOWNLOAD_URL='{sq_url}'
echo "FlopsResourceNode CLI installer (pinned $VERSION / $VARIANT)"
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
curl -fSL "$DOWNLOAD_URL" -o "$TMP"
DEST_PARENT="$HOME/.local/share/frn-cli/versions"
mkdir -p "$DEST_PARENT"
rm -rf "$DEST_PARENT/$VERSION"
mkdir -p "$DEST_PARENT/$VERSION"
tar -xzf "$TMP" -C "$DEST_PARENT/$VERSION"
TOP=$(tar -tzf "$TMP" | head -1 | sed 's|/.*||')
INST_ROOT="$DEST_PARENT/$VERSION/$TOP"
mkdir -p "$HOME/.local/bin"
ln -sf "$INST_ROOT/bin/frn" "$HOME/.local/bin/frn"
echo "Installed FlopsResourceNode CLI to $INST_ROOT"
echo "Symlink: $HOME/.local/bin/frn"
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo 'Tip: add  export PATH="$HOME/.local/bin:$PATH"  to your shell rc.'
fi
"""


def _decorate_cli_release_row(
    redis_client: "Optional[SyncRedisLike]",
    data: Dict[str, Any],
    *,
    core_changelogs: Optional[Dict[str, List[Any]]] = None,
) -> Dict[str, Any]:
    from subsystems.releasing_system.catalog import enrich_record_with_core_meta

    row = dict(data)
    row["artifact_changelog"] = _parse_artifact_changelog(row)
    if core_changelogs is not None:
        bcv = (row.get("bundled_core_version") or "").strip()
        if bcv and bcv in core_changelogs:
            row["core_changelog"] = list(core_changelogs[bcv])
        return row
    return enrich_record_with_core_meta(redis_client, row)


async def upload_cli_release(
    redis_client: "SyncRedisLike",
    file: UploadFile,
    version: str,
    variant: str,
    file_to_url_fn: Callable[..., Any],
    bundled_core_version: Optional[str] = None,
    artifact_changelog_json: Optional[str] = None,
    core_changelog_json: Optional[str] = None,
) -> Dict[str, Any]:
    import asyncio
    import logging

    logger = logging.getLogger(__name__)
    vrt = _normalize_variant(variant)
    if not vrt:
        raise HTTPException(
            status_code=400,
            detail=f"variant must be one of: {', '.join(sorted(CLI_VARIANTS))}",
        )
    ver = (version or "").strip()
    if not ver:
        raise HTTPException(status_code=400, detail="version required (e.g. 0.1.0)")
    fname = (file.filename or "").strip()
    ext = _archive_ext_from_filename(fname)
    if ext not in ("tar.gz", "zip"):
        raise HTTPException(status_code=400, detail="Only .tar.gz, .tgz or .zip is accepted")
    ck = _cli_key(ver, vrt)
    existing: Dict[str, Any] = {}
    if redis_client.exists(ck):
        try:
            existing = cast(Dict[str, Any], json.loads(redis_client.get(ck)))
        except Exception:
            existing = {}
    if existing and existing.get("closed") is True:
        raise HTTPException(
            status_code=409,
            detail=(
                f"FlopsResourceNode CLI release {ver} ({vrt}) is closed and cannot be overwritten. "
                "Reopen it in the admin UI first, or upload under a new version number."
            ),
        )
    if existing and existing.get("published") is True:
        raise HTTPException(
            status_code=409,
            detail=(
                f"CLI release {ver} ({vrt}) is published and locked. "
                "Unpublish in the admin UI before uploading again."
            ),
        )
    file_content = await file.read()
    file_size = len(file_content)
    await file.seek(0)
    # COS 键带版本段（放 folder，_resolve_cos_key 会对 object_name 取 basename）——
    # 各版本上传同名文件，无版本的键会互相覆盖，历史版本不可复现。
    versioned_folder = f"{RN_CLI_COS_FOLDER}/{ver}"
    try:
        cos_url = await asyncio.to_thread(
            file_to_url_fn,
            file,
            folder_name=versioned_folder,
            cos_filename=fname,
        )
    except Exception as e:
        logger.exception("cli release upload to COS failed")
        raise HTTPException(status_code=502, detail=f"Upload to COS failed: {e}") from e
    now = datetime.now(timezone.utc).isoformat()
    data: Dict[str, Any] = {
        "version": ver,
        "variant": vrt,
        "cos_url": cos_url,
        "filename": fname,
        "archive_ext": ext,
        "uploaded_at": now,
        "published": existing.get("published") is True,
        "size": file_size,
    }
    if bundled_core_version is not None and str(bundled_core_version).strip():
        data["bundled_core_version"] = str(bundled_core_version).strip()
    elif existing.get("bundled_core_version"):
        data["bundled_core_version"] = existing["bundled_core_version"]
    if artifact_changelog_json is not None:
        data["artifact_changelog_json"] = str(artifact_changelog_json)
    elif existing.get("artifact_changelog_json"):
        data["artifact_changelog_json"] = existing["artifact_changelog_json"]
    if core_changelog_json is not None:
        data["core_changelog_json"] = str(core_changelog_json)
    elif existing.get("core_changelog_json"):
        data["core_changelog_json"] = existing["core_changelog_json"]
    bcv = (data.get("bundled_core_version") or "").strip()
    ccj = (data.get("core_changelog_json") or "").strip()
    if bcv and ccj:
        from subsystems.releasing_system.catalog import upsert_core_release_meta

        upsert_core_release_meta(redis_client, bcv, ccj)
    redis_client.set(ck, json.dumps(data))
    redis_client.sadd(RN_CLI_RELEASES_SET, f"{ver}:{vrt}")
    return {
        "message": "Uploaded",
        **{k: data[k] for k in ("version", "variant", "cos_url", "published", "filename", "archive_ext")},
    }


def register_resource_node_cli_release_routes(
    app: FastAPI,
    get_current_user_id: Callable[..., str],
    file_to_url_fn: Callable[..., Any],
) -> None:
    redis_dep = Depends(_get_redis_user)

    def _build_rn_cli_info(redis_client: "SyncRedisLike", base: str) -> Dict[str, Any]:
        published_rows: List[Dict[str, Any]] = []
        for version, variant, data in _load_cli_release_entries(redis_client):
            if data.get("closed") is True:
                continue
            if not data.get("published"):
                continue
            published_rows.append(
                {
                    "version": version,
                    "variant": variant,
                    "archive_ext": data.get("archive_ext") or "",
                    "filename": data.get("filename") or "",
                    "bundled_core_version": data.get("bundled_core_version") or "",
                    "artifact_changelog": _parse_artifact_changelog(data),
                }
            )
        install_one_liner = f"curl -fsSL '{base}/api/resource-node-cli/install' | bash"
        return {
            "api_base": base,
            "install_shell_one_liner": install_one_liner,
            "published": published_rows,
            "note": "安装脚本仅对已发布且为 .tar.gz/.tgz 的包自动解压；.zip 请下载后手动解压。",
        }

    @app.get("/api/resource-node-cli/info")
    async def cli_info(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request, redis_client: "SyncRedisLike" = redis_dep
    ) -> Dict[str, Any]:
        """登录用户可读的安装说明（也允许匿名读，便于分享链接）。"""
        base = _public_api_base(request)
        return await asyncio.to_thread(_build_rn_cli_info, redis_client, base)

    @app.get("/api/resource-node-cli/install")
    async def cli_install_script(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request,
        version: Optional[str] = None,
        variant: Optional[str] = None,
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """Bash 安装脚本（macOS / Linux），匿名可访问。

        无参数：按本机 OS/ARCH 拉取该 variant 下**最新已发布**包（与原行为一致）。
        带 version + variant：安装该条**已发布**记录（zip 则脚本内提示手动下载 URL）。
        """
        base = _public_api_base(request)
        v_raw = (version or "").strip()
        vrt_in = (variant or "").strip()
        if v_raw or vrt_in:
            if not v_raw or not vrt_in:
                raise HTTPException(
                    status_code=400,
                    detail="Pinned install requires both query parameters: version and variant.",
                )
            vrt = _normalize_variant(vrt_in)
            if not vrt:
                raise HTTPException(status_code=400, detail="invalid variant")
            key = _cli_key(v_raw, vrt)
            data = await asyncio.to_thread(_get_cli_record, redis_client, key)
            if data is None:
                raise HTTPException(status_code=404, detail="CLI release not found")
            if data.get("closed") is True:
                raise HTTPException(
                    status_code=410,
                    detail=f"FlopsResourceNode CLI release {v_raw} ({vrt}) has been closed and is no longer available for install.",
                )
            if not data.get("published"):
                raise HTTPException(status_code=404, detail="CLI release is not published")
            body = _install_bash_script_pinned(
                base,
                v_raw,
                vrt,
                str(data.get("filename") or ""),
                str(data.get("archive_ext") or ""),
            )
            return PlainTextResponse(body, media_type="text/x-shellscript; charset=utf-8")
        body = await asyncio.to_thread(_install_bash_script, base)
        return PlainTextResponse(body, media_type="text/x-shellscript; charset=utf-8")

    @app.get("/api/resource-node-cli/meta/{variant}")
    async def cli_meta(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        variant: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> Dict[str, Any]:
        """当前 variant 已发布最新包的元数据（供安装脚本使用）。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = await asyncio.to_thread(get_latest_published_record, redis_client, vrt)
        if not data:
            raise HTTPException(status_code=404, detail="No published CLI release for this variant")
        return {
            "version": data.get("version"),
            "variant": vrt,
            "archive_ext": data.get("archive_ext"),
            "filename": data.get("filename"),
        }

    @app.get("/api/resource-node-cli/latest/{variant}")
    async def cli_latest_redirect(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        variant: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """302 到 COS 上最新已发布包。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = await asyncio.to_thread(get_latest_published_record, redis_client, vrt)
        if not data or not data.get("cos_url"):
            raise HTTPException(status_code=404, detail="No published CLI release for this variant")
        return RedirectResponse(url=data["cos_url"], status_code=302)

    @app.get("/api/resource-node-cli/download/{filename}")
    async def cli_download_redirect(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """按文件名重定向到 COS（与桌面端下载类似）。"""
        url = await asyncio.to_thread(get_download_url_for_filename, redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/resource-node-cli-releases/upload")
    async def upload_cli_release_route(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        file: UploadFile = File(...),
        version: str = Form(...),
        variant: str = Form(...),
        bundled_core_version: Optional[str] = Form(None),
        artifact_changelog_json: Optional[str] = Form(None),
        core_changelog_json: Optional[str] = Form(None),
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        require_admin(redis_client, user_id)
        if not file.filename:
            raise HTTPException(status_code=400, detail="File is required")
        return await upload_cli_release(
            redis_client,
            file,
            version,
            variant,
            file_to_url_fn,
            bundled_core_version=bundled_core_version,
            artifact_changelog_json=artifact_changelog_json,
            core_changelog_json=core_changelog_json,
        )

    @app.get("/api/admin/resource-node-cli-releases")
    async def list_cli_admin(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        require_admin(redis_client, user_id)
        return list_cli_releases(redis_client)

    @app.patch("/api/admin/resource-node-cli-releases/{version}")
    async def patch_cli_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        """body: {"variant": "...", "published"?: bool, "closed"?: bool, "close_reason"?: str}。
        published/closed/close_reason 缺省的字段维持原值。不允许结果状态同时 published=true 且 closed=true
        （作废版本必须先解除作废才能发布）。close_reason 随 closed 联动：解除作废（closed=false）时清空，
        避免残留脏数据；作废（closed=true）时若本次请求未提供 close_reason，则写入空串（不沿用历史值）。"""
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        vrt = _normalize_variant(body.get("variant"))
        if not vrt:
            raise HTTPException(status_code=400, detail="body.variant required")
        has_published = "published" in body
        has_closed = "closed" in body
        has_close_reason = "close_reason" in body
        if not has_published and not has_closed and not has_close_reason:
            raise HTTPException(
                status_code=400,
                detail="body must include at least one of: published, closed, close_reason",
            )
        key = _cli_key(version, vrt)
        if not redis_client.exists(key):
            raise HTTPException(status_code=404, detail="Release not found")
        data = cast(Dict[str, Any], json.loads(redis_client.get(key)))
        new_published = bool(body.get("published")) if has_published else (data.get("published") is True)
        new_closed = bool(body.get("closed")) if has_closed else (data.get("closed") is True)
        if new_published and new_closed:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot set published=true and closed=true at the same time for FlopsResourceNode CLI release "
                    f'{version} ({vrt}). Un-close it first, or include "closed": false in this request.'
                ),
            )
        new_close_reason = data.get("close_reason") or ""
        if has_close_reason:
            new_close_reason = str(body.get("close_reason") or "").strip()
            if len(new_close_reason) > 500:
                raise HTTPException(status_code=400, detail="close_reason must be at most 500 characters")
        if not new_closed:
            new_close_reason = ""
        elif has_closed and not has_close_reason:
            new_close_reason = ""
        if has_published:
            data["published"] = new_published
        if has_closed:
            data["closed"] = new_closed
        data["close_reason"] = new_close_reason
        redis_client.set(key, json.dumps(data))
        return {
            "message": "Updated",
            "version": version,
            "variant": vrt,
            "published": data.get("published") is True,
            "closed": data.get("closed") is True,
            "close_reason": data.get("close_reason") or "",
        }

    @app.delete("/api/admin/resource-node-cli-releases/{version}")
    async def delete_cli_release(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> Dict[str, Any]:
        require_admin(redis_client, user_id)
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        body = cast(Dict[str, Any], body_raw) if isinstance(body_raw, dict) else {}
        vrt = _normalize_variant(body.get("variant"))
        if not vrt:
            raise HTTPException(status_code=400, detail="body.variant required")
        key = _cli_key(version, vrt)
        if not redis_client.exists(key):
            raise HTTPException(status_code=404, detail="Release not found")
        redis_client.delete(key)
        redis_client.srem(RN_CLI_RELEASES_SET, f"{version}:{vrt}")
        return {"message": "Deleted", "version": version, "variant": vrt}
