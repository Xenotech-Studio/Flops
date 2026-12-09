"""
Flops 命令行（Headless 压缩包）分发：COS + Redis，流程对齐桌面端发版（上传 → 后台发布 → 用户侧安装指令）。
- 按 variant 维度存储（如 linux-x64），与 build-headless 产物名 flops-headless-{os}-{arch} 一致。
- 在线安装脚本：GET /api/cli/install。
  - 无参数：bash 脚本，按 uname 检测 linux/darwin，仅支持 .tar.gz/.tgz；脚本接 `--beta` 装 beta。
  - `?variant=windows-x64`（无 version）：PowerShell 脚本，运行时查 /api/cli/meta/windows-x64 装最新 stable zip。
    加 `&channel=beta` 改查 /api/cli/meta-beta/windows-x64 装最新 beta（与 bash --beta 同语义）。
    从 /api/cli/info 获取 PowerShell 安装命令，装到 %LOCALAPPDATA%\\flops-cli\\、
    写 flops.bat shim、加用户 PATH。
- 固定版本安装：GET /api/cli/install?version=…&variant=…，**published 与未发布皆可**（版本号+variant 即记录锚点；未发布版即 beta / 过期 beta 候选）。
  variant=windows-x64 时返回 PowerShell；其余 variant 返回 bash。
- Beta 通道：GET /api/cli/meta-beta/{variant}, GET /api/cli/latest-beta/{variant}（无 beta 时 404）。
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse, RedirectResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from subsystems.releasing_system.data import CLI_COS_FOLDER, open_cli_archive
from subsystems.releasing_system.desktop import require_admin

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

_PRIMARY = "https://flops.xenotech.studio"
_RELAY = "https://flops-relay.xenotech.studio"
_TEMPLATES = Path(__file__).resolve().parent / "templates"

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
    return _PRIMARY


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
    """Load CLI release payloads in 1 SMEMBERS + 1 MGET, skipping missing keys."""
    entries: List[Tuple[str, str, str]] = []
    for raw in redis_client.smembers(CLI_RELEASES_SET):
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


def _select_latest_beta_record(
    entries: List[Tuple[str, str, Dict[str, Any]]], variant: str
) -> Optional[Dict[str, Any]]:
    latest_pub_vt: Optional[Tuple[int, ...]] = None
    candidates: List[Tuple[Tuple[int, ...], Dict[str, Any]]] = []
    for ver, vrt, data in entries:
        if vrt != variant:
            continue
        if data.get("closed") is True:
            continue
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


def get_latest_beta_record(
    redis_client: "Optional[SyncRedisLike]", variant: str
) -> Optional[Dict[str, Any]]:
    """返回某 variant 下当前 beta 记录：max(unpublished) where version > max(published)。

    若没有 published 记录，则任何 unpublished 中版本号最大者即为 beta；
    若所有 unpublished 的版本号都 <= max(published)，则返回 None（不存在 beta）。

    closed 记录永远不参与 beta 候选（也不计入 latest_pub_vt）——防止一个被撤回作废的版本，
    在版本号更大的正常记录被清理后，重新"浮上来"被当成 beta 分发出去。
    """
    if not redis_client:
        return None
    entries = _load_cli_release_entries(redis_client, variant_filter=variant)
    return _select_latest_beta_record(entries, variant)


def get_download_url_for_filename(
    redis_client: "Optional[SyncRedisLike]", filename: str
) -> Optional[str]:
    """按文件名解析下载直链。

    ⚠️ CLI 各版本的**文件名是复用的**（如 ``flops-headless-win32-x64.zip`` 每个版本同名），
    所以这里必须挑「版本号最大的已发布且未作废」那条，不能拿到第一个匹配就返回：
    Redis set 的 ``smembers`` 顺序任意，而「首个匹配即返回、命中作废就抛 410」的旧写法
    会让安装/升级随机撞上某个历史版本(实测稳定解析到已作废的 0.1.41 → 全平台安装 410)。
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
            detail=f"CLI release {version} ({variant}) has been closed and is no longer available for download.",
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


def _install_bases(base: str) -> tuple[str, str]:
    if base in (_PRIMARY, _RELAY):
        return _PRIMARY, _RELAY
    return base, ""


