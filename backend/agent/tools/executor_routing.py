"""执行端路由 —— 「这次调用该发给哪台机器」。

从 ``server.py`` 搬出的 122 行。一个 agent 可能同时连着多台执行端（笔记本、
台式机、服务器），每次本地工具调用都要先回答：**发给谁**。

解析优先级（见 :func:`_resolve_executor_id` 与 :func:`_has_local_tool_default_target`）：

1. 调用**显式指定**了 device_id —— 按它解析，解析不到就报错而非猜
2. 会话**绑定**了某台且它在线 —— 用绑定的那台
3. 只有**一台**在线 —— 用它
4. 多台在线且没有默认目标 —— **不猜**，让上游要求用户明确

第 4 条是关键：多台在线时静默挑一台，等于让 agent 在用户没预期的机器上动手。
宁可要求明确，也不猜。

在线判定用心跳时间窗（``LOCAL_EXECUTOR_ONLINE_WINDOW_SECONDS``）而非连接状态 ——
WebSocket 断开与「机器不可用」不是一回事，短暂重连期间不该让任务全部失败。

「谁在线」（``_list_online_local_executors``）也在本模块：它既是路由的输入，
也只有路由关心它的口径（时间窗、能力过滤）。
"""
from __future__ import annotations

import json
import logging
import asyncio
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple, cast

logger = logging.getLogger(__name__)

from agent.tools.tool_defs import LOCAL_EXECUTOR_ONLINE_WINDOW_SECONDS
from agent.tools.executor_sharing import is_shared_id, list_shared_devices

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# ── late-bound server dep（由 server.py 启动时注入）──
redis_client_user: "Optional[SyncRedisLike]" = None


def _normalize_executor_token(value: Any) -> str:
    s = str(value or "").strip().casefold()
    # 高容错：忽略空格/下划线/连字符等分隔符，同时保留中文等 Unicode 字符避免中文备注归约成空串误匹配
    return re.sub(r"[\W_]+", "", s)


def _executor_online_state(executor_data: Dict[str, Any]) -> Dict[str, Any]:
    """在线 = WebSocket 已连接（ws_connected）；不再依赖心跳时间。"""
    explicit_status = str(executor_data.get("status") or "").strip().lower()
    if explicit_status == "offline":
        return {
            "online": False,
            "stale_seconds": None,
            "ttl_seconds": LOCAL_EXECUTOR_ONLINE_WINDOW_SECONDS,
        }
    online = executor_data.get("ws_connected") is True
    return {
        "online": online,
        "stale_seconds": None,
        "ttl_seconds": LOCAL_EXECUTOR_ONLINE_WINDOW_SECONDS,
    }


def _list_registered_local_executors(user_id: str) -> List[Dict[str, Any]]:
    """获取当前用户已注册执行端（含离线），并附带 online 状态字段。"""
    if not redis_client_user:
        return []
    devices_key = f"local_executors:{user_id}"
    try:
        raw_ids: Set[Any] = redis_client_user.smembers(devices_key) or set()
    except Exception:
        raw_ids = set()

    executors: List[Dict[str, Any]] = []
    for raw_device_id in raw_ids:
        device_id = raw_device_id.decode("utf-8") if isinstance(raw_device_id, (bytes, bytearray)) else str(raw_device_id)
        device_id = (device_id or "").strip()
        if not device_id:
            continue
        key = f"local_executor:{user_id}:{device_id}"
        if not redis_client_user.exists(key):
            continue
        try:
            payload_raw = json.loads(redis_client_user.get(key))
            if isinstance(payload_raw, dict):
                payload = cast(Dict[str, Any], payload_raw)
                state = _executor_online_state(payload)
                merged: Dict[str, Any] = dict(payload)
                merged.update(state)
                if not merged.get("device_id"):
                    merged["device_id"] = device_id
                executors.append(merged)
        except Exception:
            continue
    executors.sort(key=lambda x: x.get("last_heartbeat_at", "") or x.get("updated_at", "") or "", reverse=True)
    # 别人共享给我的执行端（组合 device_id、shared=True）排在自己的之后：自己的机器优先。
    executors.extend(_shared_executors(user_id, online_only=False))
    return executors


def _shared_executors(user_id: str, *, online_only: bool) -> List[Dict[str, Any]]:
    if not redis_client_user or not user_id:
        return []
    try:
        shared = list_shared_devices(redis_client_user, user_id, _executor_online_state)
    except Exception:
        return []
    if online_only:
        shared = [d for d in shared if d.get("online")]
    shared.sort(key=lambda x: x.get("last_heartbeat_at", "") or x.get("updated_at", "") or "", reverse=True)
    return shared


