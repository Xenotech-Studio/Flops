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
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── late-bound server dep（由 server.py 启动时注入）──
from datetime import datetime  # noqa: E402

redis_client_user = None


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
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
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
        memory["updated_at"] = datetime.now().isoformat()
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
    by_cap = mem.get("by_capability")
    by_tool = mem.get("by_tool")
    if not isinstance(by_cap, dict):
        by_cap = {}
        mem["by_capability"] = by_cap
    if not isinstance(by_tool, dict):
        by_tool = {}
        mem["by_tool"] = by_tool

    now = datetime.now().isoformat()
    # 按工具统计
    tool_map = by_tool.get(tool_name)
    if not isinstance(tool_map, dict):
        tool_map = {}
        by_tool[tool_name] = tool_map
    tool_stats = tool_map.get(device_id) if isinstance(tool_map.get(device_id), dict) else {}
    tool_stats["count"] = int(tool_stats.get("count") or 0) + 1
    tool_stats["last_used_at"] = now
    tool_map[device_id] = tool_stats

    # 按能力统计
    if isinstance(required_capabilities, list):
        for cap in required_capabilities:
            if not isinstance(cap, str) or not cap.strip():
                continue
            cap = cap.strip()
            cap_map = by_cap.get(cap)
            if not isinstance(cap_map, dict):
                cap_map = {}
                by_cap[cap] = cap_map
            cap_stats = cap_map.get(device_id) if isinstance(cap_map.get(device_id), dict) else {}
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
