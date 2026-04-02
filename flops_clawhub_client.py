"""
Flops 服务端：ClawHub Registry HTTP 客户端（不依赖 clawhub npm）。

API 路径与官方 CLI 一致，见 openclaw/clawhub docs/cli.md。
请求头、重定向、well-known 探测顺序、JSON 超时等与 npm 包 clawhub 的 dist/http.js、dist/discovery.js 对齐；
代理：调用方传入与 tools.proxy_config.get_proxy_url() 一致的 URL（显式 client proxy），无配置时 trust_env=True 以尊重 HTTPS_PROXY 等。
"""

from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import quote, urlencode

import httpx

DEFAULT_CLAWHUB_SITE = "https://clawhub.ai"
DEFAULT_SKILL_ZIP_MAX_BYTES = 50 * 1024 * 1024

# npm clawhub 当前主版本（仅用于 User-Agent 与注释对齐；升级 CLI 行为时可一并 bump）
CLAWHUB_NPM_CLI_VERSION = "0.9.0"
# dist/http.js REQUEST_TIMEOUT_MS
CLAWHUB_JSON_TIMEOUT_SEC = 15.0
# zip 可能较大；npm 默认 JSON 超时 15s，大包下载我们保留更长以免中断
CLAWHUB_ZIP_TIMEOUT_SEC = 120.0

_WELL_KNOWN_PATHS = (
    "/.well-known/clawhub.json",
    "/.well-known/clawdhub.json",
)


def clawhub_cli_user_agent() -> str:
    """贴近官方 CLI 身份；npm 包内 fetch 未显式设 UA，此处用 clawhub-cli 前缀便于观测。"""
    return f"clawhub-cli/{CLAWHUB_NPM_CLI_VERSION}"


def create_clawhub_httpx_client(*, proxy: Optional[str] = None) -> httpx.AsyncClient:
    """
    与 npm clawhub 一致：默认跟随重定向；显式 proxy 时仅用该代理（trust_env=False）；
    无显式 proxy 时 trust_env=True，与 undici EnvHttpProxyAgent 读环境变量行为一致。
    """
    proxy_s = str(proxy).strip() if proxy else ""
    kwargs: Dict[str, Any] = {
        "follow_redirects": True,
        "headers": {"User-Agent": clawhub_cli_user_agent()},
        "timeout": httpx.Timeout(CLAWHUB_ZIP_TIMEOUT_SEC),
    }
    if proxy_s:
        kwargs["proxy"] = proxy_s
        kwargs["trust_env"] = False
    else:
        kwargs["trust_env"] = True
    return httpx.AsyncClient(**kwargs)


async def discover_registry_base(
    client: httpx.AsyncClient,
    site: str = DEFAULT_CLAWHUB_SITE,
) -> str:
    base = site.rstrip("/")
    last_err: Optional[BaseException] = None
    for path in _WELL_KNOWN_PATHS:
        url = f"{base}{path}"
        try:
            r = await client.get(
                url,
                headers={"Accept": "application/json"},
                timeout=CLAWHUB_JSON_TIMEOUT_SEC,
            )
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, dict):
                return base
            reg = data.get("registry") or data.get("apiBase") or base
            return str(reg).rstrip("/")
        except BaseException as e:
            last_err = e
            continue
    if last_err is not None:
        raise last_err
    raise RuntimeError("ClawHub registry discovery failed (no well-known response)")


def _headers(token: Optional[str]) -> Dict[str, str]:
    h: Dict[str, str] = {"Accept": "application/json"}
    if token and str(token).strip():
        h["Authorization"] = f"Bearer {str(token).strip()}"
    return h


async def fetch_skill_metadata(
    client: httpx.AsyncClient,
    registry: str,
    slug: str,
    *,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    reg = registry.rstrip("/")
    path = quote(slug, safe="")
    url = f"{reg}/api/v1/skills/{path}"
    r = await client.get(
        url,
        headers=_headers(token),
        timeout=CLAWHUB_JSON_TIMEOUT_SEC,
    )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict):
        raise RuntimeError("ClawHub skill response is not a JSON object")
    return data


async def download_skill_zip(
    client: httpx.AsyncClient,
    registry: str,
    slug: str,
    version: str,
    *,
    token: Optional[str] = None,
    max_bytes: int = DEFAULT_SKILL_ZIP_MAX_BYTES,
) -> bytes:
    reg = registry.rstrip("/")
    qs = urlencode({"slug": slug, "version": version})
    url = f"{reg}/api/v1/download?{qs}"
    headers: Dict[str, str] = {}
    if token and str(token).strip():
        headers["Authorization"] = f"Bearer {str(token).strip()}"
    async with client.stream(
        "GET",
        url,
        headers=headers,
        timeout=httpx.Timeout(CLAWHUB_ZIP_TIMEOUT_SEC),
    ) as r:
        r.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        async for part in r.aiter_bytes():
            if not part:
                continue
            total += len(part)
            if total > max_bytes:
                raise RuntimeError(
                    f"Skill zip exceeds max size ({max_bytes} bytes). Refusing to buffer further."
                )
            chunks.append(part)
    return b"".join(chunks)


def moderation_blocked(skill: Dict[str, Any]) -> Optional[str]:
    mod = skill.get("moderation")
    if not isinstance(mod, dict):
        return None
    if mod.get("isMalwareBlocked"):
        return "ClawHub reports this skill is blocked as malware; installation refused."
    return None


def resolve_version(skill: Dict[str, Any], version_override: Optional[str]) -> str:
    if version_override and str(version_override).strip():
        return str(version_override).strip()
    latest = skill.get("latestVersion")
    if isinstance(latest, dict):
        v = latest.get("version")
        if v and str(v).strip():
            return str(v).strip()
    raise RuntimeError("Could not resolve skill version (missing latestVersion.version)")
