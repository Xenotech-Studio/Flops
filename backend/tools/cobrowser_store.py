"""Cobrowser 浏览器窗口状态的服务端持久化（对话 ↔ 窗口 双向索引）。

## 为什么需要它

内建浏览器的窗口注册表原先只活在**各台执行端 Electron 主进程的内存**里
（``FlopsDesktop/main/browserView.js`` 的 ``windows`` / ``convs`` 两个 Map），零落盘、零同步。
后果有二：

1. **跨设备不可见**：Mac 与 XENO-PC 同一对话，各自只看得到自己那台机器的窗口。
2. **重启即失忆**：主进程一退，某对话开过哪些窗口就无从得知。

本模块把窗口记录搬到 Redis，作为**跨设备可见 + 可恢复**的那一份状态。

## 存储模型

窗口记录的权威副本存在 ``win`` 键上；``conv`` / ``exec`` 键是纯索引（Set of window_id），
避免同一条记录在多个对话下重复落地、进而不一致：

- ``cobrowser:win:{uid}:{wid}``   → JSON 窗口记录（权威）
- ``cobrowser:conv:{uid}:{cid}``  → Set[window_id]：该对话 owner + shared 的窗口（对话 → 窗口）
- ``cobrowser:exec:{uid}:{eid}``  → Set[window_id]：该执行端上的窗口（执行端重启时全量对账）

``window_id`` 由执行端侧命名空间化为 ``{executor_id}:{本机 win-N}``——主进程内的序号是 per-process
的，两台机器都会产出 ``win-1``，不做前缀就会在服务端互相踩踏。

## 生命周期

记录带 30 天 TTL，每次写入刷新。窗口关闭 / 对话删除时显式删除；执行端重启时用
:func:`replace_executor_windows` 全量对账，把该执行端上已不存在的窗口一次性清掉
（避免主进程被 kill 时来不及上报造成的悬挂记录）。

## 与 per-conversation 分区的关系（重要，别误解）

窗口按 owner 对话落在 ``persist:flopsbrowser:{convId}`` 分区，那是**执行端本机磁盘**上的
cookie/localStorage。本模块同步的只是"这个对话开过哪些窗口（URL/标题/归属）"这层**元数据**，
**不是登录态**。因此：同机重启恢复窗口 → 分区还在 → 登录态保留；换一台设备看到同一条记录并在
那台机器上打开 → 那是另一份分区，需要重新登录。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# 记录 TTL：窗口是易失资源，30 天没有任何更新即可认为不再有意义。每次写入刷新。
TTL_SECONDS = 30 * 24 * 3600

# 单对话窗口数上限：防御异常执行端把注册表刷爆（正常用法远低于此）。
MAX_WINDOWS_PER_CONV = 200

_ALLOWED_FIELDS = (
    "window_id",
    "executor_id",
    "owner_conversation_id",
    "shared_with",
    "url",
    "title",
    "passive",
    "created_at",
    "updated_at",
)


def _win_key(user_id: str, window_id: str) -> str:
    return f"cobrowser:win:{user_id}:{window_id}"


def _conv_key(user_id: str, conversation_id: str) -> str:
    return f"cobrowser:conv:{user_id}:{conversation_id}"


def _exec_key(user_id: str, executor_id: str) -> str:
    return f"cobrowser:exec:{user_id}:{executor_id}"


def _s(v: Any) -> str:
    """规整成字符串。

    **必须处理 bytes**：``redis_client_user`` 是 ``decode_responses=False``
    （见 backend/user_system/user_apis.py），``smembers`` 拿回来的是 ``set[bytes]``。
    直接 ``str(b"win-1")`` 会得到字面量 ``"b'win-1'"``，索引从此对不上。
    """
    if isinstance(v, (bytes, bytearray)):
        try:
            v = v.decode("utf-8")
        except Exception:  # noqa: BLE001
            return ""
    return str(v or "").strip()


def _conv_ids_of(rec: Dict[str, Any]) -> List[str]:
    """记录涉及的全部对话 id（owner + sharedWith），用于维护 conv 索引。"""
    out: List[str] = []
    owner = _s(rec.get("owner_conversation_id"))
    if owner:
        out.append(owner)
    for c in rec.get("shared_with") or []:
        cid = _s(c)
        if cid and cid not in out:
            out.append(cid)
    return out


def normalize_record(raw: Dict[str, Any], *, executor_id: str) -> Optional[Dict[str, Any]]:
    """把执行端上报的原始条目规整成存储记录；window_id/owner 缺失则丢弃。

    ``window_id`` 必须已由执行端命名空间化（``{executor_id}:{win-N}``）；这里再兜一层，
    没有前缀的补上，避免不同机器的 ``win-1`` 互相覆盖。
    """
    if not isinstance(raw, dict):
        return None
    wid = _s(raw.get("window_id"))
    owner = _s(raw.get("owner_conversation_id"))
    if not wid or not owner:
        return None
    eid = _s(raw.get("executor_id")) or _s(executor_id)
    if eid and not wid.startswith(f"{eid}:"):
        wid = f"{eid}:{wid}"
    shared = []
    for c in raw.get("shared_with") or []:
        cid = _s(c)
        if cid and cid != owner and cid not in shared:
            shared.append(cid)
    return {
        "window_id": wid,
        "executor_id": eid,
        "owner_conversation_id": owner,
        "shared_with": shared,
        "url": _s(raw.get("url"))[:2048],
        "title": _s(raw.get("title"))[:512],
        "passive": bool(raw.get("passive")),
        "created_at": int(raw.get("created_at") or 0),
        "updated_at": int(raw.get("updated_at") or 0),
    }


def _load_record(redis_client, user_id: str, window_id: str) -> Optional[Dict[str, Any]]:
    try:
        raw = redis_client.get(_win_key(user_id, window_id))
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        rec = json.loads(raw)
        return rec if isinstance(rec, dict) else None
    except Exception:  # noqa: BLE001
        return None


def upsert_windows(
    redis_client,
    user_id: str,
    executor_id: str,
    records: Iterable[Dict[str, Any]],
) -> int:
    """写入/更新窗口记录，并同步维护 conv / exec 两个索引。

    索引维护的关键点：一条记录的对话集合（owner + sharedWith）**会变**（share/unshare）。
    因此每次写入都要拿旧记录的对话集合与新集合做差，从不再引用它的对话索引里摘掉——
    否则 unshare 之后那个对话仍会查出这个窗口。
    """
    if not redis_client or not _s(user_id):
        return 0
    n = 0
    for raw in records or []:
        rec = normalize_record(raw, executor_id=executor_id)
        if not rec:
            continue
        wid = rec["window_id"]
        old = _load_record(redis_client, user_id, wid)
        old_convs = set(_conv_ids_of(old)) if old else set()
        new_convs = set(_conv_ids_of(rec))
        if old and not rec.get("created_at"):
            rec["created_at"] = int(old.get("created_at") or 0)
        try:
            pipe = redis_client.pipeline()
            pipe.set(_win_key(user_id, wid), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
            for cid in new_convs - old_convs:
                pipe.sadd(_conv_key(user_id, cid), wid)
                pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
            for cid in old_convs - new_convs:
                pipe.srem(_conv_key(user_id, cid), wid)
            for cid in new_convs & old_convs:
                pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
            eid = rec.get("executor_id") or ""
            if eid:
                pipe.sadd(_exec_key(user_id, eid), wid)
                pipe.expire(_exec_key(user_id, eid), TTL_SECONDS)
            pipe.execute()
            n += 1
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser upsert window %s failed", wid)
    return n


def remove_windows(redis_client, user_id: str, window_ids: Iterable[str]) -> int:
    """删除窗口记录并从所有索引里摘除（窗口关闭 / 执行端对账）。"""
    if not redis_client or not _s(user_id):
        return 0
    n = 0
    for raw_wid in window_ids or []:
        wid = _s(raw_wid)
        if not wid:
            continue
        rec = _load_record(redis_client, user_id, wid)
        try:
            pipe = redis_client.pipeline()
            pipe.delete(_win_key(user_id, wid))
            for cid in _conv_ids_of(rec) if rec else []:
                pipe.srem(_conv_key(user_id, cid), wid)
            eid = _s((rec or {}).get("executor_id"))
            if eid:
                pipe.srem(_exec_key(user_id, eid), wid)
            pipe.execute()
            n += 1
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser remove window %s failed", wid)
    return n


def list_conversation_windows(redis_client, user_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    """对话 → 窗口。返回按 created_at 升序的记录列表；悬挂索引顺手清理。"""
    if not redis_client or not _s(user_id) or not _s(conversation_id):
        return []
    ckey = _conv_key(user_id, conversation_id)
    try:
        wids = [_s(w) for w in (redis_client.smembers(ckey) or [])]
    except Exception:  # noqa: BLE001
        return []
    wids = [w for w in wids if w][:MAX_WINDOWS_PER_CONV]
    out: List[Dict[str, Any]] = []
    stale: List[str] = []
    for wid in wids:
        rec = _load_record(redis_client, user_id, wid)
        if rec:
            out.append(rec)
        else:
            # win 键已 TTL 过期而索引还在 → 顺手摘掉，避免索引无限累积。
            stale.append(wid)
    if stale:
        try:
            redis_client.srem(ckey, *stale)
        except Exception:  # noqa: BLE001
            pass
    out.sort(key=lambda r: (int(r.get("created_at") or 0), _s(r.get("window_id"))))
    return out


def get_window(redis_client, user_id: str, window_id: str) -> Optional[Dict[str, Any]]:
    """窗口 → 对话（反查）：返回记录本身，含 owner_conversation_id / shared_with。"""
    if not redis_client or not _s(user_id) or not _s(window_id):
        return None
    return _load_record(redis_client, user_id, _s(window_id))


def clear_conversation(redis_client, user_id: str, conversation_id: str) -> int:
    """对话永久删除：把**只属于该对话**的窗口记录删掉；被其它对话共享的只摘引用。"""
    if not redis_client or not _s(user_id) or not _s(conversation_id):
        return 0
    cid = _s(conversation_id)
    ckey = _conv_key(user_id, cid)
    try:
        wids = [_s(w) for w in (redis_client.smembers(ckey) or []) if _s(w)]
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for wid in wids:
        rec = _load_record(redis_client, user_id, wid)
        if not rec:
            continue
        others = [c for c in _conv_ids_of(rec) if c != cid]
        if not others:
            remove_windows(redis_client, user_id, [wid])
            n += 1
            continue
        # 还被别的对话引用：只把本对话从记录里摘掉，窗口本身留着。
        if _s(rec.get("owner_conversation_id")) == cid:
            rec["owner_conversation_id"] = others[0]
            rec["shared_with"] = [c for c in others[1:]]
        else:
            rec["shared_with"] = [c for c in (rec.get("shared_with") or []) if _s(c) != cid]
        try:
            pipe = redis_client.pipeline()
            pipe.set(_win_key(user_id, wid), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
            pipe.srem(ckey, wid)
            pipe.execute()
            n += 1
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser clear conv %s window %s failed", cid, wid)
    try:
        redis_client.delete(ckey)
    except Exception:  # noqa: BLE001
        pass
    return n


def replace_executor_windows(
    redis_client,
    user_id: str,
    executor_id: str,
    records: Iterable[Dict[str, Any]],
) -> Dict[str, int]:
    """执行端启动/重连时的全量对账：上报当前真实存活的窗口，服务端把该执行端名下多余的记录清掉。

    解决"主进程被 kill 来不及上报关闭"留下的悬挂记录。注意只影响**该 executor** 名下的窗口，
    其它设备的记录不受影响。
    """
    eid = _s(executor_id)
    if not redis_client or not _s(user_id) or not eid:
        return {"upserted": 0, "removed": 0}
    normalized = [r for r in (normalize_record(x, executor_id=eid) for x in (records or [])) if r]
    alive = {r["window_id"] for r in normalized}
    try:
        known = {_s(w) for w in (redis_client.smembers(_exec_key(user_id, eid)) or []) if _s(w)}
    except Exception:  # noqa: BLE001
        known = set()
    upserted = upsert_windows(redis_client, user_id, eid, normalized)
    removed = remove_windows(redis_client, user_id, list(known - alive))
    return {"upserted": upserted, "removed": removed}


__all__ = [
    "TTL_SECONDS",
    "MAX_WINDOWS_PER_CONV",
    "normalize_record",
    "upsert_windows",
    "remove_windows",
    "list_conversation_windows",
    "get_window",
    "clear_conversation",
    "replace_executor_windows",
]
