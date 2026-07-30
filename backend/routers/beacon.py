"""设备信标（Beacon）—— 账户下每台设备的实时在线目录，**独立于推送系统**。

「有 session 即上报」：设备周期性 POST /api/beacon/ping 刷新一条带 TTL 的记录；
记录还活着 == 设备在线（inbox SSE 可达）。四端统一（iOS / Android / Desktop / Web），
设备级粒度（device_id = ``{platform}_{uuid}``），不依赖 APNs / FCM / 通知权限 —— 客户端
只在「此刻可达」（前台 / app 开着 / tab 可见）时才心跳，所以记录存在即代表可即时送达。

与旧的 ``flops:apns:presence``（用户级 foreground/background、用来压 APNs 推送）**并列共存**，
后者一行不动：beacon 是并列的新系统，不是它的替代命名。remote_mic 的 /phones 与 /invite
改以本系统为数据源（见 routers/remote_mic.py），Android 因此自动进设备列表。

数据模型（db=7 / redis_client_user）
------------------------------------
  flops:beacon:index:{user_id}          SET of device_id —— **归属判据**（无 TTL，和
                                        local_executors:{uid} 同构）
  flops:beacon:device:{user_id}:{did}   JSON 记录，TTL=_ONLINE_TTL_SECONDS —— **在线判据**
  flops:beacon:known:{user_id}          HASH field=device_id→JSON meta，**无 TTL** ——
                                        **存在判据**（「这台设备曾经上报过」的持久身份）

在线靠 Redis TTL 自动过期，**无需 sweeper**（executor 那套 grace-ZSET 是为对账僵尸后台任务，
beacon 没这负担）。index SET 允许与现实漂移 —— :func:`list_live_devices` 跳过记录已过期的
成员（同 tools/executor_directory.list_owned_devices 的口径）；干净下线（leave）时 SREM。

known HASH 是给**离线设备**的持久兜底：device 记录一过期就没了，Android **又没有 APNs token**
（iOS 靠 ``flops:apns:tokens`` 注册表在离线后仍能被 remote_mic /phones 捞出来标 offline/wakeable，
Android 没这层），一旦 beacon TTL 到点，Android 会从 /phones 里**彻底消失**。known 就是 Android
对齐 iOS APNs 注册表的「持久设备身份」来源：每次 ping upsert（无 TTL），/phones 在 live+APNs 之后
合并它，把离线设备补进列表标 offline。与 APNs 注册表同为 per-user HASH（形态刻意对齐）。
增长兜底：Android device_id 是客户端 AsyncStorage 里的 UUID，**重装即重生**且不带
identifier_for_vendor（无从去重），故 :func:`list_known_devices` 按 _KNOWN_STALE_MS 惰性剔除长期
未见的条目（prune-on-read，同 list_live_devices 顺手 SREM 的口径），避免重装残留幽灵条目堆积。

本模块所有 Redis 函数**同步**，端点里用 ``asyncio.to_thread`` 包一层，避免同步 redis-py
钉死事件循环（本项目卡死事故的经典成因）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException

import app_state

logger = logging.getLogger(__name__)

router = APIRouter()
get_current_user_id = app_state.get_current_user_id

_INDEX_KEY_PREFIX = "flops:beacon:index:"
_DEVICE_KEY_PREFIX = "flops:beacon:device:"
_KNOWN_KEY_PREFIX = "flops:beacon:known:"

# 客户端每 30s 心跳一次，留 2.5 拍容差：漏一两拍（网络抖动 / 后台 tab 定时器被节流）不掉线，
# 但真正走掉的设备最迟 75s 后自动从在线集合消失。
_ONLINE_TTL_SECONDS = 75

# known（持久设备身份）惰性剔除阈值：超过此时长没再心跳的设备，从 known HASH 里清掉（不再进
# /phones 离线列表）。与 remote_mic._TOKEN_STALE_MS 同值（30 天）—— iOS 那边 token 早于此判 offline，
# 这里对 Android 取同一「近期用过」窗口，久未打开的手机不再占着菜单。
_KNOWN_STALE_MS = 30 * 24 * 3600 * 1000

VALID_PLATFORMS = {"ios", "android", "desktop", "web"}
# state 是信息位（未来焦点态用），不参与在线判定 —— 存什么都行，只做长度与白名单软校验。
_KNOWN_STATES = {
    "foreground", "background", "focused", "blurred", "visible", "hidden", "active",
}
_DEVICE_ID_MAX_LEN = 128
_DEVICE_NAME_MAX_LEN = 128


def _redis():
    r = app_state.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return r


def _index_key(user_id: str) -> str:
    return f"{_INDEX_KEY_PREFIX}{user_id}"


def _device_key(user_id: str, device_id: str) -> str:
    return f"{_DEVICE_KEY_PREFIX}{user_id}:{device_id}"


def _known_key(user_id: str) -> str:
    return f"{_KNOWN_KEY_PREFIX}{user_id}"


def _normalize_device_id(raw: Any) -> str:
    """device_id 是纯客户端输入，用作 Redis key 片段 —— 校验形态防注入/越界。

    形态约定 ``{platform}_{uuid}``；这里只做最小校验（非空、长度、无冒号/空白，因为冒号是
    我们 key 的分隔符）。不强求 uuid 合法，客户端自负其唯一性。"""
    s = str(raw or "").strip()
    if not s or len(s) > _DEVICE_ID_MAX_LEN:
        return ""
    # 冒号是 device_key 的分隔符；换行/空白会污染 SSE 帧与日志。一律拒绝。
    if any(c in s for c in (":", "\n", "\r", "\t", " ")):
        return ""
    return s


def _decode(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8")
        rec = json.loads(raw)
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


# ── 同步 Redis 存取（供端点 to_thread 调用，也供 remote_mic 直接 import）───────────

def ping(
    r,
    user_id: str,
    *,
    device_id: str,
    platform: str,
    device_name: str = "",
    state: str = "",
    identifier_for_vendor: str = "",
    app_version: str = "",
) -> Dict[str, Any]:
    """upsert 一条设备记录并续 TTL，把 device_id 纳入 index。返回落库后的记录。

    保留 first_seen_ts（跨心跳不变）；last_seen_ts 每拍刷新。TTL 每拍重置为 _ONLINE_TTL_SECONDS，
    停止心跳 ≤75s 后记录自然过期 == 设备离线。"""
    now_ms = int(time.time() * 1000)
    prev = load_device(r, user_id, device_id)
    first_seen = int((prev or {}).get("first_seen_ts") or 0) or now_ms

    rec: Dict[str, Any] = {
        "device_id": device_id,
        "platform": platform,
        "device_name": (device_name or "").strip()[:_DEVICE_NAME_MAX_LEN],
        "state": (state or "").strip().lower()[:32],
        "last_seen_ts": now_ms,
        "first_seen_ts": first_seen,
    }
    idfv = (identifier_for_vendor or "").strip()
    if idfv:
        rec["identifier_for_vendor"] = idfv
    av = (app_version or "").strip()
    if av:
        rec["app_version"] = av[:64]

    try:
        r.set(_device_key(user_id, device_id), json.dumps(rec, ensure_ascii=False), ex=_ONLINE_TTL_SECONDS)
        r.sadd(_index_key(user_id), device_id)
        # 持久身份（无 TTL）：device 记录会随 TTL 过期，这条不会 —— 供离线设备在 /phones 兜底展示。
        # 去掉 ephemeral 的 state（known 只描述「这台设备是谁」，不描述「此刻什么状态」）。
        known = {k: v for k, v in rec.items() if k != "state"}
        r.hset(_known_key(user_id), device_id, json.dumps(known, ensure_ascii=False))
    except Exception as e:
        logger.warning("[beacon] ping save failed user=%s dev=%s: %s", user_id, device_id, e)
    return rec


def load_device(r, user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    """读一台确属该用户且**未过期**的设备记录；不存在 / 已过期 / 坏掉都返回 None。

    归属由 device_key 里的 user_id 保证（越权取不到别人的）；不额外查 index —— 记录本身
    的存在即在线，index 只是列举用。"""
    if r is None or not user_id or not device_id:
        return None
    try:
        raw = r.get(_device_key(user_id, device_id))
    except Exception:
        return None
    return _decode(raw)


def list_live_devices(
    r, user_id: str, platforms: Optional[set] = None
) -> List[Dict[str, Any]]:
    """列出该用户所有**在线**（记录未过期）设备，可按 platform 过滤，按最近活跃降序。

    index 里有而记录已过期的成员直接跳过 —— index 无 TTL、记录有，两者本就漂移，属正常态。
    顺手把过期成员从 index 剔除（SREM），避免长期堆积（best-effort，失败不影响返回）。"""
    if r is None or not user_id:
        return []
    try:
        members = r.smembers(_index_key(user_id)) or ()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    stale: List[str] = []
    for raw_id in members:
        device_id = raw_id.decode("utf-8") if isinstance(raw_id, (bytes, bytearray)) else str(raw_id)
        device_id = (device_id or "").strip()
        if not device_id:
            continue
        rec = load_device(r, user_id, device_id)
        if rec is None:
            stale.append(device_id)
            continue
        if platforms is not None and (rec.get("platform") or "") not in platforms:
            continue
        out.append(rec)
    if stale:
        try:
            r.srem(_index_key(user_id), *stale)
        except Exception:
            pass
    out.sort(key=lambda d: int(d.get("last_seen_ts") or 0), reverse=True)
    return out


def list_known_devices(
    r, user_id: str, platforms: Optional[set] = None
) -> List[Dict[str, Any]]:
    """列出该用户所有**已知**（曾经心跳过、持久登记、无 TTL）设备，可按 platform 过滤，按最近活跃降序。

    与 :func:`list_live_devices` 并列：live = 「此刻在线」（device 记录未过期），known = 「存在过」。
    remote_mic /phones 在 live + APNs 之后合并本集合，把离线设备（尤其无 APNs token 的 Android）补进
    列表标 offline —— 对齐 iOS 靠 APNs 注册表保持的离线可见性。

    惰性剔除：last_seen 早于 _KNOWN_STALE_MS 的条目直接 HDEL 并跳过（best-effort，失败不影响返回），
    收掉 Android 重装残留的幽灵 device_id（重装即换 UUID 且不带 idfv，无从去重）。"""
    if r is None or not user_id:
        return []
    try:
        raw = r.hgetall(_known_key(user_id)) or {}
    except Exception:
        return []
    now_ms = int(time.time() * 1000)
    out: List[Dict[str, Any]] = []
    stale_fields: List[str] = []
    for field, val in raw.items():
        device_id = field.decode("utf-8") if isinstance(field, (bytes, bytearray)) else str(field)
        rec = _decode(val)
        if not rec:
            stale_fields.append(device_id)
            continue
        if now_ms - int(rec.get("last_seen_ts") or 0) > _KNOWN_STALE_MS:
            stale_fields.append(device_id)
            continue
        if platforms is not None and (rec.get("platform") or "") not in platforms:
            continue
        out.append(rec)
    if stale_fields:
        try:
            r.hdel(_known_key(user_id), *stale_fields)
        except Exception:
            pass
    out.sort(key=lambda d: int(d.get("last_seen_ts") or 0), reverse=True)
    return out


def owns_device(r, user_id: str, device_id: str) -> bool:
    """该 device_id 是否属于此用户（在 index 里登记过）。用于 remote_mic invite 的归属校验 ——
    即便设备当前离线（记录已过期）、index 成员仍在，仍算「他的设备」（可能可 APNs 唤醒）。"""
    if r is None or not user_id or not device_id:
        return False
    try:
        return bool(r.sismember(_index_key(user_id), device_id))
    except Exception:
        return False


def leave(r, user_id: str, device_id: str) -> None:
    """干净下线：删在线记录 + 从 index 剔除。失败不抛（下线是尽力而为，TTL 兜底）。

    **不动 known HASH** —— 下线 ≠ 设备消失。移动端转后台 / 登出都走这里（客户端无从区分），保留
    known 才能让离线设备在 /phones 继续显示（同 iOS 登出/后台不注销 APNs token 的口径）；久未回来
    的条目由 list_known_devices 按 _KNOWN_STALE_MS 惰性清理。"""
    try:
        r.delete(_device_key(user_id, device_id))
        r.srem(_index_key(user_id), device_id)
    except Exception:
        pass


# ── 路由 ──────────────────────────────────────────────────────────────────────

@router.post("/api/beacon/ping")
async def beacon_ping(
    body: dict = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """心跳 + 登记（同一幂等调用）。客户端每 ~30s 打一次；转后台/关页改走 /leave 或让其自然过期。"""
    device_id = _normalize_device_id(body.get("device_id"))
    if not device_id:
        raise HTTPException(status_code=400, detail="invalid device_id")
    platform = str(body.get("platform") or "").strip().lower()
    if platform not in VALID_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"platform must be one of {sorted(VALID_PLATFORMS)}")

    r = _redis()
    rec = await asyncio.to_thread(
        ping,
        r,
        user_id,
        device_id=device_id,
        platform=platform,
        device_name=str(body.get("device_name") or ""),
        state=str(body.get("state") or ""),
        identifier_for_vendor=str(body.get("identifier_for_vendor") or ""),
        app_version=str(body.get("app_version") or ""),
    )
    return {"ok": True, "ttl": _ONLINE_TTL_SECONDS, "device": rec}


@router.post("/api/beacon/leave")
async def beacon_leave(
    body: dict = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """干净下线（app 退出 / tab 关闭 / 移动端转后台）。Web 端用 navigator.sendBeacon 调它。"""
    device_id = _normalize_device_id(body.get("device_id"))
    if not device_id:
        raise HTTPException(status_code=400, detail="invalid device_id")
    r = _redis()
    await asyncio.to_thread(leave, r, user_id, device_id)
    return {"ok": True}


@router.get("/api/beacon/devices")
async def beacon_devices(user_id: str = Depends(get_current_user_id)):
    """通用设备目录：当前账户所有在线设备（四端）。remote_mic 另有专用 /phones（只列手机
    并合并 APNs 可唤醒集）；本端点面向调试与未来跨端功能。"""
    r = _redis()
    devices = await asyncio.to_thread(list_live_devices, r, user_id, None)
    return {"devices": devices}
