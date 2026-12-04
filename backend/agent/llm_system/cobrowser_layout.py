"""CoBrowser 布局投影：对话里调用任意浏览器相关工具时，若浏览器模态尚未开启则自动打开。

与 ``cowriter_layout`` / ``cocoder_layout`` 共用同一条会话根 key read-modify-write 路径
（``_root_layout_base`` → ``bucketize_cowriter_layout`` → ``_persist_layout_pair``），
并下发**整桶格式**（不带 ``layout_mode``）的 ``cowriter_layout`` SSE 帧：

- 仅当 ``tool_name in COBROWSER_LAYOUT_TOOLS`` 且工具结果成功（``_tool_result_ok``）时触发；
  工具被拒绝（缺 ``device_id``、设备离线、共享执行端禁浏览器等）或执行失败时不误开空模态。
- 仅当当前会话的 ``cobrowser`` 子桶尚未开启时写入 ``bucket["cobrowser"] = {"open": True}``
  并将 ``bucket["active_mode"]`` 切为 ``"cobrowser"``，同时完整保留其它已开启的子桶
  （``cowriter`` / ``coplanner`` / ``cocoder``）。
- 若浏览器模态已开启，直接返回 ``None``（幂等，不刷多余 SSE 帧，也不在用户主动切去其它
  模态时抢焦点）。
- 仅更新本 ``conversation_id`` 的会话布局态，不绕过服务端/执行端通道，也不会在未授权或
  对端设备上自动加载网页实体。
"""
from __future__ import annotations

from typing import Any, Dict, FrozenSet, Optional, cast

from agent.llm_system.cowriter_layout import (
    _persist_layout_pair,  # pyright: ignore[reportPrivateUsage]
    _root_layout_base,  # pyright: ignore[reportPrivateUsage]
    _tool_result_ok,  # pyright: ignore[reportPrivateUsage]
    bucketize_cowriter_layout,
)
from agent.tools.tool_defs import BROWSER_TOOL_NAMES

#: LLM 可调用的全部浏览器工具（排除内部非 LLM 中继工具 ``local_browser_relay``）。
COBROWSER_LAYOUT_TOOLS: FrozenSet[str] = frozenset(
    name for name in BROWSER_TOOL_NAMES if name != "local_browser_relay"
)


def _is_cobrowser_bucket_open(bucket: Dict[str, Any]) -> bool:
    slot = bucket.get("cobrowser")
    if not isinstance(slot, dict):
        return False
    return cast(Dict[str, Any], slot).get("open") is not False


def apply_cobrowser_layout_after_browser_tool(
    conversation: Dict[str, Any],
    conversation_id: str,
    tool_name: str,
    parsed_args: Dict[str, Any],
    result: Any,
    user_id: str = "",
    redis_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """浏览器工具成功后若本对话浏览器模态未开启，则打开 cobrowser 桶并返回整桶 SSE 帧；否则返回 None。"""
    if tool_name not in COBROWSER_LAYOUT_TOOLS:
        return None
    if not _tool_result_ok(result):
        return None
    _ = parsed_args  # 与 cowriter / coplanner / cocoder apply 保持统一签名

    base = _root_layout_base(conversation, user_id, conversation_id, redis_client)
    bucket = bucketize_cowriter_layout(base.get("cowriter_layout"))
    if _is_cobrowser_bucket_open(bucket):
        return None

    bucket["cobrowser"] = {"open": True}
    bucket["active_mode"] = "cobrowser"

    seq = int(base.get("cowriter_layout_seq") or 0) + 1
    conversation["cowriter_layout"] = bucket
    conversation["cowriter_layout_seq"] = seq
    _persist_layout_pair(conversation, user_id, conversation_id, redis_client)
    return {
        "type": "cowriter_layout",
        "conversation_id": conversation_id,
        "seq": seq,
        # 整桶格式（无 layout_mode）：客户端走 hydrate 同款分支，完整保留其它已开子桶。
        "layout": bucket,
    }


__all__ = [
    "COBROWSER_LAYOUT_TOOLS",
    "apply_cobrowser_layout_after_browser_tool",
]
