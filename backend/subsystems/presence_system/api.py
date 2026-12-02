"""设备 presence —— 账户下每台设备一条**独立 Redis key**的在线目录。

数据模型（db=7 / redis_client_user）
------------------------------------
  flops:presence:{user_id}:{device_id}   STRING → JSON 记录

每台设备一条独立 key（不再是一张聚合 HASH）。列目录时按 SCAN ``flops:presence:{user_id}:*``
游标遍历再逐 key GET —— SCAN 非阻塞、增量式，不会像 KEYS 那样钉死 Redis。单设备存取
（ping/leave/load）直接命中该设备的 key，O(1)。

一条记录聚合了 beacon presence 本体与 APNs 字段：

  device_id, platform, device_name, state,            # presence 本体
  broadcast_mode,                                      # 播报开关 flag（仅 Mobile 上报；见 ping()）
  last_seen_ts, first_seen_ts, app_version,           # 时间戳 / 版本
  identifier_for_vendor,                               # iOS 同机 dev/prod 去重
  apns_token, apns_env, apns_topic, apns_token_ts      # APNs 字段（nullable，仅 iOS）

APNs 字段由 common/push_apns.py 的注册流程 merge 进同一条记录（keyed by device_id，见
:func:`merge_apns_fields`）——注册只碰 apns_*，不覆盖 presence 本体；ping 只碰 presence 本体，
不覆盖 apns_*。两侧读-改-写同一条 key，互不踩踏（单实例假设下无并发写竞争）。

核心语义：**在线判据是 state 字段，不再靠 Redis TTL**
-------------------------------------------------------
  - 设备 open        → :func:`ping`：state=online，每 30s 刷新 last_seen_ts；
  - 设备 close/后台  → :func:`leave`：state=offline（**不删 key**，记录留作持久身份）；
  - 设备再也不来     → last_seen 过 _STALE_PRUNE_MS 时读表顺手 DEL 其 key；每条 key 另有
                       _KEY_TTL_SECONDS 的 TTL 兜底清僵尸（每次写用 SET ex 刷新，只要设备
                       还在活动就不过期）。

在线 = ``state==online`` 且 ``last_seen`` 在 _ONLINE_STALE_SECONDS 内 —— 心跳停了却没干净 leave
的「半僵尸」按超时判 offline（见 :func:`is_online`）。remote_mic /phones 因此 SCAN 一圈逐 key GET
就能按 state + apns_token 算出 online / wakeable / offline（见 routers/remote_mic.py）。

APNs 推送抑制也读本表：``common/push_apns.py`` 的 push_event 用 :func:`list_live_devices` 查「有没有
在线 iOS 设备」，有则视作前台可达、压掉 APNs（旧的用户级 ``flops:apns:presence`` 字符串已废弃删除）。

本模块所有 Redis 函数**同步**，端点里用 ``asyncio.to_thread`` 包一层，避免同步 redis-py 钉死
事件循环（本项目卡死事故的经典成因）。
"""
from __future__ import annotations

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple, cast

from fastapi import APIRouter, Body, Depends, HTTPException


if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

logger = logging.getLogger(__name__)

router = APIRouter()

_PRESENCE_KEY_PREFIX = "flops:presence:"

# 列目录用 SCAN match=flops:presence:{user_id}:* 游标遍历；count 给大点减少往返（SCAN 的 count 只是
# 每次迭代的提示量，非阻塞，安全）。读正文按批 MGET，避免逐键 N+1 往返。
_SCAN_COUNT = 500
_MGET_BATCH_SIZE = 500

# 客户端每 30s 心跳一次，留 2.5 拍容差：state=online 但 last_seen 超过此阈值即判「半僵尸」→ offline
# （心跳停了但没干净 leave，如进程被挂起/强杀）。漏一两拍（网络抖动 / 后台 tab 定时器被节流）不掉线。
_ONLINE_STALE_SECONDS = 75

# 每条 presence key 的内存兜底 TTL（每次写用 SET ex 刷新）：只要设备在心跳就不过期；设备彻底不来
# 满 7 天其 key 自然过期消失（僵尸回收）。这不是在线判据，纯内存优化。
_KEY_TTL_SECONDS = 7 * 24 * 3600

