"""选目标执行端 —— 「这条命令落到哪台机器上」。

这是整条本地执行链路上后果最重的一个判断。选错的表现不是报错，是**命令在用户没
预期的那台机器上成功执行了** —— 删的是另一台的文件，改的是另一台的配置，而且回报
一切正常。所以本模块的每一步宁可拒绝也不猜。

选择顺序
--------

1. **调用方明确指定**（``arguments.device_id``）—— 最高优先，但要解析：允许用设备名，
   解析不出唯一一台就报歧义，不挑第一个。
2. **session 反查**（subagent 续接专用）—— claude/cursor 的会话只存在于建它的那台机，
   session_id 本身就指明了机器，不该再要求调用方重复指定。
3. **会话绑定**（``select_default_executor_for_current_session`` 设的）。
4. **全场唯一在线的那台**。
5. 以上都不成立 → **拒绝并说明**，不挑。

每一步的产物要么是一个 device_id，要么是一个**能让 agent 自己纠正**的拒绝结构 ——
所以拒绝里带候选列表、带能力清单、带下一步该调什么，而不只是一句 "failed"。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

SESSION_SCOPED_TOOLS = ("subagent_continue", "subagent_get_session")
"""会话只存在于创建它的那台机器上的工具 —— 可由 session_id 反查目标。"""


def session_owner_routing(
    *,
    function_name: str,
    arguments: Any,
    online_ids: List[str],
    session_device: Callable[[str], str],
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """subagent 续接类工具按 session_id 反查所属执行端。

    返回 ``(device_id, refusal)``，两者至多一个非空；都为空表示「此路不适用，继续往下走」。

    为什么值得单独一步：claude/cursor 的 session 只存在于建它的那台机上，把
    ``subagent_continue`` 路由到别的机器必然失败。而多执行端在线时又会因为「不猜」
    规则报 requires_device_id —— 明明 session_id 已经唯一确定了机器，还要用户再说一遍。

    所属机器离线则**明确拒绝**，不退回让后续步骤挑一台：那会把续接请求送到一台没有
    该 session 的机器上，得到一个语焉不详的失败。
    """
    if function_name not in SESSION_SCOPED_TOOLS or not isinstance(arguments, dict):
        return None, None
    session_id = str(arguments.get("session_id") or "").strip()
    if not session_id:
        return None, None
    owner = session_device(session_id)
    if not owner:
        return None, None
    if owner in online_ids:
        return owner, None
    return None, {
        "success": False,
        "error": (
            f"会话 {session_id} 所属执行端 {owner} 当前离线，无法续接/查看；"
            "请等它上线，或换用其它会话。"
        ),
        "error_code": "subagent_session_executor_offline",
        "session_id": session_id,
        "owner_device_id": owner,
        "tool_name": function_name,
    }


def ambiguous_target_refusal(
    *, function_name: str, online_executors: List[Dict[str, Any]], required_caps: List[str],
    normalize_skills: Callable[[Any], List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """多台在线又没指明时的拒绝结构。

    带上每台的能力与技能清单，是为了让 agent **能自己选**并在下一次调用里指定 ——
    只回一句「请指定 device_id」等于把问题原样丢回去，它并不知道有哪些可选。
    """
    return {
        "success": False,
        "error": (
            "Multiple local executors are online. Specify device_id, or call "
            "select_default_executor_for_current_session first."
        ),
        "requires_device_id": True,
        "tool_name": function_name,
        "required_capabilities": required_caps,
        "available_executors": [
            {
                "device_id": ex.get("device_id"),
                "device_name": ex.get("device_name"),
                "capabilities": ex.get("capabilities", []),
                "workspace_skills": normalize_skills(ex.get("workspace_skills")),
                "workspace_root": ex.get("workspace_root", ""),
                "updated_at": ex.get("updated_at", ""),
                "last_heartbeat_at": ex.get("last_heartbeat_at", ""),
            }
            for ex in online_executors
        ],
        "hint": (
            "Pass device_id on this tool call, or set the session default via "
            "select_default_executor_for_current_session(device_id=...)."
        ),
    }


def unresolved_selector_refusal(
    requested: str, resolved: Dict[str, Any]
) -> Dict[str, Any]:
    """调用方给的 device_id / 设备名解析失败时的拒绝结构。

    分两种，因为 agent 的正确反应不同：**歧义**要它从候选里挑一个精确 id；
    **没注册**要它换一个名字。合成一句 "invalid device" 它只会原样重试。
    """
    if resolved.get("reason") == "ambiguous":
        return {
            "success": False,
            "error": f"Executor selector '{requested}' is ambiguous.",
            "error_code": "executor_selector_ambiguous",
            "requested_device_id": requested,
            "candidates": resolved.get("candidates") or [],
            "hint": "Please pass exact device_id from the candidates list.",
        }
    return {
        "success": False,
        "error": f"Executor '{requested}' is not registered for this user.",
        "error_code": "executor_not_registered",
        "requested_device_id": requested,
        "available_device_ids": resolved.get("available_device_ids") or [],
        "available_device_names": resolved.get("available_device_names") or [],
        "hint": "Use exact device_id (preferred) or a unique device_name.",
    }


def pick_active_device(
    *, resolved: Optional[Dict[str, Any]], bound_id: str, online_ids: List[str]
) -> str:
    """在已解析的候选之间定标；定不下来返回空串。

    优先级：调用方明确指定 > 会话绑定（且在线）> 全场唯一在线。

    **已知的口径张力**（记录现状，未改）：绑定的机器离线、恰好另有一台在线时，
    这里会选那台在线的 —— 用户设过「这个对话用桌面机」，桌面机休眠后命令会静默落到
    笔记本上。多台在线时不会这样（``_has_local_tool_default_target`` 会判定为不明确并
    拒绝），单台在线时那条闸门根本不触发。

    两种取舍都说得通（「只有一台还挑什么」vs「用户明确说了哪台」），属于产品决策而非
    实现疏漏，故在结构重构里保持原行为，由 :func:`bound_device_is_offline` 把这个状态
    显式暴露给调用方，将来要改就改这一处。
    """
    if isinstance(resolved, dict) and resolved.get("ok") and resolved.get("device_id"):
        return str(resolved.get("device_id") or "").strip()
    if bound_id and bound_id in online_ids:
        return bound_id
    if len(online_ids) == 1:
        return online_ids[0]
    return ""


def bound_device_is_offline(*, bound_id: str, online_ids: List[str]) -> bool:
    """会话绑定了一台机器，但它不在线 —— 此时选到的必然不是用户指定的那台。"""
    return bool(bound_id) and bound_id not in online_ids


def no_target_refusal() -> Dict[str, Any]:
    return {"success": False, "error": "No online local executor available for this user"}


__all__ = [
    "SESSION_SCOPED_TOOLS",
    "session_owner_routing",
    "ambiguous_target_refusal",
    "unresolved_selector_refusal",
    "pick_active_device",
    "bound_device_is_offline",
    "no_target_refusal",
]
