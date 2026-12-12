"""Short-lived server-owned polling sessions for Cocoder performance monitoring."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError, model_validator

CAPABILITY = "executor.performance.window.v1"
TOOL = "local_performance_read_window"
VIEW_LEASE = 90
FIRST_SAMPLE_WAIT_SECONDS = 7.0
WINDOW_RPC_TIMEOUT_SECONDS = 2.5
CREATE_WAIT_SECONDS = 4.0
EXECUTOR_SAMPLE_INTERVAL_SECONDS = 3
DEFAULT_RETENTION_SECONDS = 600
MIN_RETENTION_SECONDS = 30
MAX_RETENTION_SECONDS = 3600
HISTORY_SECONDS = DEFAULT_RETENTION_SECONDS
MAX_POINTS_CAP = 1220
MAX_POINTS = 200
MAX_SESSIONS_PER_USER = 32
MAX_SESSIONS_PER_DEVICE = 8
MAX_VIEWS = 16


def max_points_for_retention(retention_s: int) -> int:
    """Bound ring capacity to cover retention_s at Executor's fixed 3s sampling rate."""
    needed = (retention_s + EXECUTOR_SAMPLE_INTERVAL_SECONDS - 1) // EXECUTOR_SAMPLE_INTERVAL_SECONDS + 10
    return min(MAX_POINTS_CAP, max(20, needed))


class CreatePerformanceSession(BaseModel):
    device_id: str = Field(min_length=1, max_length=512)
    view_id: str = Field(min_length=1, max_length=80)
    interval_s: int = Field(default=5, strict=True, ge=3, le=30)
    retention_s: int = Field(
        default=DEFAULT_RETENTION_SECONDS,
        strict=True,
        ge=MIN_RETENTION_SECONDS,
        le=MAX_RETENTION_SECONDS,
    )


class UpdatePerformanceSession(BaseModel):
    interval_s: int | None = Field(default=None, strict=True, ge=3, le=30)
    retention_s: int | None = Field(
        default=None,
        strict=True,
        ge=MIN_RETENTION_SECONDS,
        le=MAX_RETENTION_SECONDS,
    )

    @model_validator(mode="after")
    def _require_any_field(self) -> "UpdatePerformanceSession":
        if self.interval_s is None and self.retention_s is None:
            raise ValueError("interval_s or retention_s is required")
        return self


SetPerformanceInterval = UpdatePerformanceSession


class GpuMetric(BaseModel):
    id: str = Field(max_length=128)
    name: str = Field(max_length=256)
    util_percent: float | None = Field(default=None, ge=0, le=100)
    used_bytes: int | None = Field(default=None, ge=0)
    total_bytes: int | None = Field(default=None, ge=0)


class DiskVolumeMetric(BaseModel):
    id: str = Field(max_length=128)
    mountpoint: str = Field(max_length=512)
    name: str = Field(max_length=256)
    fs_type: str | None = Field(default=None, max_length=64)
    total_bytes: int | None = Field(default=None, ge=0)
    used_bytes: int | None = Field(default=None, ge=0)
    available_bytes: int | None = Field(default=None, ge=0)
    used_percent: float | None = Field(default=None, ge=0, le=100)
    is_system: bool = False


class CpuInfo(BaseModel):
    name: str | None = Field(default=None, max_length=256)
    physical_cores: int | None = Field(default=None, ge=1)
    logical_processors: int | None = Field(default=None, ge=1)


class Sample(BaseModel):
    seq: int = Field(ge=1)
    sampled_utc_ms: int
    cpu_percent: float | None = Field(default=None, ge=0, le=100)
    cpu_info: CpuInfo | None = None
    memory_total_bytes: int | None = Field(default=None, ge=0)
    memory_available_bytes: int | None = Field(default=None, ge=0)
    gpu_sampled_utc_ms: int | None = None
    gpus: list[GpuMetric] = Field(default_factory=list[GpuMetric], max_length=32)
    disks_sampled_utc_ms: int | None = None
    disks: list[DiskVolumeMetric] = Field(default_factory=list[DiskVolumeMetric], max_length=64)


class Window(BaseModel):
    boot_id: str = Field(min_length=1, max_length=80)
    executor_recv_utc_ms: int
    executor_send_utc_ms: int
    samples: list[Sample] = Field(max_length=10)


def utc_ms() -> int:
    return time.time_ns() // 1_000_000


def _empty_history() -> deque[tuple[float, int, dict[str, Any]]]:
    return deque(maxlen=max_points_for_retention(DEFAULT_RETENTION_SECONDS))


