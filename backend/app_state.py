"""
Shared mutable application state — set at startup, read everywhere.

server.py creates the Redis clients and assigns them here during @app.on_event("startup").
All helper modules and routers import this module and read `app_state.redis_client_user`
(and `app_state.redis_client`) at call time, so they always see the live value.
"""
from typing import TYPE_CHECKING, Any, Callable, Optional

from fastapi import Header, HTTPException

if TYPE_CHECKING:
    # redis-py 5.x 的 Redis 类方法签名标成 Union[Awaitable[T], T]（同一套代码同时
    # 服务同步/异步客户端），纯同步用法下会在每个调用点带出 Awaitable 噪音、级联出
    # 一串 reportUnknownMemberType——这是库本身 stub 的限制。这两个模块级变量只在
    # 同步路径使用，标成 common.redis_types.SyncRedisLike（只声明用到的同步方法
    # 子集）而非 redis.Redis，运行时行为完全不变，只是消掉了这串级联噪音。
    from common.redis_types import SyncRedisLike

# db=21: business data (cloud drive, etc.)
redis_client: "Optional[SyncRedisLike]" = None

# db=7: user data (users, conversations, tokens, etc.)
redis_client_user: "Optional[SyncRedisLike]" = None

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
    user_id = get_user_id_from_token(token, r)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
    if not user_id:
        raise HTTPException(status_code=403, detail="Invalid access token")
    return user_id
