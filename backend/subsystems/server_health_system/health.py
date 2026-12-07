"""Read-only bounded tail reader and in-memory cache for admin host health telemetry.

Consumes the fixed ``metrics.jsonl`` stream written by the independent
``host-health-monitor`` service without modifying it or triggering sampling.
Only the latest sanitized resource summary (memory, CPU, swap, root disk),
coarse health status, UTC sample timestamp, and freshness are retained in
memory; raw logs, processes, file paths, host identifiers, and history are
never stored or exposed.
"""
from __future__ import annotations

import errno
import json
import logging
import math
import os
import stat
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Final, Literal, Optional, TypedDict, cast

logger = logging.getLogger("flops.server_health")

DEFAULT_METRICS_PATH: Final[Path] = Path("/var/log/host-health-monitor/metrics.jsonl")
DEFAULT_POLL_INTERVAL_SECONDS: Final[float] = 5.0
DEFAULT_STALE_AFTER_SECONDS: Final[float] = 30.0
DEFAULT_MAX_TAIL_BYTES: Final[int] = 16 * 1024
MAX_FUTURE_SKEW_SECONDS: Final[float] = 15.0
ADMIN_HEALTH_CACHE_CONTROL: Final[str] = "private, no-store"

# Internal coarse classification thresholds.
DEGRADED_MEM_USED_PCT: Final[float] = 85.0
DEGRADED_SWAP_USED_PCT: Final[float] = 80.0
DEGRADED_CPU_PCT: Final[float] = 90.0
DEGRADED_CPU_IOWAIT_PCT: Final[float] = 30.0
DEGRADED_ROOT_DISK_USED_PCT: Final[float] = 90.0
DEGRADED_PSI_MEM_SOME_AVG60: Final[float] = 25.0
DEGRADED_PSI_MEM_FULL_AVG60: Final[float] = 10.0

AdminHealthStatus = Literal["healthy", "degraded", "unknown"]
HealthFreshness = Literal["fresh", "stale"]
ReadOutcome = Literal[
    "ok",
    "missing",
    "permission_denied",
    "not_regular_file",
    "no_valid_sample",
    "io_error",
]


class MemoryMetrics(TypedDict):
    used_pct: Optional[float]
    used_mib: Optional[float]
    avail_mib: Optional[float]
    total_mib: Optional[float]


class CpuMetrics(TypedDict):
    used_pct: Optional[float]
    iowait_pct: Optional[float]


class SwapMetrics(TypedDict):
    used_pct: Optional[float]
    used_mib: Optional[float]
    total_mib: Optional[float]


class RootDiskMetrics(TypedDict):
    used_pct: Optional[float]
    used_gib: Optional[float]
    avail_gib: Optional[float]
    total_gib: Optional[float]


class AdminServerHealth(TypedDict):
    status: AdminHealthStatus
    freshness: HealthFreshness
    sampled_at: Optional[str]
    memory: Optional[MemoryMetrics]
    cpu: Optional[CpuMetrics]
    swap: Optional[SwapMetrics]
    root_disk: Optional[RootDiskMetrics]


@dataclass(frozen=True)
class CachedHealthSample:
    """Sanitized single latest sample; retains no raw logs, processes, paths, or history."""

    coarse_status: AdminHealthStatus
    sampled_at: datetime
    sampled_at_iso: str
    memory: MemoryMetrics
    cpu: CpuMetrics
    swap: SwapMetrics
    root_disk: RootDiskMetrics


@dataclass(frozen=True)
class TailReadResult:
    outcome: ReadOutcome
    sample: Optional[CachedHealthSample] = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_timestamp(raw: object) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    # Python 3.10 datetime.fromisoformat does not accept trailing "Z".
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _as_finite_float(
    val: object,
    *,
    min_value: float = 0.0,
    max_value: Optional[float] = None,
) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    num = float(val)
    if not math.isfinite(num):
        return None
    if num < min_value:
        return None
    if max_value is not None and num > max_value:
        return None
    return num


def _optional_finite_float(
    val: object,
    *,
    min_value: float = 0.0,
    max_value: Optional[float] = None,
) -> tuple[bool, Optional[float]]:
    if val is None:
        return True, None
    parsed = _as_finite_float(val, min_value=min_value, max_value=max_value)
    if parsed is None:
        return False, None
    return True, parsed