def _bash_fetch(base: str) -> str:
    primary, relay = _install_bases(base)
    return (
        f"API_BASE='{_shell_single_quote(primary)}'\n"
        f"RELAY_BASE='{_shell_single_quote(relay)}'\n"
        + (_TEMPLATES / "cli_fetch.sh").read_text(encoding="utf-8")
    )


_PS_TRANSPORT_FAILURE = (
    "function Test-FlopsTransportFailure($ErrorCause) { "
    "$retry = $false; while ($ErrorCause) { "
    "if ($ErrorCause -is [Security.Authentication.AuthenticationException]) { return $false }; "
    "if ($ErrorCause -is [Net.WebException]) { "
    "if ($ErrorCause.Response) { $ErrorCause.Response.Dispose(); return $false }; "
    "$status = $ErrorCause.Status.ToString(); "
    "if ($status -in @('TrustFailure','SecureChannelFailure','ProtocolError')) { return $false }; "
    "if ($status -in @('NameResolutionFailure','ProxyNameResolutionFailure','ConnectFailure','Timeout',"
    "'ReceiveFailure','SendFailure','ConnectionClosed')) { $retry = $true }; "
    "}; if ($ErrorCause -is [Net.Sockets.SocketException] -and $ErrorCause.SocketErrorCode.ToString() -in "
    "@('HostNotFound','NoData','TryAgain','NetworkDown','NetworkUnreachable','HostUnreachable',"
    "'ConnectionRefused','ConnectionReset','ConnectionAborted','TimedOut')) { $retry = $true }; "
    "if ($ErrorCause -is [TimeoutException]) { $retry = $true }; "
    "$ErrorCause = $ErrorCause.InnerException }; return $retry }"
)


def _ps_fetch(base: str) -> str:
    primary, relay = _install_bases(base)
    return (
        f"$ApiBase = '{_ps_single_quote(primary)}'\n"
        f"$RelayBase = '{_ps_single_quote(relay)}'\n"
        + _PS_TRANSPORT_FAILURE + "\n"
        + (_TEMPLATES / "cli_fetch.ps1").read_text(encoding="utf-8")
    )


def _install_bash_script(api_base: str) -> str:
    tpl = (_TEMPLATES / "cli_install.sh").read_text(encoding="utf-8")
    return tpl.replace("%%FETCH%%", _bash_fetch(api_base))


def _bash_bootstrap(base: str, path: str, beta: bool = False) -> str:
    primary, relay = _install_bases(base)
    flags = "-q -fLsS --proto =https --proto-redir =https --connect-timeout 5 --max-time 30"
    fetch = f'curl {flags} -o "$f"'
    program = (
        r'f=$(mktemp) && trap "rm -f -- \"\$f\"" EXIT && { '
        + fetch + ' "$1" || { case $? in 5|6|7|18|28|52|55|56) '
        + '[ -n "$2" ] && echo "Flops: trying relay" >&2 && ' + fetch + ' "$2"'
        + ' ;; *) false ;; esac; }; } && test -s "$f" && shift 2 && bash "$f" "$@"'
    )
    primary_url = _shell_single_quote(primary + path)
    relay_url = _shell_single_quote(relay + path) if relay else ""
    args = " --beta" if beta else ""
    return f"bash -c '{program}' -- '{primary_url}' '{relay_url}'{args}"


