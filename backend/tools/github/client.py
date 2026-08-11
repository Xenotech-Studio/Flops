"""GitHub REST API 直连客户端（httpx）。

铁律：
- ``trust_env=False`` —— 绝不读 ambient ``os.environ`` 代理（防进程内 Clash 污染，见
  项目 sibling-integrations 铁律）。
- 代理**显式声明**：默认直连（实测 api.github.com 直连 200 且比走 Clash 快）；可用
  ``config.GITHUB_API_PROXY`` 覆盖（None/"" = 直连，否则显式 proxy URL）。
- token 只经 ``RedactedToken.reveal()`` 落进 Authorization 头，绝不进日志。
- 速率限制（403 + X-RateLimit-Remaining:0 / 429）→ 结构化友好错误，不抛裸异常。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

from .redact import RedactedToken, install_redaction_filter, redact_secrets

logger = logging.getLogger("tools.github")
install_redaction_filter()

GITHUB_API_BASE = "https://api.github.com"
_API_VERSION = "2022-11-28"
_TIMEOUT = 20.0


def _proxy() -> Optional[str]:
    """GitHub API 出站代理：默认直连；config.GITHUB_API_PROXY 显式覆盖。"""
    try:
        import config as _config

        raw = getattr(_config, "GITHUB_API_PROXY", None)
    except Exception:
        raw = None
    if raw is None:
        return None
    s = str(raw).strip()
    return s or None


def _headers(token: RedactedToken) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token.reveal()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": _API_VERSION,
        "User-Agent": "Flops-Agent",
    }


def _rate_limited(resp: httpx.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
        return True
    return False


async def github_request(
    token: RedactedToken,
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """发一次 GitHub API 请求，返回统一结构：

    成功 → ``{"ok": True, "status": int, "data": <json>}``
    失败 → ``{"ok": False, "status": int, "error": str}``（含速率限制 / 鉴权失败等）

    ``path`` 以 ``/`` 开头的相对路径（如 ``/repos/{owner}/{repo}``）或完整 URL。
    """
    if not isinstance(token, RedactedToken) or not token:
        return {"ok": False, "status": 0, "error": "未配置 GitHub token"}
    url = path if path.startswith("http") else f"{GITHUB_API_BASE}{path}"
    try:
        async with httpx.AsyncClient(trust_env=False, proxy=_proxy()) as client:
            resp = await client.request(
                method.upper(),
                url,
                params=params,
                json=json_body,
                headers=_headers(token),
                timeout=_TIMEOUT,
            )
    except httpx.HTTPError as e:
        logger.warning("GitHub 请求失败 %s %s: %s", method, redact_secrets(path), redact_secrets(e))
        return {"ok": False, "status": 0, "error": f"网络错误：{redact_secrets(e)}"}

    if _rate_limited(resp):
        reset = resp.headers.get("X-RateLimit-Reset")
        return {
            "ok": False,
            "status": resp.status_code,
            "error": "GitHub API 触发速率限制，请稍后再试。",
            "rate_limit_reset": reset,
        }
    if resp.status_code == 401:
        return {"ok": False, "status": 401, "error": "GitHub token 无效或已过期，请在设置里重新配置。"}
    if resp.status_code == 404:
        return {"ok": False, "status": 404, "error": "目标不存在或 token 无权访问（404）。"}

    try:
        data = resp.json() if resp.content else None
    except ValueError:
        data = None

    if resp.status_code >= 400:
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or "")
        return {
            "ok": False,
            "status": resp.status_code,
            "error": redact_secrets(msg or f"GitHub API 返回 {resp.status_code}"),
        }
    return {"ok": True, "status": resp.status_code, "data": data}


async def verify_token(token: RedactedToken) -> Dict[str, Any]:
    """校验 token：调 GET /user，返回 ``{ok, login, scopes, error}``。

    scopes 从响应头 ``X-OAuth-Scopes`` 读（classic PAT 有；fine-grained PAT 该头为空，
    属正常）。用于设置页配置校验与 status 回填。
    """
    if not isinstance(token, RedactedToken) or not token:
        return {"ok": False, "error": "空 token"}
    try:
        async with httpx.AsyncClient(trust_env=False, proxy=_proxy()) as client:
            resp = await client.get(f"{GITHUB_API_BASE}/user", headers=_headers(token), timeout=_TIMEOUT)
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"网络错误：{redact_secrets(e)}"}
    if resp.status_code == 401:
        return {"ok": False, "error": "token 无效或已过期"}
    if resp.status_code >= 400:
        return {"ok": False, "error": f"GitHub 返回 {resp.status_code}"}
    try:
        data = resp.json()
    except ValueError:
        data = {}
    raw_scopes = resp.headers.get("X-OAuth-Scopes", "")
    scopes = [s.strip() for s in raw_scopes.split(",") if s.strip()]
    return {"ok": True, "login": (data or {}).get("login"), "scopes": scopes}


_REFRESH_SKEW = 60  # 提前 60s 视为过期，留刷新余量


async def ensure_valid_token(user_id: str) -> Dict[str, Any]:
    """取该用户当前**有效**的 access token；OAuth 近过期则自动用 refresh_token 刷新并回写。

    返回 ``{"ok": bool, "token": RedactedToken|None, "error": str|None}``：
    - 未配置：``{ok:False, token:None, error:None}``（调用方给"未配置"文案）。
    - PAT / 非过期 OAuth：直接返回现有 token。
    - OAuth 过期且刷新成功：返回刷新后的新 token（已回写密文）。
    - OAuth 过期但无 refresh / 刷新失败：``{ok:False, error:"...请重新授权"}``。
    """
    from . import credentials, oauth  # 延迟导入，避免模块级环依赖

    cred = credentials.get_credential(user_id)
    if not cred:
        return {"ok": False, "token": None, "error": None}

    expires_at = cred.get("expires_at")
    access = cred.get("access")
    if cred.get("kind") != "oauth" or not expires_at:
        # PAT，或非过期型 OAuth token（GitHub 未开启 expiring tokens）
        return {"ok": True, "token": access, "error": None}

    import time as _t

    if _t.time() < (int(expires_at) - _REFRESH_SKEW):
        return {"ok": True, "token": access, "error": None}

    refresh = cred.get("refresh")
    if not refresh:
        return {"ok": False, "token": None, "error": "GitHub 授权已过期且无法自动刷新，请重新授权。"}

    res = await oauth.refresh_access_token(refresh.reveal())
    if not res.get("ok"):
        return {"ok": False, "token": None, "error": f"GitHub 授权刷新失败（{res.get('error')}），请重新授权。"}

    credentials.update_access_token(
        user_id,
        access_token=res["access_token"],
        expires_in=res.get("expires_in"),
        refresh_token=res.get("refresh_token"),
    )
    return {"ok": True, "token": RedactedToken(res["access_token"]), "error": None}


__all__ = ["github_request", "verify_token", "ensure_valid_token", "GITHUB_API_BASE"]
