"""独立中继进程的装配：一个只有 ``/portfwd/v1/session`` 的 FastAPI 应用。

不挂进主 server.py：转发字节流与对话 / 执行端服务隔离，出问题时可以单独停掉。
Redis 连接与主服务同一套解析（FLOWSYS_REDIS_HOST / _PORT / _DB，缺省 user_system 默认值）。
默认装配使用端口转发专用 Ed25519 设备凭据；它只改变本子系统的身份校验，
不替代、放宽或复用其它执行端鉴权。
测试可以直接传 ``authority=``（任何实现 authenticate / still_valid 的对象）。
"""
from __future__ import annotations

from typing import Optional

from fastapi import FastAPI

from .api import router
from .relay import Authority, Limits, RelayHub


def create_app(authority: Optional[Authority] = None, limits: Optional[Limits] = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    if authority is not None:
        app.state.port_relay_hub = RelayHub(authority, limits)
        return app

    from subsystems.user_system import init_user_redis

    from .pairing import RedisPairingAuthority

    init_user_redis(app)

    @app.on_event("startup")  # pyright: ignore[reportDeprecated] —— init_user_redis 也挂在 on_event 上，须同一机制保证先后
    def _startup_hub() -> None:  # pyright: ignore[reportUnusedFunction]
        app.state.port_relay_hub = RelayHub(RedisPairingAuthority(app.state.redis_user), limits)

    return app


__all__ = ["create_app"]