def _ps_bootstrap(base: str, path: str) -> str:
    primary, relay = _install_bases(base)
    urls = ", ".join(f"'{_ps_single_quote(origin + path)}'" for origin in (primary, relay) if origin)
    return (
        "& { $ErrorActionPreference = 'Stop'; " + _PS_TRANSPORT_FAILURE + "; $urls = @(" + urls + "); "
        "for ($i = 0; $i -lt $urls.Count; $i++) { try { "
        "$u = [Uri]$urls[$i]; if ($u.Scheme -ne 'https') { throw 'Flops requires HTTPS' }; "
        "$q = [Net.WebRequest]::CreateHttp($u); $q.AllowAutoRedirect = $false; "
        "$q.Timeout = 15000; $q.ReadWriteTimeout = 15000; $r = $q.GetResponse(); "
        "try { if ([int]$r.StatusCode -ne 200) { throw 'Unexpected installer status' }; "
        "$m = [IO.MemoryStream]::new(); try { try { $r.GetResponseStream().CopyTo($m) } catch { "
        "throw [Net.WebException]::new('Installer download interrupted', $_.Exception, "
        "[Net.WebExceptionStatus]::ReceiveFailure, $null) }; "
        "if ($r.ContentLength -ge 0 -and $m.Length -ne $r.ContentLength) "
        "{ throw [Net.WebException]::new('Incomplete installer', [Net.WebExceptionStatus]::ReceiveFailure) }; "
        "$s = [Text.Encoding]::UTF8.GetString($m.ToArray()) } finally { $m.Dispose() } "
        "} finally { $r.Dispose() }; break "
        "} catch { if ($i + 1 -ge $urls.Count -or -not (Test-FlopsTransportFailure $_.Exception)) { throw }; "
        "Write-Warning 'Flops: trying relay' } }; "
        "if (-not $s.Trim()) { throw 'Empty Flops installer' }; "
        "& ([ScriptBlock]::Create($s)) }"
    )


def _install_bash_archive_common() -> str:
    path = Path(__file__).resolve().parent / "templates" / "cli_install.sh"
    template = path.read_text(encoding="utf-8")
    return template.split("# BEGIN ARCHIVE INSTALL\n", 1)[1].split("# END ARCHIVE INSTALL", 1)[0]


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
    dl_url = (
        f"{api_base.rstrip('/')}/api/cli/download/"
        f"{quote(version, safe='')}/{quote(variant, safe='')}/{quote(fn, safe='')}"
    )
    sq_ver = _shell_single_quote(version)
    sq_vrt = _shell_single_quote(variant)
    sq_path = _shell_single_quote(dl_url.removeprefix(api_base.rstrip("/")))
    if ext not in ("tar.gz", "tgz"):
        message = f"Flops CLI {version} ({variant}): archive is {ext or 'unknown'} — download manually:"
        return (
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' '{_shell_single_quote(message)}' '{_shell_single_quote(dl_url)}' >&2\n"
            "exit 1\n"
        )
    return f"""#!/usr/bin/env bash
set -e
{_bash_fetch(api_base)}
VERSION='{sq_ver}'
VARIANT='{sq_vrt}'
DOWNLOAD_PATH='{sq_path}'
echo "Flops CLI installer (pinned $VERSION / $VARIANT)"
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
fetch_install "$DOWNLOAD_PATH" "$TMP" 900
DEST_PARENT="$HOME/.local/share/flops-cli/versions"
mkdir -p "$DEST_PARENT"
{_install_bash_archive_common()}
mkdir -p "$HOME/.local/bin"
ln -sf "$INST_ROOT/bin/flops" "$HOME/.local/bin/flops"
echo "Installed Flops CLI to $INST_ROOT"
echo "Symlink: $HOME/.local/bin/flops"
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo 'Tip: add  export PATH="$HOME/.local/bin:$PATH"  to your shell rc.'
fi
"""


def _ps_single_quote(s: str) -> str:
    """Escape for use inside PowerShell single-quoted string (caller adds outer quotes)."""
    return str(s or "").replace("'", "''")


