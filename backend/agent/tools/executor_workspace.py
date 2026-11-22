"""执行端的工作区解析 —— 「这次调用要在哪台机器、哪个根目录下跑」。

从 ``tools/sensitive_review.py`` 搬出：那 45 行原本住在安全审核模块里，靠 6 个
late-bound 注入去查在线执行端、解析 device_id、读 Redis。但**这是执行端域的知识，
不是安全审核域的** —— 审核只需要知道「工作区根目录是什么」这个结果，不该自己去查。

搬出后：安全审核模块与执行端实现彻底解耦（6 个注入塌缩成 1 个入参），
本模块则与「谁在用这个根目录」无关，可被任何需要它的地方复用。
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any, Dict, Optional, cast

logger = logging.getLogger(__name__)

from agent.tools.executor_routing import (
    _bound_executor_id_from_conversation,
    _has_local_tool_default_target,
    _list_online_local_executors,
    _online_executor_device_ids,
    _resolve_executor_id,
)

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# ── late-bound server dep（由 server.py 启动时注入）──
# 只剩 redis 客户端一个；执行端相关依赖已全部经 executor_routing 直接 import。
redis_client_user: "Optional[SyncRedisLike]" = None


def _get_workspace_root_for_local_tool_session(
    user_id: str,
    conv_data: Optional[Dict[str, Any]],
    tool_arguments: Optional[Dict[str, Any]],
) -> str:
    """与 execute_tool 选择活跃执行端方式一致，从 Redis 读 workspace_root。无法唯一确定时返回 ""。
    """
    if not redis_client_user or not isinstance(conv_data, dict):
        return ""
    online_executors = _list_online_local_executors(user_id)
    online_ids = _online_executor_device_ids(online_executors)
    req = str((tool_arguments or {}).get("device_id") or "").strip() if isinstance(tool_arguments, dict) else ""
    if len(online_executors) > 1 and not _has_local_tool_default_target(
        conv_data=conv_data,
        online_executors=online_executors,
        requested_executor_id=req,
    ):
        return ""
    resolved: Optional[Dict[str, Any]] = None
    if req:
        resolved = _resolve_executor_id(user_id, req)
        if not resolved.get("ok"):
            return ""
    bound_id = _bound_executor_id_from_conversation(conv_data)
    active = ""
    if isinstance(resolved, dict) and resolved.get("ok") and resolved.get("device_id"):
        active = str(resolved.get("device_id") or "").strip()
    elif bound_id and bound_id in online_ids:
        active = bound_id
    elif len(online_ids) == 1:
        active = online_ids[0]
    else:
        active = ""
    if not active:
        return ""
    from agent.tools.executor_sharing import record_key
    ekey = record_key(redis_client_user, user_id, active)
    if not redis_client_user.exists(ekey):
        return ""
    try:
        raw_val = json.loads(redis_client_user.get(ekey))
    except Exception:
        raw_val = {}
    if not isinstance(raw_val, dict):
        return ""
    raw = cast(Dict[str, Any], raw_val)
    return str(raw.get("workspace_root") or "").strip()

__all__ = ["_get_workspace_root_for_local_tool_session"]
