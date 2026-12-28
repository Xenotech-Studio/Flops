"""桌面端正式发布版本的跨进程实时事件分发与每连接单调去重状态机。

- 频道按权威目标平台隔离：``flops:desktop-releases:published:{platform}``
  （仅 ``win32`` / ``darwin-arm64`` / ``darwin-x64``）。
- 进程内按 ``(event_loop, redis_identity, platform)`` 复用单条 Redis Pub/Sub 连接，
  按引用计数启停：有连接时 1 个平台最多 1 条 Pub/Sub 订阅，最后一个连接断开即清理。
- 建连时先完成 Redis ``SUBSCRIBE`` 确认再读初始快照，避免建连/发布竞态；收到通知后
  从 Redis 真源重读最新正式版并经每连接单调版本号过滤，兼顾多连接、跨进程、去重与失序防护。
- 下发载荷仅含公开版本元信息，绝不包含 COS 直链、管理员信息或更新令牌。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple, cast

from redis.exceptions import RedisError

from infra.redis_pubsub import async_redis_for_pubsub
from subsystems.releasing_system.desktop import (
    STRICT_DESKTOP_PLATFORMS,
    compare_desktop_versions,
    get_latest_official_release,
    is_official_desktop_release_record,
)

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

_logger = logging.getLogger(__name__)

_CHANNEL_PREFIX = "flops:desktop-releases:published:"
_SUBSCRIBE_READY_TIMEOUT_SECONDS = 3.0
_RECONNECT_INITIAL_SECONDS = 0.5
_RECONNECT_MAX_SECONDS = 5.0

DESKTOP_RELEASE_EVENT_TYPE = "desktop_release_latest"
REASON_CONNECT_SNAPSHOT = "connect_snapshot"
REASON_RELEASE_PUBLISHED = "release_published"

_HubKey = Tuple[int, Tuple[Any, ...], str]
_registry_lock = threading.Lock()
_hubs: Dict[_HubKey, "_PlatformHub"] = {}


def channel_for_platform(platform: str) -> str:
    return f"{_CHANNEL_PREFIX}{platform}"


def _redis_identity(redis_client: "SyncRedisLike") -> Tuple[Any, ...]:
    pool = getattr(redis_client, "connection_pool", None)
    opts = getattr(pool, "connection_kwargs", None)
    if isinstance(opts, dict):
        opts_d = cast(Dict[str, Any], opts)
        return (
            "redis",
            opts_d.get("path") or opts_d.get("host"),
            opts_d.get("port"),
            opts_d.get("db"),
        )
    return ("object", id(redis_client))


def _supports_redis_pubsub(redis_client: "SyncRedisLike") -> bool:
    pool = getattr(redis_client, "connection_pool", None)
    return pool is not None and hasattr(pool, "connection_kwargs") and hasattr(pool, "connection_class")


def build_desktop_release_event(
    release: Dict[str, Any],
    *,
    platform: str,
    reason: str,
) -> Dict[str, Any]:
    """构造对外推送的最小公开事件体（不包含任何 COS URL、token 或敏感配置）。"""
    version = str(release.get("version") or "").strip()
    release_date = str(release.get("release_date") or release.get("uploaded_at") or "").strip()
    return {
        "type": DESKTOP_RELEASE_EVENT_TYPE,
        "platform": platform,
        "version": version,
        "channel": "stable",
        "release_date": release_date,
        "reason": reason,
    }


def format_desktop_release_sse_frame(event: Dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


class DesktopReleaseDeliveryState:
    """单连接桌面版本下发状态机：负责平台隔离校验、重复抑制与失序防护。"""

    def __init__(self, platform: str) -> None:
        self.platform = platform
        self.last_sent_version: Optional[str] = None
        self._pending: Optional[Dict[str, Any]] = None

    def _is_valid_release(self, release: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(release, dict):
            return False
        plat = str(release.get("platform") or "").strip().lower()
        ver = str(release.get("version") or "").strip()
        if plat != self.platform:
            return False
        return is_official_desktop_release_record(plat, ver, release)

    def _try_emit(
        self, release: Optional[Dict[str, Any]], *, reason: str
    ) -> Optional[Dict[str, Any]]:
        if not self._is_valid_release(release):
            return None
        assert release is not None
        ver = str(release.get("version") or "").strip()
        if self.last_sent_version is not None and compare_desktop_versions(ver, self.last_sent_version) <= 0:
            return None
        self.last_sent_version = ver
        return build_desktop_release_event(release, platform=self.platform, reason=reason)

    def accept_initial(self, release: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """处理建连后的初始真源状态。"""
        return self._try_emit(release, reason=REASON_CONNECT_SNAPSHOT)

    def stage_live(self, release: Optional[Dict[str, Any]]) -> bool:
        """暂存实时发布候选；仅当严格高于已发送及已暂存版本时返回 True。"""
        if not self._is_valid_release(release):
            return False
        assert release is not None
        ver = str(release.get("version") or "").strip()
        if self.last_sent_version is not None and compare_desktop_versions(ver, self.last_sent_version) <= 0:
            return False
        if self._pending is not None:
            pending_ver = str(self._pending.get("version") or "").strip()
            if compare_desktop_versions(ver, pending_ver) <= 0:
                return False
        self._pending = dict(release)
        return True

    def consume_live(self) -> Optional[Dict[str, Any]]:
        """消费暂存的最高版本并产出实时推送事件；若已被初始快照覆盖则静默跳过。"""
        candidate = self._pending
        self._pending = None
        return self._try_emit(candidate, reason=REASON_RELEASE_PUBLISHED)


class _PlatformHub:
    """进程内某 (event_loop, redis, platform) 共享的 Pub/Sub 监听与扇出中心。"""

    def __init__(
        self,
        hub_key: _HubKey,
        loop: asyncio.AbstractEventLoop,
        redis_client: "SyncRedisLike",
        platform: str,
    ) -> None:
        self.hub_key = hub_key
        self.redis_id = hub_key[1]
        self.loop = loop
        self.redis_client = redis_client
        self.platform = platform
        self.subscribers: Set[Callable[[Dict[str, Any]], None]] = set()
        self.subscribed_ready = asyncio.Event()
        self.listener_task: Optional[asyncio.Task[None]] = None
        self._refresh_task: Optional[asyncio.Task[None]] = None
        self._refresh_dirty = False
        self.closed = False

    def ensure_started(self) -> None:
        if self.closed or self.listener_task is not None:
            return
        if not _supports_redis_pubsub(self.redis_client):
            # 极简内存 FakeRedis 无真实 Pub/Sub socket，本进程通知已可直达。
            self.subscribed_ready.set()
            return
        self.listener_task = self.loop.create_task(self._listen_loop())

    def schedule_refresh(self) -> None:
        if self.closed:
            return
        self._refresh_dirty = True
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.loop.create_task(self._refresh_loop())

    async def _refresh_loop(self) -> None:
        try:
            while self._refresh_dirty and not self.closed:
                self._refresh_dirty = False
                try:
                    latest = await asyncio.to_thread(
                        get_latest_official_release, self.redis_client, self.platform
                    )
                except Exception as exc:
                    _logger.warning(
                        "Desktop release truth read failed platform=%s: %s",
                        self.platform,
                        exc,
                    )
                    continue
                if latest is None or self.closed:
                    continue
                with _registry_lock:
                    targets = list(self.subscribers)
                for cb in targets:
                    try:
                        cb(latest)
                    except Exception:
                        _logger.warning(
                            "Desktop release subscriber callback failed platform=%s",
                            self.platform,
                            exc_info=True,
                        )
        except asyncio.CancelledError:
            raise

    async def _listen_loop(self) -> None:
        backoff = _RECONNECT_INITIAL_SECONDS
        seen_disconnect = False
        while not self.closed:
            try:
                async with async_redis_for_pubsub(self.redis_client) as connection:
                    async with cast(Any, connection).pubsub() as subscriber:
                        sub_task = asyncio.create_task(
                            subscriber.subscribe(channel_for_platform(self.platform))
                        )
                        try:
                            await asyncio.shield(sub_task)
                        except asyncio.CancelledError:
                            sub_task.cancel()
                            await asyncio.gather(sub_task, return_exceptions=True)
                            raise
                        async for notice in subscriber.listen():
                            if self.closed:
                                return
                            ntype = notice.get("type")
                            if ntype == "subscribe":
                                backoff = _RECONNECT_INITIAL_SECONDS
                                self.subscribed_ready.set()
                                if seen_disconnect:
                                    seen_disconnect = False
                                    # Redis Pub/Sub 断线重连后做一次一次性对账，不引入周期轮询。
                                    self.schedule_refresh()
                            elif ntype == "message":
                                self.schedule_refresh()
            except asyncio.CancelledError:
                raise
            except (RedisError, OSError) as exc:
                seen_disconnect = True
                _logger.warning(
                    "Desktop release pubsub unavailable platform=%s (%s); reconnecting in %.1fs",
                    self.platform,
                    type(exc).__name__,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, _RECONNECT_MAX_SECONDS)

    async def shutdown(self) -> None:
        tasks: List[asyncio.Task[None]] = []
        if self.listener_task is not None and not self.listener_task.done():
            tasks.append(self.listener_task)
        if self._refresh_task is not None and not self._refresh_task.done():
            tasks.append(self._refresh_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class DesktopReleaseSubscription:
    """单个实时连接持有的桌面发版订阅句柄。"""

    def __init__(self, hub: _PlatformHub, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._hub = hub
        self._callback = callback
        self._closed = False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        hub_to_shutdown: Optional[_PlatformHub] = None
        with _registry_lock:
            self._hub.subscribers.discard(self._callback)
            if not self._hub.subscribers:
                self._hub.closed = True
                if _hubs.get(self._hub.hub_key) is self._hub:
                    del _hubs[self._hub.hub_key]
                hub_to_shutdown = self._hub
        if hub_to_shutdown is not None:
            await hub_to_shutdown.shutdown()


async def subscribe_desktop_release(
    redis_client: "Optional[SyncRedisLike]",
    platform: str,
    on_release: Callable[[Dict[str, Any]], None],
    *,
    subscribe_timeout: float = _SUBSCRIBE_READY_TIMEOUT_SECONDS,
) -> Optional[DesktopReleaseSubscription]:
    """订阅某桌面平台的正式发版事件；返回前会等待 Redis SUBSCRIBE 确认以消除建连/发布竞态。"""
    if redis_client is None or platform not in STRICT_DESKTOP_PLATFORMS:
        return None
    loop = asyncio.get_running_loop()
    rid = _redis_identity(redis_client)
    hub_key: _HubKey = (id(loop), rid, platform)
    with _registry_lock:
        hub = _hubs.get(hub_key)
        if hub is None or hub.closed:
            hub = _PlatformHub(hub_key, loop, redis_client, platform)
            _hubs[hub_key] = hub
        hub.subscribers.add(on_release)
        hub.ensure_started()
    subscription = DesktopReleaseSubscription(hub, on_release)
    try:
        await asyncio.wait_for(hub.subscribed_ready.wait(), timeout=subscribe_timeout)
    except asyncio.TimeoutError:
        _logger.warning(
            "Desktop release pubsub subscribe timed out platform=%s; continuing with background reconnect",
            platform,
        )
    except asyncio.CancelledError:
        await subscription.close()
        raise
    return subscription


def publish_desktop_release(
    redis_client: "Optional[SyncRedisLike]",
    platform: str,
    release: Dict[str, Any],
) -> bool:
    """在正式版发布生效后向跨进程频道与本进程订阅中心广播发版通知。

    仅在记录已通过正式版校验时发布；发布载荷不含任何敏感配置或 COS URL。
    """
    if redis_client is None or platform not in STRICT_DESKTOP_PLATFORMS:
        return False
    version = str(release.get("version") or "").strip()
    if not is_official_desktop_release_record(platform, version, release):
        return False

    notice = {
        "platform": platform,
        "version": version,
        "release_date": str(release.get("release_date") or release.get("uploaded_at") or "").strip(),
    }
    notice_json = json.dumps(notice, ensure_ascii=False)
    published = False
    publish_fn = getattr(redis_client, "publish", None)
    if callable(publish_fn):
        try:
            publish_fn(channel_for_platform(platform), notice_json)
            published = True
        except (RedisError, OSError) as exc:
            _logger.warning(
                "Desktop release Redis publish failed platform=%s version=%s: %s",
                platform,
                version,
                exc,
            )

    rid = _redis_identity(redis_client)
    with _registry_lock:
        matching_hubs = [
            hub
            for hub in _hubs.values()
            if not hub.closed and hub.platform == platform and hub.redis_id == rid
        ]
    for hub in matching_hubs:
        try:
            hub.loop.call_soon_threadsafe(hub.schedule_refresh)
            published = True
        except RuntimeError:
            pass
    return published


def active_hub_count() -> int:
    """诊断/测试用：当前进程内活跃的平台监听 hub 数量。"""
    with _registry_lock:
        return len(_hubs)


__all__ = [
    "DESKTOP_RELEASE_EVENT_TYPE",
    "DesktopReleaseDeliveryState",
    "DesktopReleaseSubscription",
    "REASON_CONNECT_SNAPSHOT",
    "REASON_RELEASE_PUBLISHED",
    "active_hub_count",
    "build_desktop_release_event",
    "channel_for_platform",
    "format_desktop_release_sse_frame",
    "publish_desktop_release",
    "subscribe_desktop_release",
]