# Download and unpack into a fresh version directory before updating the shim.
_PS_INSTALL_COMMON = r"""
if ($Version -notmatch '^[a-zA-Z0-9._-]+$' -or $Version -in @('.', '..')) {
  throw 'Invalid release version'
}
$InstallRoot = Join-Path $env:LOCALAPPDATA 'flops-cli'
$VersionDir = Join-Path (Join-Path $InstallRoot 'versions') ($Version + '.' + [Guid]::NewGuid().ToString('N'))
$BinDir = Join-Path $InstallRoot 'bin'
$Tmp = [System.IO.Path]::Combine($env:TEMP, [System.IO.Path]::GetRandomFileName() + '.zip')
try {
  Get-FlopsFile $DownloadPath $Tmp 900
  New-Item -ItemType Directory -Force -Path $VersionDir | Out-Null
  Expand-Archive -LiteralPath $Tmp -DestinationPath $VersionDir -Force
} finally {
  if (Test-Path $Tmp) { Remove-Item -Force $Tmp -ErrorAction SilentlyContinue }
}
$Bundle = Get-ChildItem -Directory $VersionDir | Select-Object -First 1
if (-not $Bundle) { throw "Extraction produced no top-level directory in $VersionDir" }
$CliExe = Join-Path $Bundle.FullName 'bin\flops-cli\flops-cli.exe'
if (-not (Test-Path $CliExe)) { throw "flops-cli.exe not found at $CliExe" }
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$FlopsBat = Join-Path $BinDir 'flops.bat'
$BatContent = '@"' + $CliExe + '" %*'
[System.IO.File]::WriteAllText($FlopsBat, $BatContent, [System.Text.Encoding]::Default)
$UserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($null -eq $UserPath) { $UserPath = '' }
$BinNorm = $BinDir.TrimEnd('\').ToLower()
$Has = $false
foreach ($p in $UserPath.Split(';')) {
  if ($p -and $p.TrimEnd('\').ToLower() -eq $BinNorm) { $Has = $true; break }
}
if (-not $Has) {
  if ($UserPath -and -not $UserPath.EndsWith(';')) {
    $NewPath = $UserPath + ';' + $BinDir
  } else {
    $NewPath = $UserPath + $BinDir
  }
  [Environment]::SetEnvironmentVariable('Path', $NewPath, 'User')
  Write-Host "Added to user PATH: $BinDir"
} else {
  Write-Host "PATH already contains $BinDir"
}
# 当前会话立即生效（仅对跑安装脚本的这个进程有效；powershell -c 套一层时对用户外壳无效）
$CurNorm = ($env:Path -split ';' | ForEach-Object { $_.TrimEnd('\').ToLower() })
if ($CurNorm -notcontains $BinNorm) {
  $env:Path = $env:Path + ';' + $BinDir
}
Write-Host "本会话已可直接使用 flops。"
Write-Host "若是通过 powershell -c 执行本脚本，请在本机外壳手动执行: `$env:Path += ';$BinDir' 或开新终端。"
# 广播 WM_SETTINGCHANGE，让新开终端（及已订阅的进程）刷新用户 PATH，免注销
try {
  if (-not ('Win32.NativeMethods' -as [type])) {
    Add-Type -Namespace Win32 -Name NativeMethods -MemberDefinition @'
[DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
public static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam, uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);
'@
  }
  $result = [UIntPtr]::Zero
  [Win32.NativeMethods]::SendMessageTimeout([IntPtr]0xffff, 0x1A, [UIntPtr]::Zero, "Environment", 2, 5000, [ref]$result) | Out-Null
  Write-Host "已广播环境变量变更；新开的终端即可使用 flops。"
} catch {
  Write-Host "环境变更广播失败（不影响安装）: $($_.Exception.Message)"
}
Write-Host "Installed Flops CLI $Version to $($Bundle.FullName)"
Write-Host "Shim: $FlopsBat"
Write-Host "Run: flops --help"
Write-Host "若新终端仍找不到 flops，可复制执行:"
Write-Host "  `$env:Path += ';$BinDir'"
"""


