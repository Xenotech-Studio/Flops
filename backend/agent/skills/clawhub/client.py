"""
Flops 服务端：ClawHub Registry HTTP 客户端（不依赖 clawhub npm）。

API 路径与官方 CLI 一致。行为对齐 npm clawhub@0.9.0 的 dist/http.js（429/5xx 重试、Retry-After、
指数退避）、dist/discovery.js（well-known 中 apiBase 优先于 registry）。
代理：显式 client proxy 或 trust_env 与 undici 一致。
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar, cast
from urllib.parse import quote, urlencode

import httpx

DEFAULT_CLAWHUB_SITE = "https://clawhub.ai"
DEFAULT_SKILL_ZIP_MAX_BYTES = 50 * 1024 * 1024

# npm clawhub 当前主版本（User-Agent 与注释对齐）
CLAWHUB_NPM_CLI_VERSION = "0.9.0"
# dist/http.js REQUEST_TIMEOUT_MS
CLAWHUB_JSON_TIMEOUT_SEC = 15.0
CLAWHUB_ZIP_TIMEOUT_SEC = 120.0

# dist/http.js p-retry
CLAWHUB_RETRY_COUNT = 2
CLAWHUB_RETRY_BACKOFF_BASE_MS = 300
CLAWHUB_RETRY_BACKOFF_MAX_MS = 5000
CLAWHUB_RETRY_AFTER_JITTER_MS = 250

# registry 基址缓存（秒），减轻 well-known 请求频率
CLAWHUB_REGISTRY_CACHE_TTL_SEC = 86400

_WELL_KNOWN_PATHS = (
    "/.well-known/clawhub.json",
    "/.well-known/clawdhub.json",
)

T = TypeVar("T")


def clawhub_cli_user_agent() -> str:
    return f"clawhub-cli/{CLAWHUB_NPM_CLI_VERSION}"


def create_clawhub_httpx_client(*, proxy: Optional[str] = None) -> httpx.AsyncClient:
    proxy_s = str(proxy).strip() if proxy else ""
    kwargs: Dict[str, Any] = {
        "follow_redirects": True,
        "headers": {"User-Agent": clawhub_cli_user_agent()},
        "timeout": httpx.Timeout(CLAWHUB_ZIP_TIMEOUT_SEC),
    }
    # 意图由显式 proxy 决定：传了就走、没传就直连（clawhub 直连可达）。
    # 一律 trust_env=False，绝不读进程 proxy env（免被 Clash 泄漏污染成"碰运气"）。
    if proxy_s:
        kwargs["proxy"] = proxy_s
    kwargs["trust_env"] = False
    return httpx.AsyncClient(**kwargs)


def normalize_site_for_registry_cache(site: str) -> str:
    s = (site or "").strip().lower().rstrip("/")
    return s if s else DEFAULT_CLAWHUB_SITE.lower().rstrip("/")


def _registry_cache_key(site: str) -> str:
    return f"flops:clawhub:registry_base:{normalize_site_for_registry_cache(site)}"


def _registry_base_from_well_known_json(data: Dict[str, Any]) -> Optional[str]:
    """
    对齐 dist/discovery.js：
    apiBase = "apiBase" in parsed ? parsed.apiBase : parsed.registry
    if (!apiBase) return null
    """
    if "apiBase" in data:
        v = data.get("apiBase")
        if v is not None and str(v).strip():
            return str(v).strip().rstrip("/")
        return None
    v = data.get("registry")
    if v is not None and str(v).strip():
        return str(v).strip().rstrip("/")
    return None


def _parse_int_header(value: Optional[str]) -> Optional[int]:
    if not value or not str(value).strip():
        return None
    try:
        return int(str(value).strip(), 10)
    except ValueError:
        return None


def _parse_retry_after_seconds(value: Optional[str], now_ms: float) -> Optional[int]:
    """对齐 dist/http.js parseRetryAfterSeconds。"""
    if not value:
        return None
    trimmed = str(value).strip()
    if not trimmed:
        return None
    try:
        as_number = float(trimmed)
    except ValueError:
        as_number = float("nan")
    if not math.isnan(as_number) and as_number >= 0:
        as_int = int(as_number)
        if as_int > 31_536_000:
            now_s = int(now_ms / 1000)
            return max(1, math.ceil(as_int - now_s))
        return max(1, math.ceil(as_number))
    try:
        dt = parsedate_to_datetime(trimmed)
        if dt is None:  # pyright: ignore[reportUnnecessaryComparison] —— 运行时防御：旧版 email.utils 对非法输入返回 None 而非抛错
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delay_s = (dt.timestamp() * 1000 - now_ms) / 1000.0
        return max(1, math.ceil(delay_s))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _parse_reset_delay_seconds(
    headers: httpx.Headers, now_ms: float, retry_after_seconds: Optional[int]
) -> Optional[int]:
    if retry_after_seconds is not None:
        return retry_after_seconds
    standardized = _parse_int_header(headers.get("ratelimit-reset"))
    if standardized is not None:
        return max(1, standardized)
    legacy = _parse_int_header(headers.get("x-ratelimit-reset"))
    if legacy is None:
        return None
    now_s = int(now_ms / 1000)
    return max(1, legacy - now_s)


def parse_rate_limit_info(headers: httpx.Headers) -> Dict[str, Any]:
    """对齐 dist/http.js parseRateLimitInfo（用于日志/调试）。"""
    now_ms = time.time() * 1000.0
    limit = _parse_int_header(headers.get("x-ratelimit-limit") or headers.get("ratelimit-limit"))
    remaining = _parse_int_header(headers.get("x-ratelimit-remaining") or headers.get("ratelimit-remaining"))
    retry_after_seconds = _parse_retry_after_seconds(headers.get("retry-after"), now_ms)
    reset_delay_seconds = _parse_reset_delay_seconds(headers, now_ms, retry_after_seconds)
    return {
        "limit": limit,
        "remaining": remaining,
        "retry_after_seconds": retry_after_seconds,
        "reset_delay_seconds": reset_delay_seconds,
    }


def _clawhub_retry_delay_ms_for_http_error(attempt_number: int, exc: httpx.HTTPStatusError) -> int:
    """对齐 dist/http.js getRetryDelayMs（attemptNumber 从 1 起）。"""
    now_ms = time.time() * 1000.0
    headers = exc.response.headers
    retry_after_seconds = _parse_retry_after_seconds(headers.get("retry-after"), now_ms)
    if retry_after_seconds is not None:
        return int(retry_after_seconds * 1000) + random.randint(0, CLAWHUB_RETRY_AFTER_JITTER_MS)
    base_ms = min(
        CLAWHUB_RETRY_BACKOFF_MAX_MS,
        CLAWHUB_RETRY_BACKOFF_BASE_MS * (2 ** (max(1, attempt_number) - 1)),
    )
    return base_ms + random.randint(0, CLAWHUB_RETRY_BACKOFF_BASE_MS)


async def clawhub_run_with_retries(_label: str, fn: Callable[[], Awaitable[T]]) -> T:
    """
    对齐 dist/http.js runWithRetries：默认再试 2 次（共最多 3 次）。
    429 与 5xx 走 HttpStatusError 分支；其它 4xx 立即失败。
    网络类错误按指数退避重试。
    """
    last_exc: Optional[BaseException] = None
    for attempt in range(CLAWHUB_RETRY_COUNT + 1):
        try:
            return await fn()
        except httpx.HTTPStatusError as e:
            last_exc = e
            code = e.response.status_code
            if code != 429 and code < 500:
                raise
            if attempt >= CLAWHUB_RETRY_COUNT:
                raise
            delay_ms = _clawhub_retry_delay_ms_for_http_error(attempt + 1, e)
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)
        except httpx.RequestError as e:
            last_exc = e
            if attempt >= CLAWHUB_RETRY_COUNT:
                raise
            delay_ms = min(
                CLAWHUB_RETRY_BACKOFF_MAX_MS,
                CLAWHUB_RETRY_BACKOFF_BASE_MS * (2**attempt),
            ) + random.randint(0, CLAWHUB_RETRY_BACKOFF_BASE_MS)
            await asyncio.sleep(delay_ms / 1000.0)
    raise last_exc  # pragma: no cover  # pyright: ignore[reportGeneralTypeIssues] —— 循环末次尝试必 raise，此处不可达


async def discover_registry_base(
    client: httpx.AsyncClient,
    site: str = DEFAULT_CLAWHUB_SITE,
    *,
    redis_client: Any = None,
    registry_cache_ttl_sec: int = CLAWHUB_REGISTRY_CACHE_TTL_SEC,
) -> str:
    """
    探测 registry API 根 URL。可选 redis_client 缓存结果（与 CLI 写全局配置类似，减轻 well-known 压力）。
    """
    if redis_client is not None:
        try:
            raw = redis_client.get(_registry_cache_key(site))
            if raw:
                s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                s = s.strip().rstrip("/")
                if s.startswith("http://") or s.startswith("https://"):
                    return s
        except Exception:
            pass

    base = site.rstrip("/")
    last_err: Optional[BaseException] = None
    resolved: Optional[str] = None

    for path in _WELL_KNOWN_PATHS:
        well_known_url = f"{base}{path}"

        async def _fetch_well_known(u: str = well_known_url) -> httpx.Response:
            r = await client.get(
                u,
                headers={"Accept": "application/json"},
                timeout=CLAWHUB_JSON_TIMEOUT_SEC,
            )
            if r.status_code == 429 or r.status_code >= 500:
                r.raise_for_status()
            return r

        try:
            r = await clawhub_run_with_retries(f"clawhub_well_known{path}", _fetch_well_known)
            if not r.is_success:
                continue
            data = r.json()
            if not isinstance(data, dict):
                continue
            reg = _registry_base_from_well_known_json(cast(Dict[str, Any], data))
            if not reg:
                continue
            resolved = str(reg).rstrip("/")
            break
        except BaseException as e:
            last_err = e
            continue

    if resolved is None:
        if last_err is not None:
            raise last_err
        raise RuntimeError("ClawHub registry discovery failed (no well-known response)")

    if redis_client is not None:
        try:
            redis_client.set(_registry_cache_key(site), resolved, ex=int(registry_cache_ttl_sec))
        except Exception:
            pass
    return resolved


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

    async def _op() -> Dict[str, Any]:
        r = await client.get(url, headers=_headers(token), timeout=CLAWHUB_JSON_TIMEOUT_SEC)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("ClawHub skill response is not a JSON object")
        return cast(Dict[str, Any], data)

    return await clawhub_run_with_retries("clawhub_skill_meta", _op)


async def fetch_skill_version_metadata(
    client: httpx.AsyncClient,
    registry: str,
    slug: str,
    version: str,
    *,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    对齐 dist/cli/commands/skills.js：显式 version 时再 GET .../skills/{slug}/versions/{version}。
    """
    reg = registry.rstrip("/")
    enc_slug = quote(slug, safe="")
    enc_ver = quote(version, safe="")
    url = f"{reg}/api/v1/skills/{enc_slug}/versions/{enc_ver}"

    async def _op() -> Dict[str, Any]:
        r = await client.get(url, headers=_headers(token), timeout=CLAWHUB_JSON_TIMEOUT_SEC)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("ClawHub skill version response is not a JSON object")
        return cast(Dict[str, Any], data)

    return await clawhub_run_with_retries("clawhub_skill_version", _op)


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
    zip_headers: Dict[str, str] = {}
    if token and str(token).strip():
        zip_headers["Authorization"] = f"Bearer {str(token).strip()}"

    async def _op() -> bytes:
        async with client.stream(
            "GET",
            url,
            headers=zip_headers,
            timeout=httpx.Timeout(CLAWHUB_ZIP_TIMEOUT_SEC),
        ) as r:
            if r.status_code == 429 or r.status_code >= 500:
                r.raise_for_status()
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

    return await clawhub_run_with_retries("clawhub_download_zip", _op)


