"""执行端目录 —— 「这个用户有哪些机器，这台归不归他」。

每个通过 device_id 操作执行端的接口（列表、改名、查后台任务、看日志）都要先回答
同一个问题：**这台机器是不是调用者的**。device_id 从 URL 路径里来，是纯用户输入 ——
少查一次归属，一个用户就能对另一个用户的机器改名、列任务、下发指令。

这个检查此前在每个端点里各写一遍，且写法还不一致（同样是「payload 损坏」，改名端点
返 500、查任务端点当空对象继续）。归属校验不该有多个版本 —— 本模块只留一条路径：
:func:`load_owned_device` 拿不到就是拿不到，调用方一律 404。

为什么读 Redis 也在这儿
----------------------

因为「归属」这件事就是由 Redis 里那个集合定义的，把 key 拼装留在端点里等于把判据
散开。本模块的函数全部**同步**，供 ``asyncio.to_thread`` 调用 —— 用的是同步 redis-py，
直接在 async 端点里循环调用会把事件循环钉死（本项目卡死事故的经典成因）。
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, cast

DEVICE_NAME_MAX_LEN = 128
_MGET_BATCH_SIZE = 500


def devices_set_key(user_id: str) -> str:
    """某用户名下所有执行端 device_id 的集合。**归属的唯一判据。**"""
    return f"local_executors:{user_id}"


def device_key(user_id: str, device_id: str) -> str:
    """某台执行端的注册信息。key 里带 user_id —— 越权取不到别人的。"""
    return f"local_executor:{user_id}:{device_id}"


def load_owned_device(r: Any, user_id: str, device_id: str) -> Optional[Dict[str, Any]]:
    """读一台**确属该用户**的执行端注册信息；不属于、不存在、内容坏掉都返回 ``None``。

    三种失败合并成一个 ``None`` 是有意的：调用方对它们的正确反应都是 404，而分别
    暴露（「设备不存在」vs「设备数据损坏」）等于告诉一个越权的调用者这个
    device_id 到底存不存在。
    """
    if r is None or not user_id or not device_id:
        return None
    try:
        if not r.sismember(devices_set_key(user_id), device_id):
            return None
        raw = r.get(device_key(user_id, device_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    return cast(Dict[str, Any], payload) if isinstance(payload, dict) else None


def save_device(r: Any, user_id: str, device_id: str, payload: Dict[str, Any]) -> None:
    """回写注册信息。失败不抛 —— 调用方此时通常已经完成了对执行端的真实操作。"""
    try:
        r.set(device_key(user_id, device_id), json.dumps(payload))
    except Exception:
        pass


def _decode_device_payload(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    return cast(Dict[str, Any], payload) if isinstance(payload, dict) else None


def _load_owned_devices_batch(
    r: Any, user_id: str, device_ids: List[str]
) -> Dict[str, Optional[Dict[str, Any]]]:
    """按批 MGET 读取已确认在 ``devices_set_key(user_id)`` 内的设备元数据；
    无 ``mget`` 或单批异常/长度不符时按批回退 ``load_owned_device``。
    """
    unique_ids = [did for did in dict.fromkeys(device_ids) if did]
    if not unique_ids:
        return {}
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    has_mget = hasattr(r, "mget")
    for offset in range(0, len(unique_ids), _MGET_BATCH_SIZE):
        batch = unique_ids[offset : offset + _MGET_BATCH_SIZE]
        if has_mget:
            try:
                raw_batch = r.mget([device_key(user_id, did) for did in batch])
                if raw_batch is not None:
                    raw_list = cast(List[Any], list(raw_batch))
                    if len(raw_list) == len(batch):
                        for did, raw in zip(batch, raw_list):
                            out[did] = _decode_device_payload(raw)
                        continue
            except Exception:
                pass
        for did in batch:
            out[did] = load_owned_device(r, user_id, did)
    return out


def list_owned_devices(
    r: Any, user_id: str, online_state: Callable[[Dict[str, Any]], Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """列出该用户所有执行端，每台并上在线状态，按「在线优先、最近活跃在前」排序。

    集合里有而注册信息已过期的条目直接跳过 —— 集合无 TTL、注册信息有，两者本就会
    漂移，这是正常态而非错误。
    """
    if r is None or not user_id:
        return []
    try:
        members = r.smembers(devices_set_key(user_id)) or ()
    except Exception:
        return []
    device_ids: List[str] = []
    for raw_id in members:
        device_id = raw_id.decode("utf-8") if isinstance(raw_id, bytes) else str(raw_id)
        if device_id:
            device_ids.append(device_id)
    if not device_ids:
        return []
    payloads = _load_owned_devices_batch(r, user_id, device_ids)
    out: List[Dict[str, Any]] = []
    for device_id in device_ids:
        payload = payloads.get(device_id)
        if payload is None:
            continue
        merged = dict(payload)
        merged.update(online_state(payload))
        out.append(merged)
    return sort_devices(out)


def sort_devices(devices: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """在线的排前面，同组内最近活跃的排前面。

    活跃时间取心跳、退回 updated_at —— 从没心跳过的设备（刚注册、老版本 core）
    也得有个位置，否则它们会因为空串挤到最末尾，看起来像消失了。
    """
    return sorted(
        devices,
        key=lambda d: (
            1 if d.get("online") else 0,
            str(d.get("last_heartbeat_at") or d.get("updated_at") or ""),
        ),
        reverse=True,
    )


def validate_device_name(raw: Any) -> str:
    """校验用户输入的新设备名，返回归一化结果；不合法抛 ``ValueError``（消息可直接回显）。"""
    name = str(raw or "").strip()
    if not name:
        raise ValueError("device_name cannot be empty")
    if len(name) > DEVICE_NAME_MAX_LEN:
        raise ValueError(f"device_name too long (max {DEVICE_NAME_MAX_LEN})")
    return name


def device_display_name(payload: Dict[str, Any], device_id: str) -> str:
    """给用户看的设备名；没设过就退回 device_id —— 界面上不能出现空白的一台机器。"""
    return str((payload or {}).get("device_name") or "").strip() or device_id


__all__ = [
    "DEVICE_NAME_MAX_LEN",
    "devices_set_key",
    "device_key",
    "load_owned_device",
    "save_device",
    "list_owned_devices",
    "sort_devices",
    "validate_device_name",
    "device_display_name",
]