def _install_powershell_latest(api_base: str, variant: str, channel: str = "stable") -> str:
    """variant 最新版本的 PS 安装脚本。channel=stable 查 /api/cli/meta/{variant}；
    channel=beta 查 /api/cli/meta-beta/{variant}（无 beta 时脚本端 throw,与 bash --beta 同语义）。"""
    base = api_base.rstrip("/")
    sq_vrt = _ps_single_quote(variant)
    is_beta = channel.lower() == "beta"
    meta_endpoint = "meta-beta" if is_beta else "meta"
    label = "latest beta" if is_beta else "latest stable"
    head = (
        "$ErrorActionPreference = 'Stop'\n"
        + _ps_fetch(base)
        + f"$Variant = '{sq_vrt}'\n"
        + f'Write-Host "Flops CLI installer (Windows / $Variant, {label})"\n'
        + "$MetaFile = [IO.Path]::GetTempFileName()\n"
        + "try {\n"
        + f'  Get-FlopsFile "/api/cli/{meta_endpoint}/$Variant" $MetaFile 30\n'
        + "  $Meta = Get-Content -LiteralPath $MetaFile -Raw -Encoding UTF8 | ConvertFrom-Json\n"
        + "} finally { Remove-Item -LiteralPath $MetaFile -Force }\n"
        "$Version = [string]$Meta.version\n"
        "$ArchiveExt = [string]$Meta.archive_ext\n"
        "$Filename = [string]$Meta.filename\n"
        "if ($ArchiveExt -ne 'zip') { throw \"$Variant 最新包 archive_ext=$ArchiveExt（仅支持 zip）。\" }\n"
        # 走「版本 + 平台 + 文件名」精确路由：CLI 各版本文件名复用，只按文件名解析会串版本。
        "$DownloadPath = \"/api/cli/download/\" + [Uri]::EscapeDataString($Version) + \"/\" + [Uri]::EscapeDataString($Variant) + \"/\" + [Uri]::EscapeDataString($Filename)\n"
    )
    return head + _PS_INSTALL_COMMON


def _install_powershell_pinned(
    api_base: str,
    version: str,
    variant: str,
    filename: str,
    archive_ext: str,
) -> str:
    """指定版本的 PS 安装脚本（windows-x64 / zip）。非 zip 时返回 throw 兜底。"""
    ext = (archive_ext or "").strip().lower()
    fn = (filename or "").strip()
    base = api_base.rstrip("/")
    if not fn or ext != "zip":
        sq_msg = _ps_single_quote(
            f"Flops CLI {version} ({variant}): archive_ext={ext or 'unknown'} — windows-x64 仅支持 zip。"
        )
        return (
            "$ErrorActionPreference = 'Stop'\n"
            f"throw '{sq_msg}'\n"
        )
    sq_ver = _ps_single_quote(version)
    sq_vrt = _ps_single_quote(variant)
    sq_fn = _ps_single_quote(fn)
    dl_url = f"{base}/api/cli/download/{quote(version, safe='')}/{quote(variant, safe='')}/{quote(fn, safe='')}"
    sq_url = _ps_single_quote(dl_url.removeprefix(base))
    head = (
        "$ErrorActionPreference = 'Stop'\n"
        + _ps_fetch(base)
        + f"$Version = '{sq_ver}'\n"
        f"$Variant = '{sq_vrt}'\n"
        f"$DownloadPath = '{sq_url}'\n"
        f"$Filename = '{sq_fn}'\n"
        "Write-Host \"Flops CLI installer (Windows / $Variant, pinned $Version)\"\n"
    )
    return head + _PS_INSTALL_COMMON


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
                f"CLI release {ver} ({vrt}) is closed and cannot be overwritten. "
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
    # ⚠️ COS 对象键必须带版本号：CLI 各版本上传同名文件（flops-headless-win32-x64.zip），
    # 无版本的键会互相覆盖 → 「固定版本安装」拿到的是最新上传的字节，历史版本不可复现。
    # （实测教训：0.1.46 发布后按 0.1.44 安装，装到的其实是 0.1.46 的字节。）
    # 注意版本段只能放进 folder_name——_resolve_cos_key 会对 object_name 取 basename，
    # 放在 cos_filename 里会被切掉。
    versioned_folder = f"{CLI_COS_FOLDER}/{ver}"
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
    redis_client.sadd(CLI_RELEASES_SET, f"{ver}:{vrt}")
    return {
        "message": "Uploaded",
        **{k: data[k] for k in ("version", "variant", "cos_url", "published", "filename", "archive_ext")},
    }