def moderation_blocked(skill: Dict[str, Any]) -> Optional[str]:
    mod_any = skill.get("moderation")
    if not isinstance(mod_any, dict):
        return None
    mod = cast(Dict[str, Any], mod_any)
    if mod.get("isMalwareBlocked"):
        return "ClawHub reports this skill is blocked as malware; installation refused."
    return None


def resolve_version(skill: Dict[str, Any], version_override: Optional[str]) -> str:
    if version_override and str(version_override).strip():
        return str(version_override).strip()
    latest_any = skill.get("latestVersion")
    if isinstance(latest_any, dict):
        latest = cast(Dict[str, Any], latest_any)
        v = latest.get("version")
        if v and str(v).strip():
            return str(v).strip()
    raise RuntimeError("Could not resolve skill version (missing latestVersion.version)")


def clawhub_explore_sort_api_param(user_sort: Optional[str]) -> Optional[str]:
    """
    对齐 npm clawhub dist/cli/commands/skills.js resolveExploreSort：
    newest/updated 时不传 sort 查询参数（服务端默认按更新时间）。
    其它值映射为 API 的 sort 参数。
    """
    normalized = str(user_sort or "").strip().lower()
    if not normalized or normalized in ("newest", "updated"):
        return None
    if normalized in ("downloads", "download"):
        return "downloads"
    if normalized in ("rating", "stars", "star"):
        return "stars"
    if normalized in (
        "installs",
        "install",
        "installscurrent",
        "installs-current",
        "current",
    ):
        return "installsCurrent"
    if normalized in ("installsalltime", "installs-all-time"):
        return "installsAllTime"
    if normalized == "trending":
        return "trending"
    raise ValueError(
        'Invalid sort; use newest, downloads, rating, installs, installsAllTime, or trending (or "stars"/"trending" aliases).'
    )


