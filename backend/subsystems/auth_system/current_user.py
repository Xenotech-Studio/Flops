"""FastAPI 鉴权依赖：Bearer token → user_id（经 user_system 的 token 表）。"""
from __future__ import annotations

from fastapi import Header, HTTPException

from infra import redis_clients


def get_current_user_id(authorization: str = Header(None)) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header is required")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization format")
    token = authorization[7:]
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    from subsystems.user_system import get_user_id_from_token
    user_id = get_user_id_from_token(token, r)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
    if not user_id:
        raise HTTPException(status_code=403, detail="Invalid access token")
    return user_id