def parse_metrics_record(line_bytes: bytes) -> Optional[CachedHealthSample]:
    """Parse one complete JSONL line into a sanitized admin health sample.

    Returns ``None`` for malformed UTF-8, invalid JSON, missing/invalid
    timestamps, or corrupted metric fields. Missing optional/core metric values
    are preserved as ``None`` and force ``coarse_status="unknown"`` unless a
    degraded threshold is explicitly breached.
    """
    try:
        text = line_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    if not text.strip():
        return None
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    record = cast(dict[str, Any], parsed)

    raw_ts = record.get("ts_utc")
    if raw_ts is None:
        raw_ts = record.get("ts")
    sampled_at = _parse_utc_timestamp(raw_ts)
    if sampled_at is None:
        return None

    ok, mem_used_pct = _optional_finite_float(
        record.get("mem_used_pct"), min_value=0.0, max_value=100.0
    )
    if not ok:
        return None
    ok, mem_used_mib = _optional_finite_float(record.get("mem_used_mib"), min_value=0.0)
    if not ok:
        return None
    ok, mem_avail_mib = _optional_finite_float(record.get("mem_avail_mib"), min_value=0.0)
    if not ok:
        return None
    ok, mem_total_mib = _optional_finite_float(record.get("mem_total_mib"), min_value=0.0)
    if not ok:
        return None

    raw_mem_high = record.get("mem_high", False)
    if not isinstance(raw_mem_high, bool):
        return None
    mem_high: bool = raw_mem_high

    ok, swap_used_pct = _optional_finite_float(
        record.get("swap_used_pct"), min_value=0.0, max_value=100.0
    )
    if not ok:
        return None
    ok, swap_used_mib = _optional_finite_float(record.get("swap_used_mib"), min_value=0.0)
    if not ok:
        return None
    ok, swap_total_mib = _optional_finite_float(record.get("swap_total_mib"), min_value=0.0)
    if not ok:
        return None

    ok, cpu_pct = _optional_finite_float(
        record.get("cpu_pct"), min_value=0.0, max_value=100.0
    )
    if not ok:
        return None
    ok, cpu_iowait_pct = _optional_finite_float(
        record.get("cpu_iowait_pct"), min_value=0.0, max_value=100.0
    )
    if not ok:
        return None

    root_disk_used_pct: Optional[float] = None
    root_disk_used_gib: Optional[float] = None
    root_disk_avail_gib: Optional[float] = None
    root_disk_total_gib: Optional[float] = None
    raw_root_disk = record.get("root_disk")
    if raw_root_disk is not None:
        if not isinstance(raw_root_disk, dict):
            return None
        disk_dict = cast(dict[str, Any], raw_root_disk)
        ok, root_disk_used_pct = _optional_finite_float(
            disk_dict.get("used_pct"), min_value=0.0, max_value=100.0
        )
        if not ok:
            return None
        ok, root_disk_used_gib = _optional_finite_float(
            disk_dict.get("used_gib"), min_value=0.0
        )
        if not ok:
            return None
        ok, root_disk_avail_gib = _optional_finite_float(
            disk_dict.get("avail_gib"), min_value=0.0
        )
        if not ok:
            return None
        ok, root_disk_total_gib = _optional_finite_float(
            disk_dict.get("total_gib"), min_value=0.0
        )
        if not ok:
            return None

    psi_some_avg60: Optional[float] = None
    psi_full_avg60: Optional[float] = None
    raw_psi_mem = record.get("psi_mem")
    if raw_psi_mem is not None:
        if not isinstance(raw_psi_mem, dict):
            return None
        psi_dict = cast(dict[str, Any], raw_psi_mem)
        ok, psi_some_avg60 = _optional_finite_float(psi_dict.get("some_avg60"), min_value=0.0)
        if not ok:
            return None
        ok, psi_full_avg60 = _optional_finite_float(psi_dict.get("full_avg60"), min_value=0.0)
        if not ok:
            return None

    # Reject unrelated JSON objects that contain no recognized host occupancy metric.
    if (
        mem_used_pct is None
        and cpu_pct is None
        and swap_used_pct is None
        and root_disk_used_pct is None
    ):
        return None

    degraded = (
        mem_high
        or (mem_used_pct is not None and mem_used_pct >= DEGRADED_MEM_USED_PCT)
        or (swap_used_pct is not None and swap_used_pct >= DEGRADED_SWAP_USED_PCT)
        or (cpu_pct is not None and cpu_pct >= DEGRADED_CPU_PCT)
        or (cpu_iowait_pct is not None and cpu_iowait_pct >= DEGRADED_CPU_IOWAIT_PCT)
        or (root_disk_used_pct is not None and root_disk_used_pct >= DEGRADED_ROOT_DISK_USED_PCT)
        or (psi_some_avg60 is not None and psi_some_avg60 >= DEGRADED_PSI_MEM_SOME_AVG60)
        or (psi_full_avg60 is not None and psi_full_avg60 >= DEGRADED_PSI_MEM_FULL_AVG60)
    )
    missing_core_value = (
        mem_used_pct is None
        or cpu_pct is None
        or swap_used_pct is None
        or root_disk_used_pct is None
    )
    if degraded:
        coarse_status: AdminHealthStatus = "degraded"
    elif missing_core_value:
        coarse_status = "unknown"
    else:
        coarse_status = "healthy"

    return CachedHealthSample(
        coarse_status=coarse_status,
        sampled_at=sampled_at,
        sampled_at_iso=sampled_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        memory={
            "used_pct": mem_used_pct,
            "used_mib": mem_used_mib,
            "avail_mib": mem_avail_mib,
            "total_mib": mem_total_mib,
        },
        cpu={
            "used_pct": cpu_pct,
            "iowait_pct": cpu_iowait_pct,
        },
        swap={
            "used_pct": swap_used_pct,
            "used_mib": swap_used_mib,
            "total_mib": swap_total_mib,
        },
        root_disk={
            "used_pct": root_disk_used_pct,
            "used_gib": root_disk_used_gib,
            "avail_gib": root_disk_avail_gib,
            "total_gib": root_disk_total_gib,
        },
    )


