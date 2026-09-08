"""GitHub OAuth 授权流：配置读取、授权 URL 构建、code 换 token、token 刷新、state 防 CSRF。

- 凭据从 ``config.py`` 读（gitignored，与 BOSS/APNS/PROXY 同惯例）；缺失 → ``is_configured()`` False，
  start 端点据此返回 503。
- token 端点在 ``github.com``（非 api.github.com）；出站 httpx ``trust_env=False`` + 显式 proxy。
- client_secret / code / token 绝不进日志（错误消息经 redact）。
- state 一次性存 Redis（``flops:github:oauth_state:{state}`` → user_id，短 TTL），callback 校验后消费。
"""
from __future__ import annotations

from infra import redis_clients
import logging
import secrets as _secrets
from typing import Any, Dict, Optional, cast
from urllib.parse import urlencode

import httpx


from .redact import redact_secrets

logger = logging.getLogger("agent.tool_system.github")

_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
_DEFAULT_REDIRECT = "https://flops.xenotech.studio/api/integrations/github/oauth/callback"
_DEFAULT_SCOPE = "repo read:user"
_DEFAULT_FRONTEND = "https://flops.xenotech.studio"
_STATE_TTL = 600  # 10 分钟
_STATE_PREFIX = "flops:github:oauth_state:"
_TIMEOUT = 20.0


def _cfg(name: str, default: Any = "") -> Any:
    try:
        import config as _c

        v = getattr(_c, name, default)
    except Exception:
        v = default
    return v if v is not None else default


def client_id() -> str:
    return str(_cfg("GITHUB_OAUTH_CLIENT_ID", "")).strip()


def client_secret() -> str:
    return str(_cfg("GITHUB_OAUTH_CLIENT_SECRET", "")).strip()


def redirect_uri() -> str:
    return str(_cfg("GITHUB_OAUTH_REDIRECT_URI", _DEFAULT_REDIRECT)).strip() or _DEFAULT_REDIRECT


def scope() -> str:
    return str(_cfg("GITHUB_OAUTH_SCOPE", _DEFAULT_SCOPE)).strip() or _DEFAULT_SCOPE


def frontend_url() -> str:
    return str(_cfg("GITHUB_OAUTH_FRONTEND_URL", _DEFAULT_FRONTEND)).strip() or _DEFAULT_FRONTEND


def is_configured() -> bool:
    return bool(client_id() and client_secret())


def _proxy() -> Optional[str]:
    raw = _cfg("GITHUB_API_PROXY", None)
    if raw is None:
        return None
    s = str(raw).strip()
    return s or None


# ── state（防 CSRF；一次性）──────────────────────────────────────────────
def _state_key(state: str) -> str:
    return f"{_STATE_PREFIX}{state}"


def store_state(user_id: str) -> Optional[str]:
    """生成一次性 state，Redis 短存 state→user_id；返回 state（Redis 不可用返 None）。"""
    r = redis_clients.redis_client_user
    if r is None:
        return None
    uid = (user_id or "").strip()
    if not uid:
        return None
    state = _secrets.token_urlsafe(24)
    r.set(_state_key(state), uid, ex=_STATE_TTL)
    return state


def consume_state(state: str) -> Optional[str]:
    """校验并消费 state，返回绑定的 user_id；不存在 / 已用过 → None。"""
    r = redis_clients.redis_client_user
    if r is None or not state:
        return None
    key = _state_key(state)
    val = r.get(key)
    if val is None:
        return None
    r.delete(key)  # 消费掉，防重放
    return val.decode("utf-8") if isinstance(val, (bytes, bytearray)) else str(val) or None


def build_authorize_url(state: str) -> str:
    q = urlencode(
        {
            "client_id": client_id(),
            "redirect_uri": redirect_uri(),
            "state": state,
            "scope": scope(),
        }
    )
    return f"{_AUTHORIZE_URL}?{q}"


# ── code 换 token / 刷新 ────────────────────────────────────────────────
async def _post_token(data: Dict[str, str]) -> Dict[str, Any]:
    """POST github.com/login/oauth/access_token，统一返回结构。data 含 secret，绝不日志。"""
    try:
        async with httpx.AsyncClient(trust_env=False, proxy=_proxy()) as client:
            resp = await client.post(
                _TOKEN_URL,
                data=data,
                headers={"Accept": "application/json", "User-Agent": "Flops-Agent"},
                timeout=_TIMEOUT,
            )
    except httpx.HTTPError as e:
        logger.warning("GitHub OAuth token 请求网络错误: %s", redact_secrets(e))
        return {"ok": False, "error": f"网络错误：{redact_secrets(e)}"}
    try:
        raw_json: Any = resp.json()
    except ValueError:
        return {"ok": False, "error": f"GitHub 返回非 JSON（HTTP {resp.status_code}）"}
    j = cast(Dict[str, Any], raw_json)
    has_error = isinstance(raw_json, dict) and cast(Dict[str, Any], raw_json).get("error")
    if resp.status_code >= 400 or has_error:
        err = j.get("error_description") or j.get("error") or f"HTTP {resp.status_code}"
        return {"ok": False, "error": redact_secrets(err)}
    access = j.get("access_token")
    if not access:
        return {"ok": False, "error": "响应缺少 access_token"}
    return {
        "ok": True,
        "access_token": access,
        "refresh_token": j.get("refresh_token"),
        "expires_in": j.get("expires_in"),
        "scope": j.get("scope"),
    }


async def exchange_code(code: str) -> Dict[str, Any]:
    return await _post_token(
        {
            "client_id": client_id(),
            "client_secret": client_secret(),
            "code": code,
            "redirect_uri": redirect_uri(),
        }
    )


async def refresh_access_token(refresh_token: str) -> Dict[str, Any]:
    return await _post_token(
        {
            "client_id": client_id(),
            "client_secret": client_secret(),
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
    )


__all__ = [
    "is_configured",
    "client_id",
    "redirect_uri",
    "scope",
    "frontend_url",
    "store_state",
    "consume_state",
    "build_authorize_url",
    "exchange_code",
    "refresh_access_token",
]
