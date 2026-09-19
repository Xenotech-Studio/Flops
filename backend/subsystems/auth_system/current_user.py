"""FastAPI 鉴权依赖：Bearer token 或 SSO Cookie → user_id（经 user_system 的 token 表）。"""
from __future__ import annotations

from typing import Optional

from fastapi import Cookie, Header, HTTPException

from infra import redis_clients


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
