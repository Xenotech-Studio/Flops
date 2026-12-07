"""只读主机健康采样缓存子系统（Layer 2，供 Admin 后台端点消费，无数据库/Redis 依赖）。"""
from __future__ import annotations

from .health import (
    ADMIN_HEALTH_CACHE_CONTROL,
    AdminHealthStatus,
    AdminServerHealth,
    CachedHealthSample,
    CpuMetrics,
    DEFAULT_MAX_TAIL_BYTES,
    DEFAULT_METRICS_PATH,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_STALE_AFTER_SECONDS,
    HealthFreshness,
    MemoryMetrics,
    ReadOutcome,
    RootDiskMetrics,
    ServerHealthCache,
    SwapMetrics,
    TailReadResult,
    empty_admin_health_snapshot,
    parse_metrics_record,
    read_latest_metrics_sample,
)
from .service import install

__all__ = [
    "ADMIN_HEALTH_CACHE_CONTROL",
    "AdminHealthStatus",
    "AdminServerHealth",
    "CachedHealthSample",
    "CpuMetrics",
    "DEFAULT_MAX_TAIL_BYTES",
    "DEFAULT_METRICS_PATH",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_STALE_AFTER_SECONDS",
    "HealthFreshness",
    "MemoryMetrics",
    "ReadOutcome",
    "RootDiskMetrics",
    "ServerHealthCache",
    "SwapMetrics",
    "TailReadResult",
    "empty_admin_health_snapshot",
    "install",
    "parse_metrics_record",
    "read_latest_metrics_sample",
]