def register_cli_release_routes(
    app: FastAPI,
    get_current_user_id: Callable[..., str],
    file_to_url_fn: Callable[..., Any],
) -> None:
    redis_dep = Depends(_get_redis_user)

    def _build_cli_info(redis_client: "SyncRedisLike", base: str) -> Dict[str, Any]:
        all_entries = _load_cli_release_entries(redis_client)
        published_rows: List[Dict[str, Any]] = []
        for version, variant, data in all_entries:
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
        path = "/api/cli/install"
        install_one_liner = _bash_bootstrap(base, path)
        install_one_liner_beta = _bash_bootstrap(base, path, beta=True)
        install_pwsh_one_liner = _ps_bootstrap(base, path + "?variant=windows-x64")
        install_pwsh_one_liner_beta = _ps_bootstrap(base, path + "?variant=windows-x64&channel=beta")
        # 探测是否存在任意 variant 的 beta，决定是否对外暴露 bash Beta 一行命令；
        # PS Beta 单独按 windows-x64 是否有 beta 精确探测,避免 Windows 用户点了按钮才发现 throw。
        has_any_beta = any(
            _select_latest_beta_record(all_entries, vrt_name) is not None
            for vrt_name in CLI_VARIANTS
        )
        has_windows_beta = _select_latest_beta_record(all_entries, "windows-x64") is not None
        return {
            "api_base": base,
            "install_shell_one_liner": install_one_liner,
            "install_shell_one_liner_beta": install_one_liner_beta if has_any_beta else "",
            "install_pwsh_one_liner": install_pwsh_one_liner,
            "install_pwsh_one_liner_beta": install_pwsh_one_liner_beta if has_windows_beta else "",
            "has_beta": has_any_beta,
            "published": published_rows,
            "note": "linux/darwin 走 bash + .tar.gz/.tgz；windows-x64 走 PowerShell + .zip。",
        }

    @app.get("/api/cli/info")
    async def cli_info(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request, redis_client: "SyncRedisLike" = redis_dep
    ) -> Dict[str, Any]:
        """登录用户可读的安装说明（也允许匿名读，便于分享链接）。"""
        base = _public_api_base(request)
        return await asyncio.to_thread(_build_cli_info, redis_client, base)

    @app.get("/api/cli/install")
    async def cli_install_script(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request,
        version: Optional[str] = None,
        variant: Optional[str] = None,
        channel: Optional[str] = None,
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> PlainTextResponse:
        """安装脚本（匿名可访问）。Linux/macOS 走 bash；windows-x64 走 PowerShell。

        无参数：bash，按 uname 拉最新 stable（脚本内可加 `--beta`）。
        `?variant=windows-x64`（无 version）：PS 装最新 stable;
            加 `&channel=beta` 装最新 beta（查 /api/cli/meta-beta/windows-x64）。
        带 version + variant：装该条具体记录（channel 忽略——版本号+variant 即锚点）;
            variant=windows-x64 返回 PS，其余返回 bash。
        """
        base = _public_api_base(request)
        v_raw = (version or "").strip()
        vrt_in = (variant or "").strip()
        ch_in = (channel or "").strip().lower()
        if ch_in and ch_in not in ("stable", "beta"):
            raise HTTPException(status_code=400, detail="channel must be 'stable' or 'beta'")
        if v_raw or vrt_in:
            if vrt_in and not v_raw:
                # 仅 windows-x64 支持「变体级 latest」。其余 variant 维持旧契约要求 version+variant 同时给。
                vrt = _normalize_variant(vrt_in)
                if not vrt:
                    raise HTTPException(status_code=400, detail="invalid variant")
                if vrt != "windows-x64":
                    raise HTTPException(
                        status_code=400,
                        detail="Pinned install requires both query parameters: version and variant.",
                    )
                body = _install_powershell_latest(base, vrt, channel=(ch_in or "stable"))
                return PlainTextResponse(body, media_type="text/plain; charset=utf-8")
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
                    detail=f"CLI release {v_raw} ({vrt}) has been closed and is no longer available for install.",
                )
            if vrt == "windows-x64":
                body = _install_powershell_pinned(
                    base,
                    v_raw,
                    vrt,
                    str(data.get("filename") or ""),
                    str(data.get("archive_ext") or ""),
                )
                return PlainTextResponse(body, media_type="text/plain; charset=utf-8")
            body = await asyncio.to_thread(
                _install_bash_script_pinned,
                base,
                v_raw,
                vrt,
                str(data.get("filename") or ""),
                str(data.get("archive_ext") or ""),
            )
            return PlainTextResponse(body, media_type="text/x-shellscript; charset=utf-8")
        body = await asyncio.to_thread(_install_bash_script, base)
        return PlainTextResponse(body, media_type="text/x-shellscript; charset=utf-8")

    @app.get("/api/cli/meta/{variant}")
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

    @app.get("/api/cli/latest/{variant}")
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

    @app.get("/api/cli/meta-beta/{variant}")
    async def cli_meta_beta(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        variant: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> Dict[str, Any]:
        """当前 variant 的 beta 元数据：max(unpublished) where version > max(published)；无 beta 则 404。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = await asyncio.to_thread(get_latest_beta_record, redis_client, vrt)
        if not data:
            raise HTTPException(status_code=404, detail="No beta CLI release for this variant")
        return {
            "version": data.get("version"),
            "variant": vrt,
            "archive_ext": data.get("archive_ext"),
            "filename": data.get("filename"),
        }

    @app.get("/api/cli/latest-beta/{variant}")
    async def cli_latest_beta_redirect(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        variant: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """302 到 COS 上 beta 包；无 beta 则 404。"""
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        data = await asyncio.to_thread(get_latest_beta_record, redis_client, vrt)
        if not data or not data.get("cos_url"):
            raise HTTPException(status_code=404, detail="No beta CLI release for this variant")
        return RedirectResponse(url=data["cos_url"], status_code=302)

    @app.get("/api/cli/download/{version}/{variant}/{filename}")
    async def cli_download_pinned_redirect(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        request: Request, version: str, variant: str, filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> Response:
        """按「版本 + 平台 + 文件名」精确定位并 302 到 COS。

        CLI 各版本文件名复用（如 flops-headless-win32-x64.zip），只按文件名解析会串版本
        ——固定版本安装（``?version=``）必须走这条，才能装到用户点名的那一版。
        """
        vrt = _normalize_variant(variant)
        if not vrt:
            raise HTTPException(status_code=400, detail="invalid variant")
        if ".." in filename or "/" in filename or not filename.strip():
            raise HTTPException(status_code=400, detail="invalid filename")
        key = _cli_key(version, vrt)
        data = await asyncio.to_thread(_get_cli_record, redis_client, key)
        if data is None:
            raise HTTPException(status_code=404, detail="Not found")
        if (data.get("filename") or "").strip() != filename.strip():
            raise HTTPException(status_code=404, detail="Not found")
        if data.get("closed") is True:
            raise HTTPException(
                status_code=410,
                detail=f"CLI release {version} ({vrt}) has been closed and is no longer available for download.",
            )
        url = data.get("cos_url")
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        # The existing COS redirect also serves resumable/range downloads.
        # The installer relay fetch uses an ordinary complete GET.
        if (
            "range" not in request.headers
            and request.scope.get("server") is None
            and request.url.hostname == urlsplit(_RELAY).hostname
        ):
            try:
                size, chunks, close = await asyncio.to_thread(open_cli_archive, url, version, filename)
            except OSError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return StreamingResponse(
                chunks, media_type="application/octet-stream",
                headers={"Content-Length": str(size), "X-Accel-Buffering": "no"},
                background=BackgroundTask(close),
            )
        return RedirectResponse(url=url, status_code=302)

    @app.get("/api/cli/download/{filename}")
    async def cli_download_redirect(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        filename: str, redis_client: "SyncRedisLike" = redis_dep
    ) -> RedirectResponse:
        """按文件名重定向到 COS（与桌面端下载类似）。"""
        url = await asyncio.to_thread(get_download_url_for_filename, redis_client, filename)
        if not url:
            raise HTTPException(status_code=404, detail="Not found")
        return RedirectResponse(url=url, status_code=302)

    @app.post("/api/admin/cli-releases/upload")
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

    @app.get("/api/admin/cli-releases")
    async def list_cli_admin(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
        redis_client: "SyncRedisLike" = redis_dep,
    ) -> List[Dict[str, Any]]:
        require_admin(redis_client, user_id)
        return list_cli_releases(redis_client)

    @app.patch("/api/admin/cli-releases/{version}")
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
                    f"Cannot set published=true and closed=true at the same time for CLI release "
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

    @app.delete("/api/admin/cli-releases/{version}")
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
        redis_client.srem(CLI_RELEASES_SET, f"{version}:{vrt}")
        return {"message": "Deleted", "version": version, "variant": vrt}
