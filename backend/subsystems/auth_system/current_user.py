"""FastAPI 鉴权依赖：Bearer token 或 SSO Cookie → user_id（经 user_system 的 token 表）。"""
from __future__ import annotations

from typing import Any, Optional
from urllib.parse import unquote

from fastapi import Cookie, Header, HTTPException

from infra import redis_clients


def ws_access_token(websocket: Any) -> Optional[str]:
    """WebSocket 握手取 Flops access_token：优先 query ?access_token=，缺失/无效则回退 SSO
    Cookie estore_access_token。cookie 值本身就是 redis access_token 表里的 token，可同时用于
    解析 user_id 与作为代理上游的 Bearer——与 get_current_user_id 的 cookie 回退同口径。

    浏览器 cookie 模式下前端读不到 token，会不带 access_token（或带 "null"）发起 WS 升级；
    同源升级请求自动携带 HttpOnly cookie，这里从握手 headers 的 Cookie 取回。Electron/CLI
    仍在 query 带真 token，走 query 分支不受影响。
    """
    val: Optional[str] = None
    try:
        qs = (websocket.scope.get("query_string") or b"").decode("utf-8")
    except Exception:
        qs = ""
    for part in qs.split("&"):
        if part.startswith("access_token="):
            val = unquote(part.split("=", 1)[1]).strip()
            break
    # query 缺失 / 空 / 前端在 cookie 模式误传的字面 "null" / "undefined" → 回退 cookie
    if not val or val in ("null", "undefined"):
        try:
            c = websocket.cookies.get("estore_access_token")
            if c and c.strip():
                val = c.strip()
        except Exception:
            pass
    return val or None


def get_current_user_id(
    authorization: str = Header(None),
    estore_access_token: Optional[str] = Cookie(None),
) -> str:
    # SSO 跨子域登录态：浏览器不再带 Bearer，改由 HttpOnly Cookie estore_access_token 携带。
    # 与 user_system.create_get_current_user_id_dependency 同口径：header 优先、缺失回退 cookie。
    token: Optional[str] = None
    if authorization:
        if not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Invalid authorization format")
        token = authorization[7:]
    elif estore_access_token:
        token = estore_access_token
    if not token:
        raise HTTPException(status_code=401, detail="Authorization header or SSO cookie is required")
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    from subsystems.user_system import get_user_id_from_token
    user_id = get_user_id_from_token(token, r)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
    if not user_id:
        raise HTTPException(status_code=403, detail="Invalid access token")
    return user_id
