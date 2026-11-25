"""端口转发中继的 FastAPI 装配。

生产由 :func:`install` 挂进主 ``server:app``，共享其 Redis 与生命周期；
``create_app`` 只保留给隔离测试。
Redis 连接与主服务同一套解析（FLOWSYS_REDIS_HOST / _PORT / _DB，缺省 user_system 默认值）。
默认装配复用现有执行端的账号 token + 账号内 device_id 目录边界。
测试可以直接传 ``authority=``（任何实现 authenticate / still_valid 的对象）。
"""
from __future__ import annotations

from typing import Optional

import logging
import os

from fastapi import FastAPI

from .api import router
from .relay import Authority, Limits, RelayHub

logger = logging.getLogger("flops.port_relay")


def install(app: FastAPI, limits: Optional[Limits] = None) -> None:
    """Install the relay router and lifecycle on the product application.

    Relay topology is process-local, so multiple ASGI workers are unsupported:
    two devices routed to different workers cannot see each other.  Common
    worker environment settings are rejected early; deployments must still
    keep this app at one worker (a reverse proxy may sit in front of it).
    """
    app.include_router(router)

    @app.on_event("startup")  # pyright: ignore[reportDeprecated]
    def _startup_port_relay() -> None:  # pyright: ignore[reportUnusedFunction]
        raw_workers = os.getenv("WEB_CONCURRENCY") or os.getenv("UVICORN_WORKERS") or "1"
        try:
            workers = int(raw_workers)
        except ValueError:
            workers = 1
        if workers != 1:
            raise RuntimeError("port relay requires a single ASGI worker")
        redis_user = getattr(app.state, "redis_user", None)
        if redis_user is None:
            raise RuntimeError("port relay requires app.state.redis_user at startup")
        from .data import RedisDeviceAuthority

        app.state.port_relay_hub = RelayHub(RedisDeviceAuthority(redis_user), limits)
        logger.info("port relay started in-process (single-worker, volatile forwarding state)")

    @app.on_event("shutdown")  # pyright: ignore[reportDeprecated]
    async def _shutdown_port_relay() -> None:  # pyright: ignore[reportUnusedFunction]
        hub = getattr(app.state, "port_relay_hub", None)
        if hub is not None:
            await hub.shutdown("server_reload_or_shutdown")
        app.state.port_relay_hub = None


def create_app(authority: Optional[Authority] = None, limits: Optional[Limits] = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    if authority is not None:
        app.state.port_relay_hub = RelayHub(authority, limits)
        return app

    from subsystems.user_system import init_user_redis

    from .data import RedisDeviceAuthority

    init_user_redis(app)

    @app.on_event("startup")  # pyright: ignore[reportDeprecated] —— init_user_redis 也挂在 on_event 上，须同一机制保证先后
    def _startup_hub() -> None:  # pyright: ignore[reportUnusedFunction]
        app.state.port_relay_hub = RelayHub(RedisDeviceAuthority(app.state.redis_user), limits)

    return app


__all__ = ["create_app", "install"]
