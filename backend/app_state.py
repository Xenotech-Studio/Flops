"""
Shared mutable application state — set at startup, read everywhere.

server.py creates the Redis clients and assigns them here during @app.on_event("startup").
All helper modules and routers import this module and read `app_state.redis_client_user`
(and `app_state.redis_client`) at call time, so they always see the live value.
"""
from typing import Any, Callable, Optional

from fastapi import Header, HTTPException

try:
    from redis import Redis
except ImportError:
    Redis = None  # type: ignore

# db=21: business data (cloud drive, etc.)
redis_client: Optional["Redis"] = None

# db=7: user data (users, conversations, tokens, etc.)
redis_client_user: Optional["Redis"] = None

# server.py 启动时把 _inbox_sse_notify_sidebar_refresh 注入这里；routers/* 调用时通过此 slot
# 触发同 user 的所有侧栏长连发出一条 sidebar_refresh，让其他标签页 silent-refresh 列表 /
# 项目 / 文件夹。signature: async (user_id: str, reason: str = "structure") -> None
inbox_sidebar_refresh_emitter: Optional[Callable[..., Any]] = None

# server.py 把 _inbox_sse_notify_remote_dictation 注入这里；routers/asr.py 把远程听写
# （跨设备语音输入）的 begin/result/done 帧经此广播到该用户的 inbox SSE，电脑端按
# forward_device_id 过滤后渲染灰字。signature: async (user_id: str, payload: dict) -> None
remote_dictation_emitter: Optional[Callable[..., Any]] = None

# server.py 把 _inbox_sse_notify_remote_mic_invite 注入这里；routers/remote_mic.py 在手机
# 前台（push_event 返回 foreground=True、APNs 被压掉）时把邀请经此 tee 到 inbox SSE，
# FlopsMobile 弹应用内确认卡片。signature: async (user_id: str, payload: dict) -> None
remote_mic_invite_emitter: Optional[Callable[..., Any]] = None


def get_current_user_id(authorization: str = Header(None)) -> str:
    """FastAPI dependency: extracts user_id from Bearer token via app_state.redis_client_user."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header is required")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization format")
    token = authorization[7:]
    r = redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    from user_system import get_user_id_from_token
    user_id = get_user_id_from_token(token, r)
    if not user_id:
        raise HTTPException(status_code=403, detail="Invalid access token")
    return user_id