@dataclass
class PerformanceSession:
    id: str
    user_id: str
    device_id: str
    interval_s: int
    retention_s: int = DEFAULT_RETENTION_SECONDS
    views: dict[str, float] = field(default_factory=dict[str, float])
    history: deque[tuple[float, int, dict[str, Any]]] = field(default_factory=_empty_history)
    task: asyncio.Task[None] | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    initial_poll_done: asyncio.Event = field(default_factory=asyncio.Event)
    state: str = "sampling"
    boot_id: str | None = None
    seq: int = 0
    cursor: int = 0
    last_sent_ms: int | None = None
    clock: dict[str, float] | None = None
    grant_version: str | None = None
    establish_shared_cursor: bool = False
    restart_pending: bool = False

    def __post_init__(self) -> None:
        target = max_points_for_retention(self.retention_s)
        if self.history.maxlen != target:
            self.history = deque(self.history, maxlen=target)

    def notify(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    async def wait_for_first_sample(self, view_id: str) -> None:
        """Wait on the existing sampler, without dispatching another device request."""
        deadline = time.monotonic() + FIRST_SAMPLE_WAIT_SECONDS
        while view_id in self.views and not self.history and self.state not in {"offline", "unsupported"}:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(self.changed.wait(), remaining)
            except asyncio.TimeoutError:
                return

    def prune(self, now: float) -> None:
        for view, deadline in list(self.views.items()):
            if deadline <= now:
                del self.views[view]
        while self.history and now - self.history[0][0] >= self.retention_s:
            self.history.popleft()

    def update_config(
        self,
        *,
        interval_s: int | None = None,
        retention_s: int | None = None,
        now: float | None = None,
    ) -> None:
        if interval_s is not None:
            self.interval_s = interval_s
        if retention_s is not None:
            self.retention_s = retention_s
            self.history = deque(self.history, maxlen=max_points_for_retention(retention_s))
            self.prune(time.monotonic() if now is None else now)
        self.wake.set()

    def snapshot(self, after: int = 0) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "device_id": self.device_id,
            "interval_s": self.interval_s,
            "retention_s": self.retention_s,
            "state": self.state,
            "clock": self.clock,
            "samples": [sample for _, cursor, sample in self.history if cursor > after],
            "next_cursor": self.cursor,
            "oldest_cursor": self.history[0][1] if self.history else self.cursor + 1,
            "history_truncated": bool(after and self.history and after < self.history[0][1] - 1),
        }

    def ingest(self, window: Window, sent_ms: int, received_ms: int, elapsed_ms: float) -> None:
        device_elapsed = window.executor_send_utc_ms - window.executor_recv_utc_ms
        if 0 <= device_elapsed <= elapsed_ms + 2 and abs(received_ms - sent_ms - elapsed_ms) < 100:
            self.clock = {
                "device_offset_ms": (
                    window.executor_recv_utc_ms - sent_ms + window.executor_send_utc_ms - received_ms
                ) / 2,
                "uncertainty_ms": max(0, elapsed_ms - device_elapsed) / 2 + 2,
            }
        else:
            self.clock = None
        rebooted = self.boot_id is not None and self.boot_id != window.boot_id
        if rebooted:
            self.seq = 0
            self.restart_pending = True
        self.boot_id = window.boot_id
        if self.establish_shared_cursor:
            # Start a shared session at the device's current sequence. A new grant
            # must not expose samples retained from before that grant.
            self.seq = max((sample.seq for sample in window.samples), default=0)
            self.establish_shared_cursor = False
            self.state = "sampling"
            return
        for sample in sorted(window.samples, key=lambda item: item.seq):
            if sample.seq <= self.seq:
                continue
            gap = None
            if self.restart_pending:
                gap = "executor_restarted"
            elif self.seq and sample.seq > self.seq + 1:
                gap = "missing_samples"
            self.seq = sample.seq
            self.cursor += 1
            self.history.append((time.monotonic(), self.cursor, {
                **sample.model_dump(),
                "cursor": self.cursor,
                "boot_id": window.boot_id,
                "gap_before": gap,
                "clock": self.clock,
            }))
            self.restart_pending = False
        self.state = "live" if window.samples or (self.history and time.monotonic() - self.history[-1][0] < 6) else "waiting"


@dataclass(frozen=True)
class DeviceAccess:
    state: str
    grant_version: str | None = None


Access = Callable[[str, str], Awaitable[DeviceAccess]]
Fetch = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]