def clamp_explore_limit(limit: int, fallback: int = 25, cap: int = 200) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(n):
        return fallback
    return int(min(max(1, n), cap))


async def search_skills(
    client: httpx.AsyncClient,
    registry: str,
    query: str,
    *,
    limit: int = 25,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """GET /api/v1/search?q=&limit= — 与 clawhub CLI cmdSearch 一致。"""
    reg = registry.rstrip("/")
    q = str(query or "").strip()
    if not q:
        raise ValueError("search query is required")
    lim = clamp_explore_limit(limit, 25, 200)
    qs = urlencode({"q": q, "limit": str(lim)})
    url = f"{reg}/api/v1/search?{qs}"

    async def _op() -> Dict[str, Any]:
        r = await client.get(url, headers=_headers(token), timeout=CLAWHUB_JSON_TIMEOUT_SEC)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("ClawHub search response is not a JSON object")
        return cast(Dict[str, Any], data)

    return await clawhub_run_with_retries("clawhub_search", _op)


async def list_skills_explore(
    client: httpx.AsyncClient,
    registry: str,
    *,
    limit: int = 25,
    sort: str = "trending",
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """GET /api/v1/skills?limit=&sort= — 与 clawhub explore 一致。"""
    reg = registry.rstrip("/")
    lim = clamp_explore_limit(limit, 25, 200)
    api_sort = clawhub_explore_sort_api_param(sort)
    params: Dict[str, Any] = {"limit": str(lim)}
    if api_sort:
        params["sort"] = api_sort
    url = f"{reg}/api/v1/skills"

    async def _op() -> Dict[str, Any]:
        r = await client.get(url, params=params, headers=_headers(token), timeout=CLAWHUB_JSON_TIMEOUT_SEC)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("ClawHub skills list response is not a JSON object")
        return cast(Dict[str, Any], data)

    return await clawhub_run_with_retries("clawhub_skills_list", _op)


async def fetch_skill_versions_page(
    client: httpx.AsyncClient,
    registry: str,
    slug: str,
    *,
    limit: int = 25,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """GET /api/v1/skills/{slug}/versions?limit= — 与 clawhub inspect --versions 一致。"""
    reg = registry.rstrip("/")
    enc = quote(slug, safe="")
    lim = clamp_explore_limit(limit, 25, 200)
    url = f"{reg}/api/v1/skills/{enc}/versions"
    params = {"limit": str(lim)}

    async def _op() -> Dict[str, Any]:
        r = await client.get(url, params=params, headers=_headers(token), timeout=CLAWHUB_JSON_TIMEOUT_SEC)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("ClawHub skill versions response is not a JSON object")
        return cast(Dict[str, Any], data)

    return await clawhub_run_with_retries("clawhub_skill_versions", _op)