def _online_executor_device_ids(online_executors: List[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for ex in online_executors or []:
        did = str(ex.get("device_id") or "").strip()
        if did:
            out.append(did)
    return out


def _bound_executor_id_from_conversation(conversation: Dict[str, Any]) -> str:
    """
    会话侧已声明的执行端：显式「当前对话默认」优先，其次历史绑定字段。
    不含「第一台在线」回退（避免误导模型把排序误当用户选择）。
    """
    if not isinstance(conversation, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— conversation 来自 Redis 会话数据，防御外部数据形态偏差
        return ""
    # fallback 顺序：新 key 优先；旧 key (session_default_executor_id / active_executor_id / active_device_id / bound_device_id) 兼容旧 Redis 数据
    for k in (
        "session_default_device_id",
        "session_default_executor_id",
        "active_device_id",
        "active_executor_id",
        "bound_device_id",
    ):
        v = str(conversation.get(k) or "").strip()
        if v:
            return v
    return ""


def _has_local_tool_default_target(
    *,
    conv_data: Dict[str, Any],
    online_executors: List[Dict[str, Any]],
    requested_executor_id: str,
) -> bool:
    if str(requested_executor_id or "").strip():
        return True
    online_ids = _online_executor_device_ids(online_executors)
    if not online_ids:
        return False
    bound = _bound_executor_id_from_conversation(conv_data)
    if bound and bound in online_ids:
        return True
    if len(online_ids) == 1:
        return True
    return False


def _resolve_executor_id(user_id: str, requested: str) -> Dict[str, Any]:
    """
    将 device_id 做鲁棒匹配：
    1) device_id 精确
    2) device_id 规范化后精确
    3) device_name 大小写精确
    4) device_name 规范化后精确
    5) device_name/device_id 子串模糊（唯一命中才接受）
    """
    raw = str(requested or "").strip()
    if not raw:
        return {"ok": False, "reason": "empty"}

    all_executors = _list_registered_local_executors(user_id)
    if not all_executors:
        return {"ok": False, "reason": "no_registered", "available": []}

    all_ids = [str(e.get("device_id") or "").strip() for e in all_executors if str(e.get("device_id") or "").strip()]
    all_names = [str(e.get("device_name") or "").strip() for e in all_executors if str(e.get("device_name") or "").strip()]

    # 1) device_id 精确
    for ex in all_executors:
        did = str(ex.get("device_id") or "").strip()
        if did == raw:
            return {"ok": True, "device_id": did, "executor": ex, "match": "device_id_exact"}

    # A public shared ID is an identity, never a fuzzy selector. After revoke,
    # matching a remaining owner's prefix could silently route to another device.
    if is_shared_id(raw):
        return {"ok": False, "reason": "not_registered", "requested": raw,
                "available_device_ids": all_ids, "available_device_names": all_names}

    norm_raw = _normalize_executor_token(raw)

    # 2) device_id 规范化精确
    if norm_raw:
        for ex in all_executors:
            did = str(ex.get("device_id") or "").strip()
            if _normalize_executor_token(did) == norm_raw:
                return {"ok": True, "device_id": did, "executor": ex, "match": "device_id_normalized"}

    # 3) device_name 大小写精确
    for ex in all_executors:
        name = str(ex.get("device_name") or "").strip()
        did = str(ex.get("device_id") or "").strip()
        if name and name.casefold() == raw.casefold():
            return {"ok": True, "device_id": did, "executor": ex, "match": "device_name_exact"}

    # 4) device_name 规范化精确
    if norm_raw:
        for ex in all_executors:
            name = str(ex.get("device_name") or "").strip()
            did = str(ex.get("device_id") or "").strip()
            if name and _normalize_executor_token(name) == norm_raw:
                return {"ok": True, "device_id": did, "executor": ex, "match": "device_name_normalized"}

    # 5) 子串模糊匹配（唯一命中）
    fuzzy_hits: List[Dict[str, Any]] = []
    for ex in all_executors:
        did = str(ex.get("device_id") or "").strip()
        name = str(ex.get("device_name") or "").strip()
        did_n = _normalize_executor_token(did)
        name_n = _normalize_executor_token(name)
        if norm_raw and ((norm_raw in did_n) or (norm_raw in name_n)):
            fuzzy_hits.append(ex)
    if len(fuzzy_hits) == 1:
        ex = fuzzy_hits[0]
        did = str(ex.get("device_id") or "").strip()
        return {"ok": True, "device_id": did, "executor": ex, "match": "fuzzy_unique"}
    if len(fuzzy_hits) > 1:
        return {
            "ok": False,
            "reason": "ambiguous",
            "requested": raw,
            "candidates": [
                {"device_id": str(e.get("device_id") or ""), "device_name": str(e.get("device_name") or ""), "online": bool(e.get("online"))}
                for e in fuzzy_hits
            ],
        }

    return {
        "ok": False,
        "reason": "not_registered",
        "requested": raw,
        "available_device_ids": all_ids,
        "available_device_names": all_names,
    }

def _list_online_local_executors(user_id: str) -> List[Dict[str, Any]]:
    """
    获取当前用户在线/最近注册的本地执行端列表（从 Redis 读取）。

    Returns:
        list[dict]: executor_data 列表（按 updated_at 倒序）
    """
    if not redis_client_user:
        return []
    devices_key = f"local_executors:{user_id}"
    try:
        raw_ids: Set[Any] = redis_client_user.smembers(devices_key) or set()
    except Exception:
        raw_ids = set()

    executors: List[Dict[str, Any]] = []
    for raw_device_id in raw_ids:
        device_id = raw_device_id.decode("utf-8") if isinstance(raw_device_id, (bytes, bytearray)) else str(raw_device_id)
        device_id = (device_id or "").strip()
        if not device_id:
            continue
        key = f"local_executor:{user_id}:{device_id}"
        if not redis_client_user.exists(key):
            continue
        try:
            payload_raw = json.loads(redis_client_user.get(key))
            if isinstance(payload_raw, dict):
                payload = cast(Dict[str, Any], payload_raw)
                state = _executor_online_state(payload)
                if state["online"]:
                    merged: Dict[str, Any] = dict(payload)
                    merged.update(state)
                    executors.append(merged)
        except Exception:
            continue

    executors.sort(key=lambda x: x.get("last_heartbeat_at", "") or x.get("updated_at", "") or "", reverse=True)
    executors.extend(_shared_executors(user_id, online_only=True))
    return executors


# ── 进行中的执行端任务登记表 ────────────────────────────────────────────────
# (user_id, conversation_id) -> [(task_id, device_id), ...]
# 供 /cancel 找到该会话下所有正在等结果的任务并下发 cancel_tool。
#
# **状态与操作它的函数必须同处一个模块**。此前登记表留在 server.py 而 unregister 被搬
# 到这里，于是 unregister 每次调用都 NameError —— 表只增不减，/cancel 会去取消早就跑完
# 的任务。搬迁时把行为搬走却把它读写的状态留在原地，是最容易漏的一种拆散。
_executor_inflight_lock = asyncio.Lock()
_executor_inflight_by_conversation: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}


async def _executor_register_inflight(
    user_id: str, conversation_id: str, task_id: str, device_id: str
) -> None:
    """登记一个正在等结果的执行端任务。"""
    if not (conversation_id and str(conversation_id).strip() and task_id and device_id):
        return
    async with _executor_inflight_lock:
        _executor_inflight_by_conversation.setdefault(
            (user_id, str(conversation_id).strip()), []
        ).append((task_id, device_id))


async def _executor_drain_inflight_for_conversation(
    user_id: str, conversation_id: str
) -> List[Tuple[str, str]]:
    """取出并清空该会话的登记，返回 [(task_id, device_id), ...]。

    只负责「有哪些」——「怎么取消」要发 WS，属于连接层，留在 server.py。
    """
    if not conversation_id or not str(conversation_id).strip():
        return []
    async with _executor_inflight_lock:
        return list(
            _executor_inflight_by_conversation.pop((user_id, str(conversation_id).strip()), [])
            or []
        )


async def _executor_unregister_inflight(
    user_id: str, conversation_id: str, task_id: str, device_id: str
) -> None:
    if not conversation_id or not str(conversation_id).strip() or not task_id:
        return
    cid = str(conversation_id).strip()
    async with _executor_inflight_lock:
        k = (user_id, cid)
        lst = _executor_inflight_by_conversation.get(k)
        if not lst:
            return
        _executor_inflight_by_conversation[k] = [(t, d) for t, d in lst if not (t == task_id and d == device_id)]
        if not _executor_inflight_by_conversation[k]:
            del _executor_inflight_by_conversation[k]


__all__ = [
    "_executor_register_inflight",
    "_executor_drain_inflight_for_conversation",
    "_bound_executor_id_from_conversation",
    "_executor_unregister_inflight",
    "_list_online_local_executors",
    "_executor_online_state",
    "_has_local_tool_default_target",
    "_list_registered_local_executors",
    "_normalize_executor_token",
    "_online_executor_device_ids",
    "_resolve_executor_id",
]
