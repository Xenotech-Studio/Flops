"""执行端记忆 —— 「上次这类活是在哪台机器上干成的」。

从 ``server.py`` 搬出。它记录每台执行端**成功完成过什么**（工作区路径、用过的
命令特征），有两个用途：

* 拼 system prompt 时告诉模型「你在这台机器上干过什么」，减少重复摸索
* 多台在线时提供选择依据（但**不自动选** —— 见 ``executor_routing`` 的第 4 条）

与 ``executor_routing`` 分开：路由回答「发给谁」，本模块回答「它擅长什么」。
前者是每次调用的必经之路，后者只在拼提示词与人工决策时被读，改坏了不影响可用性。
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

logger = logging.getLogger(__name__)

# ── late-bound server dep（由 server.py 启动时注入）──
from datetime import datetime, timezone  # noqa: E402

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

redis_client_user: "Optional[SyncRedisLike]" = None


def _executor_memory_key(user_id: str) -> str:
    return f"executor_memory:{user_id}"


def _load_executor_memory(user_id: str) -> Dict[str, Any]:
    """
    读取用户的执行端偏好记忆（JSON）。

    结构（v1）：
    {
      "version": 1,
      "updated_at": "...",
      "by_capability": {
        "executor.command.exec": {
          "dev_xxx": {"count": 3, "last_used_at": "..."}
        }
      },
      "by_tool": {
        "local_exec_command": {
          "dev_xxx": {"count": 3, "last_used_at": "..."}
        }
      }
    }
    """
    if not redis_client_user:
        return {"version": 1, "updated_at": "", "by_capability": {}, "by_tool": {}}
    key = _executor_memory_key(user_id)
    if not redis_client_user.exists(key):
        return {"version": 1, "updated_at": "", "by_capability": {}, "by_tool": {}}
    try:
        raw = redis_client_user.get(key)
        parsed_raw = json.loads(raw)
        if isinstance(parsed_raw, dict):
            parsed = cast(Dict[str, Any], parsed_raw)
            parsed.setdefault("version", 1)
            parsed.setdefault("by_capability", {})
            parsed.setdefault("by_tool", {})
            return parsed
    except Exception:
        pass
    return {"version": 1, "updated_at": "", "by_capability": {}, "by_tool": {}}


def _save_executor_memory(user_id: str, memory: Dict[str, Any]) -> None:
    if not redis_client_user:
        return
    try:
        memory["version"] = 1
        memory["updated_at"] = datetime.now(timezone.utc).isoformat()
        redis_client_user.set(_executor_memory_key(user_id), json.dumps(memory))
    except Exception:
        # 记忆写入失败不影响主流程
        return


def _record_executor_memory_success(
    *,
    user_id: str,
    device_id: str,
    tool_name: str,
    required_capabilities: List[str],
) -> None:
    """
    在本地工具成功执行后，写入“偏好记忆”。
    这里用非常轻量的计数模型：某能力/工具在哪台设备成功次数越多，偏好越强。
    """
    device_id = (device_id or "").strip()
    tool_name = (tool_name or "").strip()
    if not device_id or not tool_name:
        return
    mem = _load_executor_memory(user_id)
    by_cap_raw = mem.get("by_capability")
    by_tool_raw = mem.get("by_tool")
    if isinstance(by_cap_raw, dict):
        by_cap = cast(Dict[str, Any], by_cap_raw)
    else:
        by_cap = {}
        mem["by_capability"] = by_cap
    if isinstance(by_tool_raw, dict):
        by_tool = cast(Dict[str, Any], by_tool_raw)
    else:
        by_tool = {}
        mem["by_tool"] = by_tool

    now = datetime.now(timezone.utc).isoformat()
    # 按工具统计
    tool_map_raw = by_tool.get(tool_name)
    if isinstance(tool_map_raw, dict):
        tool_map = cast(Dict[str, Any], tool_map_raw)
    else:
        tool_map = {}
        by_tool[tool_name] = tool_map
    tool_stats_raw = tool_map.get(device_id)
    tool_stats: Dict[str, Any] = cast(Dict[str, Any], tool_stats_raw) if isinstance(tool_stats_raw, dict) else {}
    tool_stats["count"] = int(tool_stats.get("count") or 0) + 1
    tool_stats["last_used_at"] = now
    tool_map[device_id] = tool_stats

    # 按能力统计
    if isinstance(required_capabilities, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— required_capabilities 源自工具路由配置，非纯内部构造，防形态偏差
        for cap in required_capabilities:
            if not cap.strip():
                continue
            cap = cap.strip()
            cap_map_raw = by_cap.get(cap)
            if isinstance(cap_map_raw, dict):
                cap_map = cast(Dict[str, Any], cap_map_raw)
            else:
                cap_map = {}
                by_cap[cap] = cap_map
            cap_stats_raw = cap_map.get(device_id)
            cap_stats: Dict[str, Any] = cast(Dict[str, Any], cap_stats_raw) if isinstance(cap_stats_raw, dict) else {}
            cap_stats["count"] = int(cap_stats.get("count") or 0) + 1
            cap_stats["last_used_at"] = now
            cap_map[device_id] = cap_stats

    _save_executor_memory(user_id, mem)

__all__ = [
    "_executor_memory_key",
    "_load_executor_memory",
    "_record_executor_memory_success",
    "_save_executor_memory",
]