# 单条记录惰性剔除阈值：最近活动（last_seen / apns_token_ts 取大者）早于此的记录，读表时顺手 DEL 其 key。
# 收掉久未回来的设备（Android 重装换 UUID 的幽灵条目、换机后再不打开的旧手机），避免菜单堆积。
_STALE_PRUNE_MS = 30 * 24 * 3600 * 1000

VALID_PLATFORMS = {"ios", "android", "desktop", "web"}
_DEVICE_ID_MAX_LEN = 128
_DEVICE_NAME_MAX_LEN = 128


def _redis() -> "SyncRedisLike":
    r = redis_clients.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return r


def _presence_key(user_id: str, device_id: str) -> str:
    return f"{_PRESENCE_KEY_PREFIX}{user_id}:{device_id}"


def _scan_device_keys(r: "SyncRedisLike", user_id: str) -> List[Any]:
    """SCAN 出该用户所有 presence key（``flops:presence:{user_id}:*``）。返回 key 列表（可能是 bytes，
    直接回传给 r.get/r.set/r.delete 即可，无需解码）。SCAN 游标式增量遍历，不阻塞 Redis。"""
    pattern = f"{_PRESENCE_KEY_PREFIX}{user_id}:*"
    try:
        return list(r.scan_iter(match=pattern, count=_SCAN_COUNT))
    except Exception:
        return []


def _save_record(r: "SyncRedisLike", user_id: str, device_id: str, rec: Dict[str, Any]) -> None:
    """写一台设备记录 = SET 其独立 key，并用 ex 刷新 _KEY_TTL_SECONDS 兜底 TTL（每次写刷新，只要设备
    在活动就不过期）。ping/leave/merge 都经此落库。SET 带 ex 保证 key 永远不会变成无 TTL 的持久键。"""
    r.set(
        _presence_key(user_id, device_id),
        json.dumps(rec, ensure_ascii=False),
        ex=_KEY_TTL_SECONDS,
    )


def _normalize_device_id(raw: Any) -> str:
    """device_id 是纯客户端输入，用作 presence key 的 ``:{device_id}`` 段 —— 校验形态防注入/越界。

    形态约定 ``{platform}_{uuid}``（Desktop 复用 executor 的 ``dev_<uuid>``）。这里只做最小校验
    （非空、长度、无冒号/空白）。冒号是 key 段分隔符，出现即会撑破 ``flops:presence:{user}:{dev}``
    的结构（多长一段、污染 SCAN 匹配），必须拒绝；不强求 uuid 合法，客户端自负其唯一性。"""
    s = str(raw or "").strip()
    if not s or len(s) > _DEVICE_ID_MAX_LEN:
        return ""
    # 换行/空白会污染 SSE 帧与日志；冒号是 key 段分隔符，一并拒绝保持形态干净。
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
        return cast(Dict[str, Any], rec) if isinstance(rec, dict) else None
    except Exception:
        return None


def _last_activity_ms(rec: Dict[str, Any]) -> int:
    """最近一次「见到」这台设备的时刻：beacon 心跳与 APNs 注册取大者。惰性剔除据此判 30 天窗口，
    避免只走 APNs（beacon 从未 ping）的后台 iOS 被 last_seen_ts=0 误剔。"""
    return max(int(rec.get("last_seen_ts") or 0), int(rec.get("apns_token_ts") or 0))


def is_online(rec: Optional[Dict[str, Any]], now_ms: Optional[int] = None) -> bool:
    """在线判据：state==online 且 last_seen 未超时。remote_mic /phones 直接调它算 availability。"""
    if not rec or (rec.get("state") or "") != "online":
        return False
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    return now_ms - int(rec.get("last_seen_ts") or 0) <= _ONLINE_STALE_SECONDS * 1000


# ── 同步 Redis 存取（供端点 to_thread 调用，也供 remote_mic / push_apns 直接 import）──────────

