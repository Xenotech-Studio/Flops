"""
Flops 命令行（Headless 压缩包）分发：COS + Redis，流程对齐桌面端发版（上传 → 后台发布 → 用户侧安装指令）。
- 按 variant 维度存储（如 linux-x64），与 build-headless 产物名 flops-headless-{os}-{arch} 一致。
- 在线安装脚本：GET /api/cli/install（bash），仅当包为 .tar.gz / .tgz 时自动解压并软链 ~/.local/bin/flops；zip 仅支持手动下载。
  - 默认装 stable（最新已发布）；脚本接受 `--beta` 参数装 beta（最大 unpublished 且 > max(published)）。
- 固定版本安装：GET /api/cli/install?version=…&variant=…，**published 与未发布皆可**（版本号+variant 即记录锚点；未发布版即 beta / 过期 beta 候选）。
- Beta 通道：GET /api/cli/meta-beta/{variant}, GET /api/cli/latest-beta/{variant}（无 beta 时 404）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import quote
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse

from releasing_system.desktop import require_admin

CLI_COS_FOLDER = "flops-cli"
# 与 FlopsDesktop/scripts/build-headless.js 中 packageDirName = flops-headless-{platform}-{arch} 对齐
CLI_VARIANTS = frozenset({"linux-x64", "linux-arm64", "darwin-x64", "darwin-arm64", "windows-x64"})
CLI_RELEASES_SET = "cli_releases"


def _decode_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return str(raw)


def _cli_key(version: str, variant: str) -> str:
    return f"cli_release:{version}:{variant}"


def _version_tuple(version: str) -> tuple:
    parts = []
    for s in (version or "").strip().split("."):
        try:
            parts.append(int(s))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


def _normalize_variant(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    v = raw.strip().lower().replace("_", "-")
    return v if v in CLI_VARIANTS else None


def _archive_ext_from_filename(filename: str) -> str:
    fn = (filename or "").lower().strip()
    if fn.endswith(".tar.gz") or fn.endswith(".tgz"):
        return "tar.gz"
    if fn.endswith(".zip"):
        return "zip"
    return ""


def _get_redis_user(request: Request):
    r = getattr(request.app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="Service unavailable")
    return r


def _public_api_base(request: Request) -> str:
    configured = (os.environ.get("FLOPS_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return "https://flops.xenotech.studio"


def get_latest_published_record(redis_client, variant: str) -> Optional[dict]:
    """返回某 variant 下已发布版本中版本号最大的一条原始 Redis 记录。"""
    if not redis_client:
        return None
    best: Optional[tuple] = None  # (tuple_version, data)
    for raw in redis_client.smembers(CLI_RELEASES_SET):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        ver, vrt = comp.split(":", 1)
        if vrt != variant:
            continue
        key = _cli_key(ver, variant)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        if not data.get("published"):
            continue
        vt = _version_tuple(ver)
        if best is None or vt > best[0]:
            best = (vt, data)
    return best[1] if best else None


def get_latest_beta_record(redis_client, variant: str) -> Optional[dict]:
    """返回某 variant 下当前 beta 记录：max(unpublished) where version > max(published)。

    若没有 published 记录，则任何 unpublished 中版本号最大者即为 beta；
    若所有 unpublished 的版本号都 <= max(published)，则返回 None（不存在 beta）。
    """
    if not redis_client:
        return None
    latest_pub_vt: Optional[tuple] = None
    candidates: list[tuple] = []  # (vt, data)
    for raw in redis_client.smembers(CLI_RELEASES_SET):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        ver, vrt = comp.split(":", 1)
        if vrt != variant:
            continue
        key = _cli_key(ver, variant)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        vt = _version_tuple(ver)
        if data.get("published"):
            if latest_pub_vt is None or vt > latest_pub_vt:
                latest_pub_vt = vt
        else:
            candidates.append((vt, data))
    if not candidates:
        return None
    if latest_pub_vt is not None:
        candidates = [c for c in candidates if c[0] > latest_pub_vt]
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def get_download_url_for_filename(redis_client, filename: str) -> Optional[str]:
    if not redis_client or not filename or ".." in filename or "/" in filename:
        return None
    fn = filename.strip()
    for raw in redis_client.smembers(CLI_RELEASES_SET):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, variant = comp.split(":", 1)
        key = _cli_key(version, variant)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        if (data.get("filename") or "").strip() == fn:
            return data.get("cos_url")
    return None


def list_cli_releases(redis_client) -> list:
    if not redis_client:
        return []
    out = []
    for raw in redis_client.smembers(CLI_RELEASES_SET):
        comp = _decode_str(raw)
        if ":" not in comp:
            continue
        version, variant = comp.split(":", 1)
        key = _cli_key(version, variant)
        if not redis_client.exists(key):
            continue
        data = json.loads(redis_client.get(key))
        data["published"] = data.get("published") is True
        data["version"] = version
        data["variant"] = variant
        out.append(_decorate_cli_release_row(redis_client, data))
    out.sort(key=lambda r: (r.get("uploaded_at") or "", r.get("version") or ""), reverse=True)
    return out


def _install_bash_script(api_base: str) -> str:
    template_path = Path(__file__).resolve().parent / "templates" / "cli_install.sh"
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
            "echo \"Flops CLI: missing package filename for this release.\" >&2\n"
            "exit 1\n"
        )
    dl_url = f"{api_base.rstrip('/')}/api/cli/download/{quote(fn, safe='')}"
    sq_ver = _shell_single_quote(version)
    sq_vrt = _shell_single_quote(variant)
    sq_url = _shell_single_quote(dl_url)
    if ext not in ("tar.gz", "tgz"):
        ext_disp = ext or "unknown"
        safe_url = dl_url.replace("\\", "\\\\").replace('"', '\\"')
        return (
            "#!/usr/bin/env bash\n"
            f'echo "Flops CLI {version} ({variant}): archive is {ext_disp} — download manually:" >&2\n'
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
echo "Flops CLI installer (pinned $VERSION / $VARIANT)"
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
curl -fSL "$DOWNLOAD_URL" -o "$TMP"
DEST_PARENT="$HOME/.local/share/flops-cli/versions"
mkdir -p "$DEST_PARENT"
rm -rf "$DEST_PARENT/$VERSION"
mkdir -p "$DEST_PARENT/$VERSION"
tar -xzf "$TMP" -C "$DEST_PARENT/$VERSION"
TOP=$(tar -tzf "$TMP" | head -1 | sed 's|/.*||')
INST_ROOT="$DEST_PARENT/$VERSION/$TOP"
mkdir -p "$HOME/.local/bin"
ln -sf "$INST_ROOT/bin/flops" "$HOME/.local/bin/flops"
echo "Installed Flops CLI to $INST_ROOT"
echo "Symlink: $HOME/.local/bin/flops"
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo 'Tip: add  export PATH="$HOME/.local/bin:$PATH"  to your shell rc.'
fi
"""