class PerformanceSessions:
    def __init__(self, access: Access, fetch: Fetch) -> None:
        self._access = access
        self._fetch = fetch
        self._sessions: dict[str, PerformanceSession] = {}
        self._devices: dict[tuple[str, str], set[str]] = {}

    def create(
        self,
        user_id: str,
        request: CreatePerformanceSession,
        grant_version: str | None = None,
    ) -> PerformanceSession:
        key = (user_id, request.device_id)
        now = time.monotonic()
        for sid in list(self._devices.get(key, ())):
            existing = self._sessions.get(sid)
            if existing is None:
                self._devices[key].discard(sid)
                continue
            existing.prune(now)
            if not existing.views or existing.grant_version != grant_version:
                self.close(existing)
        if not self._devices.get(key):
            self._devices.pop(key, None)

        if len(self._devices.get(key, ())) >= MAX_SESSIONS_PER_DEVICE:
            raise OverflowError("too many performance sessions for this device")
        if sum(1 for item in self._sessions.values() if item.user_id == user_id) >= MAX_SESSIONS_PER_USER:
            raise OverflowError("too many performance sessions")

        session = PerformanceSession(
            uuid4().hex,
            user_id,
            request.device_id,
            request.interval_s,
            retention_s=request.retention_s,
        )
        session.grant_version = grant_version
        session.establish_shared_cursor = grant_version is not None
        session.views[request.view_id] = now + VIEW_LEASE
        self._sessions[session.id] = session
        self._devices.setdefault(key, set()).add(session.id)
        session.task = asyncio.create_task(self._run(session))
        return session

    def get(self, user_id: str, session_id: str) -> PerformanceSession | None:
        session = self._sessions.get(session_id)
        if session is None or session.user_id != user_id:
            return None
        session.prune(time.monotonic())
        if not session.views:
            self.close(session)
            return None
        return session

    def release(self, session: PerformanceSession, view_id: str) -> None:
        session.views.pop(view_id, None)
        if session.views:
            session.notify()
            session.wake.set()
        else:
            self.close(session)

    def revoke(self, user_id: str, device_id: str) -> None:
        for sid in list(self._devices.get((user_id, device_id), ())):
            session = self._sessions.get(sid)
            if session is not None:
                self.close(session)

    def close(self, session: PerformanceSession) -> None:
        if self._sessions.get(session.id) is not session:
            return
        session.views.clear()
        session.history.clear()
        session.initial_poll_done.set()
        session.notify()
        self._sessions.pop(session.id, None)
        key = (session.user_id, session.device_id)
        bucket = self._devices.get(key)
        if bucket is not None:
            bucket.discard(session.id)
            if not bucket:
                self._devices.pop(key, None)
        if session.task and session.task is not asyncio.current_task():
            session.task.cancel()

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        for session in list(self._sessions.values()):
            if session.task:
                tasks.append(session.task)
            self.close(session)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, session: PerformanceSession) -> None:
        last_poll: float | None = None
        try:
            while True:
                now = time.monotonic()
                session.prune(now)
                if not session.views:
                    return
                due = now if last_poll is None else last_poll + session.interval_s
                delay = min(due, min(session.views.values())) - now
                if delay > 0:
                    session.wake.clear()
                    try:
                        await asyncio.wait_for(session.wake.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
                    continue
                try:
                    last_poll = now
                    access = await self._access(session.user_id, session.device_id)
                    if access.state == "unavailable" or access.grant_version != session.grant_version:
                        return
                    if access.state != "online":
                        if session.state != access.state:
                            session.state = access.state
                            session.notify()
                        continue
                    # Each interval runs from the start of the previous window RPC.
                    last_poll = time.monotonic()
                    if not await self._fetch_window(session, last_poll):
                        return
                finally:
                    session.initial_poll_done.set()
        finally:
            if self._sessions.get(session.id) is session:
                self.close(session)

    async def _fetch_window(self, session: PerformanceSession, started: float) -> bool:
        sent = utc_ms()
        since = session.last_sent_ms if session.last_sent_ms is not None else sent - 30000
        arguments: dict[str, Any] = {
            "from_utc_ms": max(sent - 30000, min(since - 3000, sent - 1)),
            "to_utc_ms": sent,
        }
        if session.clock:
            arguments["device_offset_ms"] = round(session.clock["device_offset_ms"])
        if session.boot_id:
            arguments["after"] = {"boot_id": session.boot_id, "seq": session.seq}
        window: Window | None = None
        received, elapsed = sent, 0.0
        failure_state = "waiting"
        try:
            raw = await asyncio.wait_for(
                self._fetch(session.user_id, session.device_id, arguments),
                WINDOW_RPC_TIMEOUT_SECONDS,
            )
            received = utc_ms()
            elapsed = (time.monotonic() - started) * 1000
            if raw.get("ok") is not False and raw.get("success") is not False:
                window = Window.model_validate(raw)
            elif str(raw.get("error") or "").startswith("Timeout ("):
                failure_state = "timeout"
        except asyncio.TimeoutError:
            failure_state = "timeout"
        except ConnectionError:
            failure_state = "offline"
        except (ValidationError, RuntimeError, OSError):
            pass
        access = await self._access(session.user_id, session.device_id)
        if access.state == "unavailable" or access.grant_version != session.grant_version:
            return False
        if window is None:
            session.state = failure_state if access.state == "online" else access.state
            session.notify()
            return True
        session.last_sent_ms = sent
        session.ingest(window, sent, received, elapsed)
        session.notify()
        return True
