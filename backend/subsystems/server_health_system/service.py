"""Application lifecycle background refresher for the admin server health cache.

This subsystem intentionally registers no unauthenticated HTTP routes; the
admin-only ``GET /api/admin/server-health`` endpoint is owned by
``subsystems.admin_system`` and reads ``app.state.server_health_cache`` purely
from memory.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI

from .health import (
    DEFAULT_MAX_TAIL_BYTES,
    DEFAULT_METRICS_PATH,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_STALE_AFTER_SECONDS,
    ServerHealthCache,
)

logger = logging.getLogger("flops.server_health")

_STARTUP_PRIME_TIMEOUT_SECONDS = 1.0


def install(
    app: FastAPI,
    *,
    metrics_path: Path = DEFAULT_METRICS_PATH,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_BYTES,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> ServerHealthCache:
    """Install the ~5s non-blocking health cache lifecycle refresher on ``app``."""
    interval = max(0.05, float(poll_interval_seconds))
    cache = ServerHealthCache(
        metrics_path=metrics_path,
        stale_after_seconds=stale_after_seconds,
        max_tail_bytes=max_tail_bytes,
        now_fn=now_fn,
    )
    app.state.server_health_cache = cache
    app.state.server_health_task = None
    app.state.server_health_stop_event = None

    @app.on_event("startup")  # pyright: ignore[reportDeprecated] —— 与主服务 on_event 生命周期一致
    async def _startup_server_health_refresher() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册
        stop_event = asyncio.Event()
        app.state.server_health_stop_event = stop_event
        try:
            await asyncio.wait_for(
                asyncio.to_thread(cache.refresh_once),
                timeout=_STARTUP_PRIME_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("server health initial cache prime timed out")
        except Exception:
            logger.exception("server health initial cache prime failed")

        async def _refresh_loop() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    await asyncio.to_thread(cache.refresh_once)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("server health background refresh failed")

        app.state.server_health_task = asyncio.create_task(
            _refresh_loop(), name="flops-server-health-refresh"
        )

    @app.on_event("shutdown")  # pyright: ignore[reportDeprecated] —— 与主服务 on_event 生命周期一致
    async def _shutdown_server_health_refresher() -> None:  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册
        stop_event: Optional[asyncio.Event] = getattr(
            app.state, "server_health_stop_event", None
        )
        if stop_event is not None:
            stop_event.set()
        task: Optional[asyncio.Task[None]] = getattr(
            app.state, "server_health_task", None
        )
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        app.state.server_health_task = None
        app.state.server_health_stop_event = None

    return cache


__all__ = ["install"]
