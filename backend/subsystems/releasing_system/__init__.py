"""发版 / 更新：桌面、Android、CLI、资源节点。"""
from subsystems.releasing_system.desktop import (
    STRICT_DESKTOP_PLATFORMS,
    compare_desktop_versions,
    get_latest_official_release,
    is_official_desktop_release_record,
    is_official_desktop_version,
    resolve_desktop_stream_platform,
)
from subsystems.releasing_system.desktop_events import (
    DESKTOP_RELEASE_EVENT_TYPE,
    DesktopReleaseDeliveryState,
    DesktopReleaseSubscription,
    REASON_CONNECT_SNAPSHOT,
    REASON_RELEASE_PUBLISHED,
    build_desktop_release_event,
    format_desktop_release_sse_frame,
    publish_desktop_release,
    subscribe_desktop_release,
)

__all__ = [
    "DESKTOP_RELEASE_EVENT_TYPE",
    "DesktopReleaseDeliveryState",
    "DesktopReleaseSubscription",
    "REASON_CONNECT_SNAPSHOT",
    "REASON_RELEASE_PUBLISHED",
    "STRICT_DESKTOP_PLATFORMS",
    "build_desktop_release_event",
    "compare_desktop_versions",
    "format_desktop_release_sse_frame",
    "get_latest_official_release",
    "is_official_desktop_release_record",
    "is_official_desktop_version",
    "publish_desktop_release",
    "resolve_desktop_stream_platform",
    "subscribe_desktop_release",
]