def load_record(r: "Optional[SyncRedisLike]", user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    """读一台设备的**原始**记录（不判在线态），不存在 / 坏掉返回 None。

    给需要 apns_token 等字段的调用方（push_apns merge / remote_mic 唤醒寻址）用。归属由 key 里的
    user_id 段保证（别的用户拿不到这条 key）。要「只要在线记录」的判据见 :func:`load_device`。"""
    if r is None or not user_id or not device_id:
        return None
    try:
        raw = r.get(_presence_key(user_id, device_id))
    except Exception:
        return None
    return _decode(raw)


def ping(
    r: "SyncRedisLike",
    user_id: str,
    *,
    device_id: str,
    platform: str,
    device_name: str = "",
    state: str = "",
    identifier_for_vendor: str = "",
    app_version: str = "",
    broadcast_mode: Optional[bool] = None,
) -> Dict[str, Any]:
    """upsert 一台设备的 presence 本体并置 state=online。返回落库后的完整记录。

    ping == 「此刻可达」（前台 / app 开着 / tab 可见；四端只在可达时才心跳），故一律 state=online。
    读-改-写：先读既有记录，**保留 apns_* 与 first_seen_ts**，只更新 presence 本体字段。客户端上报的
    细粒度焦点态（foreground/focused/visible/hidden…）存进 focus 字段（信息位，不参与在线判定）。

    device_name / identifier_for_vendor / app_version / broadcast_mode 只在本次带值时才写入 ——
    真·merge 语义，允许「只更 broadcast_mode」的轻量 ping（Mobile 切播报开关时顺带打一发）不误清设备名。
    broadcast_mode 是设备级「播报开关是否打开」flag（仅 Mobile 上报），**不代表播报正在进行**（那是实时 WS 态）。"""
    now_ms = int(time.time() * 1000)
    prev = load_record(r, user_id, device_id) or {}
    first_seen = int(prev.get("first_seen_ts") or 0) or now_ms

    rec: Dict[str, Any] = dict(prev)  # 承接 apns_* 等已有字段，避免被本次 ping 覆盖丢失
    rec.update({
        "device_id": device_id,
        "platform": platform,
        "state": "online",
        "last_seen_ts": now_ms,
        "first_seen_ts": first_seen,
    })
    dn = (device_name or "").strip()[:_DEVICE_NAME_MAX_LEN]
    if dn:  # 空名不覆盖：只更 broadcast_mode 的轻量 ping 不带名，保留既有 device_name
        rec["device_name"] = dn
    focus = (state or "").strip().lower()[:32]
    if focus:
        rec["focus"] = focus
    idfv = (identifier_for_vendor or "").strip()
    if idfv:
        rec["identifier_for_vendor"] = idfv
    av = (app_version or "").strip()
    if av:
        rec["app_version"] = av[:64]
    if broadcast_mode is not None:  # 仅在本次带值时写；bool(False) 也要落库，故判 is not None 而非 truthy
        rec["broadcast_mode"] = bool(broadcast_mode)

    try:
        _save_record(r, user_id, device_id, rec)
    except Exception as e:
        logger.warning("[presence] ping save failed user=%s dev=%s: %s", user_id, device_id, e)
    return rec


def leave(r: "SyncRedisLike", user_id: str, device_id: str) -> None:
    """干净下线：state=offline（**不删 key**，记录留作持久身份）。无既有记录则 no-op。

    下线 ≠ 设备消失 —— 移动端转后台 / 关页 / 登出都走这里，保留记录才能让离线设备在 /phones 继续
    显示（iOS 靠 apns_token 标 wakeable，Android 标 offline）。顺手刷 last_seen_ts（一次干净的
    「最近见到」）与 key TTL；久未回来的条目由读表时按 _STALE_PRUNE_MS 惰性剔除。"""
    rec = load_record(r, user_id, device_id)
    if not rec:
        return
    rec["state"] = "offline"
    rec["last_seen_ts"] = int(time.time() * 1000)
    try:
        _save_record(r, user_id, device_id, rec)
    except Exception:
        pass


def merge_apns_fields(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    device_id: str,
    *,
    apns_token: str,
    apns_env: str,
    apns_topic: str = "",
    device_name: str = "",
    identifier_for_vendor: str = "",
) -> Dict[str, Any]:
    """把 APNs 注册字段 merge 进 presence 记录（keyed by device_id），**不覆盖 presence 本体**。

    common/push_apns.py 的 token 注册流程调它。记录不存在时（token 早于首个 beacon ping）新建一条
    最小 iOS 记录：platform=ios、state 缺省（→ 视作离线，/phones 标 wakeable）。device_name /
    identifier_for_vendor 仅在 beacon 尚未写过时补上（beacon 每拍刷新，更权威）。"""
    now_ms = int(time.time() * 1000)
    rec = load_record(r, user_id, device_id) or {}
    if not rec:
        rec = {"device_id": device_id, "platform": "ios", "first_seen_ts": now_ms}
    rec["apns_token"] = apns_token
    rec["apns_env"] = apns_env
    if apns_topic:
        rec["apns_topic"] = apns_topic
    rec["apns_token_ts"] = now_ms
    dn = (device_name or "").strip()
    if dn and not rec.get("device_name"):
        rec["device_name"] = dn[:_DEVICE_NAME_MAX_LEN]
    idfv = (identifier_for_vendor or "").strip()
    if idfv and not rec.get("identifier_for_vendor"):
        rec["identifier_for_vendor"] = idfv
    rec.setdefault("first_seen_ts", now_ms)
    try:
        _save_record(cast("SyncRedisLike", r), user_id, device_id, rec)
    except Exception as e:
        logger.warning("[presence] apns merge failed user=%s dev=%s: %s", user_id, device_id, e)
    return rec


def clear_apns_token(r: "Optional[SyncRedisLike]", user_id: str, apns_token: str) -> int:
    """APNs 返回 410/Unregistered 时清掉对应记录的 apns_* 字段（**保留 presence 本体**）。

    SCAN 该用户所有 presence key，按 apns_token 反查命中那条，抹掉
    apns_token/apns_env/apns_topic/apns_token_ts 后 SET 回去。返回清理的记录数（0/1）。"""
    if r is None or not user_id or not apns_token:
        return 0
    for key in _scan_device_keys(r, user_id):
        try:
            raw = r.get(key)
        except Exception:
            continue
        rec = _decode(raw)
        if not rec or (rec.get("apns_token") or "").strip() != apns_token:
            continue
        for k in ("apns_token", "apns_env", "apns_topic", "apns_token_ts"):
            rec.pop(k, None)
        try:
            r.set(key, json.dumps(rec, ensure_ascii=False), ex=_KEY_TTL_SECONDS)
        except Exception:
            pass
        return 1
    return 0


def _mget_device_values(r: "SyncRedisLike", keys: List[Any]) -> List[Any]:
    """按批 MGET 读取设备记录正文；客户端未实现 mget 或单批失败时回退逐键 GET。"""
    if not keys:
        return []
    out: List[Any] = []
    has_mget = hasattr(r, "mget")
    for offset in range(0, len(keys), _MGET_BATCH_SIZE):
        batch = keys[offset : offset + _MGET_BATCH_SIZE]
        if has_mget:
            try:
                raw_batch = r.mget(batch)
                if raw_batch is not None:
                    out.extend(cast(List[Any], list(raw_batch)))
                    continue
            except Exception:
                pass
        for key in batch:
            try:
                out.append(r.get(key))
            except Exception:
                out.append(None)
    return out


def _prune_unchanged_stale_keys(
    r: "SyncRedisLike", stale_entries: List[Tuple[Any, Any]]
) -> None:
    """仅当键内容仍与读到的旧值一致时才惰性删除，避免并发 ping / APNs 注册写入被误删。"""
    if not stale_entries:
        return
    if not hasattr(r, "pipeline"):
        try:
            r.delete(*(key for key, _raw in stale_entries))
        except Exception:
            pass
        return
    for key, expected_raw in stale_entries:
        pipe = r.pipeline()
        try:
            pipe.watch(key)
            current = pipe.get(key)
            if current != expected_raw:
                pipe.unwatch()
                continue
            pipe.multi()
            pipe.delete(key)
            pipe.execute()
        except Exception:
            # WatchError（并发写入胜出）或瞬时异常：保守跳过，绝不覆盖新写入
            pass
        finally:
            try:
                pipe.reset()
            except Exception:
                pass


def _list_devices(
    r: "Optional[SyncRedisLike]", user_id: str, platforms: Optional[Set[str]], online_only: bool
) -> List[Dict[str, Any]]:
    """SCAN 该用户所有 presence key 后按批 MGET → 解码 + 惰性剔除超期/坏 key + 按 platform / 在线态过滤，
    按最近活跃降序。

    惰性剔除（prune-on-read）：最近活动早于 _STALE_PRUNE_MS 的记录（含解码失败的非空坏 key）经
    WATCH+比对原值后 DEL（best-effort，并发新写入胜出不被误删）；SCAN 与 MGET 间已自然过期消失的
    缺失键直接跳过。online_only=True 时只留在线（:func:`is_online`）。"""
    if r is None or not user_id:
        return []
    keys = list(dict.fromkeys(_scan_device_keys(r, user_id)))
    if not keys:
        return []
    now_ms = int(time.time() * 1000)
    out: List[Dict[str, Any]] = []
    stale_entries: List[Tuple[Any, Any]] = []
    for key, raw in zip(keys, _mget_device_values(r, keys)):
        if raw is None:
            continue
        rec = _decode(raw)
        if not rec:
            stale_entries.append((key, raw))
            continue
        if now_ms - _last_activity_ms(rec) > _STALE_PRUNE_MS:
            stale_entries.append((key, raw))
            continue
        if platforms is not None and (rec.get("platform") or "") not in platforms:
            continue
        if online_only and not is_online(rec, now_ms):
            continue
        out.append(rec)
    if stale_entries:
        _prune_unchanged_stale_keys(r, stale_entries)
    out.sort(key=lambda d: int(d.get("last_seen_ts") or 0), reverse=True)
    return out


def list_live_devices(r: "Optional[SyncRedisLike]", user_id: str, platforms: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """列出该用户所有**在线**设备（state=online 且 last_seen 未超时），可按 platform 过滤。"""
    return _list_devices(r, user_id, platforms, online_only=True)


def list_known_devices(r: "Optional[SyncRedisLike]", user_id: str, platforms: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """列出该用户所有**已知**设备（在线 + 离线，无 state 过滤），可按 platform 过滤。

    remote_mic /phones 用它一次拿全 ios/android 设备，再按各条 state + apns_token 算 availability。"""
    return _list_devices(r, user_id, platforms, online_only=False)


def load_device(r: "Optional[SyncRedisLike]", user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    """读一台**在线**设备记录（state=online 且未超时），否则 None。

    remote_mic invite 用它判「目标此刻在线？→ 走 inbox SSE 定向；否则看 apns_token 唤醒」。"""
    rec = load_record(r, user_id, device_id)
    return rec if is_online(rec) else None


def owns_device(r: "Optional[SyncRedisLike]", user_id: str, device_id: str) -> bool:
    """该 device_id 是否属于此用户（此设备的 presence key 存在）。remote_mic invite 归属校验用 ——
    即便设备当前离线（state=offline），记录仍在即算「他的设备」（iOS 可能可 APNs 唤醒）。"""
    if r is None or not user_id or not device_id:
        return False
    try:
        return bool(r.exists(_presence_key(user_id, device_id)))
    except Exception:
        return False


# ── 路由 ──────────────────────────────────────────────────────────────────────

@router.post("/api/beacon/ping")
async def beacon_ping(
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """心跳 + 登记（同一幂等调用）。客户端每 ~30s 打一次；转后台/关页改走 /leave 置 offline。"""
    device_id = _normalize_device_id(body.get("device_id"))
    if not device_id:
        raise HTTPException(status_code=400, detail="invalid device_id")
    platform = str(body.get("platform") or "").strip().lower()
    if platform not in VALID_PLATFORMS:
        raise HTTPException(status_code=400, detail=f"platform must be one of {sorted(VALID_PLATFORMS)}")

    bm = body.get("broadcast_mode")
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
        broadcast_mode=bm if isinstance(bm, bool) else None,  # 可选 flag：非 bool（含缺省）→ None 不触碰该字段
    )
    return {"ok": True, "device": rec}


@router.post("/api/beacon/leave")
async def beacon_leave(
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """干净下线（app 退出 / tab 关闭 / 移动端转后台）：置 state=offline，不删记录。"""
    device_id = _normalize_device_id(body.get("device_id"))
    if not device_id:
        raise HTTPException(status_code=400, detail="invalid device_id")
    r = _redis()
    await asyncio.to_thread(leave, r, user_id, device_id)
    return {"ok": True}


@router.get("/api/beacon/devices")
async def beacon_devices(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """通用设备目录：当前账户所有**在线**设备（四端）。remote_mic 另有专用 /phones（只列手机
    并按 apns_token 补 wakeable/offline）；本端点面向调试与未来跨端功能。"""
    r = _redis()
    devices = await asyncio.to_thread(list_live_devices, r, user_id, None)
    return {"devices": devices}