def read_latest_metrics_sample(
    metrics_path: Path,
    *,
    max_tail_bytes: int = DEFAULT_MAX_TAIL_BYTES,
) -> TailReadResult:
    """Bounded read-only scan of the tail of ``metrics.jsonl`` for the latest complete valid line.

    - Opens read-only with ``O_NONBLOCK`` and ``O_NOFOLLOW`` (when available) and
      verifies ``S_ISREG`` on the opened descriptor so FIFOs/directories/symlinks
      cannot block or redirect reads.
    - Reads at most ``max_tail_bytes`` from the end of the file.
    - Ignores trailing unterminated half-lines, leading mid-line slices when
      seeking into the file, and corrupted JSON/UTF-8 lines.
    - Opens fresh by path on each call so log rotation is picked up cleanly.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(metrics_path), flags)
    except FileNotFoundError:
        return TailReadResult("missing")
    except PermissionError:
        return TailReadResult("permission_denied")
    except IsADirectoryError:
        return TailReadResult("not_regular_file")
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            return TailReadResult("not_regular_file")
        if exc.errno == errno.EACCES:
            return TailReadResult("permission_denied")
        if exc.errno == errno.ENOENT:
            return TailReadResult("missing")
        return TailReadResult("io_error")

    start = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return TailReadResult("not_regular_file")
        file_size = st.st_size
        if file_size <= 0:
            return TailReadResult("no_valid_sample")
        bounded = max(512, int(max_tail_bytes))
        start = max(0, file_size - bounded)
        if start > 0:
            os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = bounded
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except PermissionError:
        return TailReadResult("permission_denied")
    except OSError:
        return TailReadResult("io_error")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    if not raw:
        return TailReadResult("no_valid_sample")

    # Only newline-terminated records are complete JSONL lines; drop any trailing partial line.
    complete_lines = raw.split(b"\n")[:-1]
    if start > 0 and complete_lines:
        # First segment after a non-zero seek may start mid-line; discard it.
        complete_lines = complete_lines[1:]

    for line in reversed(complete_lines):
        stripped = line.strip()
        if not stripped:
            continue
        sample = parse_metrics_record(stripped)
        if sample is not None:
            return TailReadResult("ok", sample)

    return TailReadResult("no_valid_sample")


def _default_reader(metrics_path: Path, max_tail_bytes: int) -> TailReadResult:
    return read_latest_metrics_sample(metrics_path, max_tail_bytes=max_tail_bytes)


class ServerHealthCache:
    """In-memory cache updated only by the background lifecycle refresher.

    HTTP requests call :meth:`get_admin_snapshot`, which performs zero disk I/O,
    acquires no I/O lock, and triggers no sampling.
    """

    def __init__(
        self,
        metrics_path: Path = DEFAULT_METRICS_PATH,
        *,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        max_tail_bytes: int = DEFAULT_MAX_TAIL_BYTES,
        now_fn: Optional[Callable[[], datetime]] = None,
        reader_fn: Optional[Callable[[Path, int], TailReadResult]] = None,
    ) -> None:
        self._metrics_path = metrics_path
        self._stale_after_seconds = max(1.0, float(stale_after_seconds))
        self._max_tail_bytes = max(512, int(max_tail_bytes))
        self._now_fn: Callable[[], datetime] = now_fn or _utc_now
        self._reader_fn: Callable[[Path, int], TailReadResult] = reader_fn or _default_reader
        self._refresh_lock = threading.Lock()
        self._sample: Optional[CachedHealthSample] = None
        self._last_outcome: Optional[ReadOutcome] = None

    def refresh_once(self) -> ReadOutcome:
        """Read the latest complete valid line once and update the in-memory snapshot."""
        with self._refresh_lock:
            result = self._reader_fn(self._metrics_path, self._max_tail_bytes)
            if result.outcome == "ok" and result.sample is not None:
                self._sample = result.sample
            elif result.outcome in ("permission_denied", "not_regular_file"):
                # Do not keep serving an unverifiable status if permissions were revoked.
                self._sample = None
            # For transient missing/empty/half-line windows (e.g. mid-rotation), retain the
            # previous sample and let the 30s staleness window expire it cleanly if recovery
            # does not arrive.

            if result.outcome != self._last_outcome:
                if result.outcome == "ok":
                    if self._last_outcome is not None:
                        logger.info("server health telemetry read recovered")
                else:
                    logger.warning(
                        "server health telemetry unavailable (outcome=%s)",
                        result.outcome,
                    )
                self._last_outcome = result.outcome
            return result.outcome

    def get_admin_snapshot(self) -> AdminServerHealth:
        """Return the sanitized admin health payload purely from memory."""
        sample = self._sample
        if sample is None:
            return {
                "status": "unknown",
                "freshness": "stale",
                "sampled_at": None,
                "memory": None,
                "cpu": None,
                "swap": None,
                "root_disk": None,
            }

        age_seconds = (self._now_fn() - sample.sampled_at).total_seconds()
        is_stale = (
            age_seconds > self._stale_after_seconds
            or age_seconds < -MAX_FUTURE_SKEW_SECONDS
        )
        return {
            "status": "unknown" if is_stale else sample.coarse_status,
            "freshness": "stale" if is_stale else "fresh",
            "sampled_at": sample.sampled_at_iso,
            "memory": {
                "used_pct": sample.memory["used_pct"],
                "used_mib": sample.memory["used_mib"],
                "avail_mib": sample.memory["avail_mib"],
                "total_mib": sample.memory["total_mib"],
            },
            "cpu": {
                "used_pct": sample.cpu["used_pct"],
                "iowait_pct": sample.cpu["iowait_pct"],
            },
            "swap": {
                "used_pct": sample.swap["used_pct"],
                "used_mib": sample.swap["used_mib"],
                "total_mib": sample.swap["total_mib"],
            },
            "root_disk": {
                "used_pct": sample.root_disk["used_pct"],
                "used_gib": sample.root_disk["used_gib"],
                "avail_gib": sample.root_disk["avail_gib"],
                "total_gib": sample.root_disk["total_gib"],
            },
        }


def empty_admin_health_snapshot() -> AdminServerHealth:
    return {
        "status": "unknown",
        "freshness": "stale",
        "sampled_at": None,
        "memory": None,
        "cpu": None,
        "swap": None,
        "root_disk": None,
    }


__all__ = [
    "ADMIN_HEALTH_CACHE_CONTROL",
    "AdminHealthStatus",
    "AdminServerHealth",
    "CachedHealthSample",
    "CpuMetrics",
    "DEGRADED_CPU_IOWAIT_PCT",
    "DEGRADED_CPU_PCT",
    "DEGRADED_MEM_USED_PCT",
    "DEGRADED_PSI_MEM_FULL_AVG60",
    "DEGRADED_PSI_MEM_SOME_AVG60",
    "DEGRADED_ROOT_DISK_USED_PCT",
    "DEGRADED_SWAP_USED_PCT",
    "DEFAULT_MAX_TAIL_BYTES",
    "DEFAULT_METRICS_PATH",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_STALE_AFTER_SECONDS",
    "HealthFreshness",
    "MAX_FUTURE_SKEW_SECONDS",
    "MemoryMetrics",
    "ReadOutcome",
    "RootDiskMetrics",
    "ServerHealthCache",
    "SwapMetrics",
    "TailReadResult",
    "empty_admin_health_snapshot",
    "parse_metrics_record",
    "read_latest_metrics_sample",
]