def _decorate_cli_release_row(redis_client, data: dict) -> dict:
    from releasing_system.catalog import enrich_record_with_core_meta

    row = dict(data)
    acj = row.get("artifact_changelog_json") or ""
    try:
        row["artifact_changelog"] = json.loads(acj) if str(acj).strip() else None
    except Exception:
        row["artifact_changelog"] = None
    return enrich_record_with_core_meta(redis_client, row)


async def upload_cli_release(
    redis_client,
    file: UploadFile,
    version: str,
    variant: str,
    file_to_url_fn: Callable,
    bundled_core_version: Optional[str] = None,
    artifact_changelog_json: Optional[str] = None,
    core_changelog_json: Optional[str] = None,
) -> dict:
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
    existing: dict = {}
    if redis_client.exists(ck):
        try:
            existing = json.loads(redis_client.get(ck))
        except Exception:
            existing = {}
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
    try:
        cos_url = await asyncio.to_thread(
            file_to_url_fn,
            file,
            folder_name=CLI_COS_FOLDER,
            cos_filename=fname,
        )
    except Exception as e:
        logger.exception("cli release upload to COS failed")
        raise HTTPException(status_code=502, detail=f"Upload to COS failed: {e}") from e
    now = datetime.now(timezone.utc).isoformat()
    data = {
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
        from releasing_system.catalog import upsert_core_release_meta

        upsert_core_release_meta(redis_client, bcv, ccj)
    redis_client.set(ck, json.dumps(data))
    redis_client.sadd(CLI_RELEASES_SET, f"{ver}:{vrt}")
    return {
        "message": "Uploaded",
        **{k: data[k] for k in ("version", "variant", "cos_url", "published", "filename", "archive_ext")},
    }


def register_cli_release_routes(
    app,
    get_current_user_id: Callable,
    file_to_url_fn: Callable,
) -> None:
    redis_dep = Depends(_get_redis_user)

    @app.get("/api/cli/info")
    async def cli_info(request: Request, redis_client=redis_dep):
        """登录用户可读的安装说明（也允许匿名读，便于分享链接）。"""
        base = _public_api_base(request)
        published_rows = []
        for raw in redis_client.smembers(CLI_RELEASES_SET):
            comp = _decode_str(raw)
            if ":" not in comp:
                continue
            version, variant = comp.split(":", 1)
            key = _cli_key(version, variant)
            if not redis_client.exists(key):
                continue
            data = json.loads(redis_client.get(key))
            if not data.get("published"):
                continue
            published_rows.append(
                {
                    "version": version,
                    "variant": variant,
                    "archive_ext": data.get("archive_ext") or "",
                    "filename": data.get("filename") or "",
                    "bundled_core_version": data.get("bundled_core_version") or "",
                    "artifact_changelog": _decorate_cli_release_row(redis_client, data).get("artifact_changelog"),
                }
            )
        install_one_liner = f"curl -fsSL '{base}/api/cli/install' | bash"
        install_one_liner_beta = f"curl -fsSL '{base}/api/cli/install' | bash -s -- --beta"
        # 探测是否存在任意 variant 的 beta，决定是否对外暴露 Beta 一行命令。
        has_any_beta = False
        for vrt_name in CLI_VARIANTS:
            if get_latest_beta_record(redis_client, vrt_name) is not None:
                has_any_beta = True
                break
        return {
            "api_base": base,
            "install_shell_one_liner": install_one_liner,
            "install_shell_one_liner_beta": install_one_liner_beta if has_any_beta else "",
            "has_beta": has_any_beta,
            "published": published_rows,
            "note": "安装脚本仅对已发布且为 .tar.gz/.tgz 的包自动解压；.zip 请下载后手动解压。",
        }

    @app.get("/api/cli/install")
    async def cli_install_script(
        request: Request,
        version: Optional[str] = None,
        variant: Optional[str] = None,
        redis_client=redis_dep,
    ):
        """Bash 安装脚本（macOS / Linux），匿名可访问。

        无参数：按本机 OS/ARCH 拉取最新 stable（脚本内可加 `--beta` 改装 beta）。
        带 version + variant：安装该条具体记录（published 与未发布皆可——版本号+variant 即记录锚点；
        未发布版本就是 beta 或过期 beta 候选，由调用者自行确认）。zip 则脚本内提示手动下载 URL。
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
            if not redis_client.exists(key):
                raise HTTPException(status_code=404, detail="CLI release not found")
            data = json.loads(redis_client.get(key))
            body = _install_bash_script_pinned(
                base,
                v_raw,
                vrt,
                str(data.get("filename") or ""),
                str(data.get("archive_ext") or ""),
            )
            return PlainTextResponse(body, media_type="text/x-shellscript; charset=utf-8")
        body = _install_bash_script(base)
        return PlainTextResponse(body, media_type="text/x-shellscript; charset=utf-8")

    @app.get("/api/cli/meta/{variant}")
    async def cli_meta(variant: str, redis_client=redis_dep):
        """当前 variant 已发布最新包的元数据（供安装脚本使用）。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = get_latest_published_record(redis_client, vrt)
        if not data:
            raise HTTPException(status_code=404, detail="No published CLI release for this variant")
        return {
            "version": data.get("version"),
            "variant": vrt,
            "archive_ext": data.get("archive_ext"),
            "filename": data.get("filename"),
        }

    @app.get("/api/cli/latest/{variant}")
    async def cli_latest_redirect(variant: str, redis_client=redis_dep):
        """302 到 COS 上最新已发布包。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = get_latest_published_record(redis_client, vrt)
        if not data or not data.get("cos_url"):
            raise HTTPException(status_code=404, detail="No published CLI release for this variant")
        return RedirectResponse(url=data["cos_url"], status_code=302)

    @app.get("/api/cli/meta-beta/{variant}")
    async def cli_meta_beta(variant: str, redis_client=redis_dep):
        """当前 variant 的 beta 元数据：max(unpublished) where version > max(published)；无 beta 则 404。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = get_latest_beta_record(redis_client, vrt)
        if not data:
            raise HTTPException(status_code=404, detail="No beta CLI release for this variant")
        return {
            "version": data.get("version"),
            "variant": vrt,
            "archive_ext": data.get("archive_ext"),
            "filename": data.get("filename"),
        }

    @app.get("/api/cli/latest-beta/{variant}")
    async def cli_latest_beta_redirect(variant: str, redis_client=redis_dep):
        """302 到 COS 上 beta 包；无 beta 则 404。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = get_latest_beta_record(redis_client, vrt)
        if not data or not data.get("cos_url"):
            raise HTTPException(status_code=404, detail="No beta CLI release for this variant")
        return RedirectResponse(url=data["cos_url"], status_code=302)

    @app.get("/api/cli/download/{filename}")
    async def cli_download_redirect(filename: str, redis_client=redis_dep):
        """按文件名重定向到 COS（与桌面端下载类似）。"""
        url = get_download_url_for_filename(redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/cli-releases/upload")
    async def upload_cli_release_route(
        file: UploadFile = File(...),
        version: str = Form(...),
        variant: str = Form(...),
        bundled_core_version: Optional[str] = Form(None),
        artifact_changelog_json: Optional[str] = Form(None),
        core_changelog_json: Optional[str] = Form(None),
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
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

    @app.get("/api/admin/cli-releases")
    async def list_cli_admin(
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        require_admin(redis_client, user_id)
        return list_cli_releases(redis_client)

    @app.patch("/api/admin/cli-releases/{version}")
    async def patch_cli_release(
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        require_admin(redis_client, user_id)
        try:
            body = await request.json()
        except Exception:
            body = {}
        vrt = _normalize_variant(body.get("variant"))
        if not vrt:
            raise HTTPException(status_code=400, detail="body.variant required")
        key = _cli_key(version, vrt)
        if not redis_client.exists(key):
            raise HTTPException(status_code=404, detail="Release not found")
        data = json.loads(redis_client.get(key))
        data["published"] = body.get("published") is True
        redis_client.set(key, json.dumps(data))
        return {"message": "Updated", "version": version, "variant": vrt, "published": data["published"]}

    @app.delete("/api/admin/cli-releases/{version}")
    async def delete_cli_release(
        version: str,
        request: Request,
        user_id: str = Depends(get_current_user_id),
        redis_client=redis_dep,
    ):
        require_admin(redis_client, user_id)
        try:
            body = await request.json()
        except Exception:
            body = {}
        vrt = _normalize_variant(body.get("variant"))
        if not vrt:
            raise HTTPException(status_code=400, detail="body.variant required")
        key = _cli_key(version, vrt)
        if not redis_client.exists(key):
            raise HTTPException(status_code=404, detail="Release not found")
        redis_client.delete(key)
        redis_client.srem(CLI_RELEASES_SET, f"{version}:{vrt}")
        return {"message": "Deleted", "version": version, "variant": vrt}
