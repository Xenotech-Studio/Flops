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

**例外：浏览器工具（``executor.browser``）跳过第 3、4 步**，必须由调用方显式指定 device_id
（见 :func:`browser_device_required_refusal`）。浏览器窗口是物理上长在某台机器上的资源，
"开在哪台"不该由一个用户看不见、也清不掉的会话默认值来决定。"默认用哪台"只存在于前端视图层。

每一步的产物要么是一个 device_id，要么是一个**能让 agent 自己纠正**的拒绝结构 ——
所以拒绝里带候选列表、带能力清单、带下一步该调什么，而不只是一句 "failed"。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple, cast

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
    args = cast(Dict[str, Any], arguments)
    session_id = str(args.get("session_id") or "").strip()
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

    第三条只在**根本没有绑定**时才该走到 —— 绑定存在却离线的情况由
    :func:`bound_device_offline_refusal` 在此之前拦下。没有绑定时用唯一在线的那台
    不算「换机器」：没有任何用户意图被覆盖。
    """
    if isinstance(resolved, dict) and resolved.get("ok") and resolved.get("device_id"):
        return str(resolved.get("device_id") or "").strip()
    if bound_id and bound_id in online_ids:
        return bound_id
    if len(online_ids) == 1:
        return online_ids[0]
    return ""


def bound_device_is_offline(*, bound_id: str, online_ids: List[str]) -> bool:
    """会话绑定了一台机器，但它不在线。"""
    return bool(bound_id) and bound_id not in online_ids


def bound_device_offline_refusal(
    *, bound_id: str, bound_name: str, online_executors: List[Dict[str, Any]],
    function_name: str,
) -> Dict[str, Any]:
    """会话绑定的机器离线时的拒绝。

    为什么是拒绝而不是换一台：绑定是**用户的显式动作**（``select_default_executor_
    for_current_session``），而工具 schema 对 ``device_id`` 的说明是「不填则使用当前
    会话绑定的设备」—— 它承诺的就是那一台，没说那台不在时换一台。悄悄改投等于让代码
    比它自己的文档多做一步，而多做的这一步是「在用户没预期的机器上执行命令」。

    多台在线时本来就会拒绝（``_has_local_tool_default_target`` 判为不明确），恰好只剩
    一台在线时反而放行 —— 同一个绑定在两种情况下行为相反，这才是真正说不通的地方。

    拒绝里带上在线清单与两条出路，agent 下一轮就能自己处理（问用户，或按用户指示
    改投）。
    """
    return {
        "success": False,
        "error": (
            f'本对话已绑定执行端 "{bound_name or bound_id}"，但它当前不在线，本次未执行。'
            "不要改投其它机器 —— 用户绑定的就是这一台。"
        ),
        "error_code": "bound_executor_offline",
        "requires_device_id": True,
        "tool_name": function_name,
        "bound_device_id": bound_id,
        "bound_device_name": bound_name,
        "available_executors": [
            {"device_id": ex.get("device_id"), "device_name": ex.get("device_name")}
            for ex in online_executors
        ],
        "hint": (
            "请先与用户确认：是等这台上线，还是换一台跑。换机器时在本次调用传 "
            "device_id，或用 select_default_executor_for_current_session 改绑定。"
        ),
    }


def no_target_refusal() -> Dict[str, Any]:
    return {"success": False, "error": "No online local executor available for this user"}


def browser_device_required_refusal(
    *,
    function_name: str,
    online_executors: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """浏览器工具缺 ``device_id`` 时的拒绝（**不回落到会话默认执行端**）。

    设计决策：浏览器窗口是**物理上长在某一台机器上**的资源，"在哪台机器上开浏览器"必须是调用方
    的明确选择，不能由一个可能是一个月前、被某次 ``select_default_executor_for_current_session``
    悄悄写下的会话默认值来决定 —— 那个绑定对用户不可见、无法清除，却会让 agent 在用户意想不到的
    机器上开窗口/操作页面。

    所以浏览器工具在**数据层要求显式指定**；"默认用哪台"只存在于前端视图层（本机优先 + 用户手选），
    不下沉到工具协议。其它 local_* 工具不受影响，仍可走既有的会话默认回落。
    """
    candidates = [
        {
            "device_id": ex.get("device_id"),
            "device_name": ex.get("device_name"),
            "online": bool(ex.get("online")),
        }
        for ex in (online_executors or [])
        if "executor.browser" in (ex.get("capabilities") or [])
    ]
    if candidates:
        hint = (
            "浏览器窗口是某台机器上的本地资源，必须显式指定在哪台上操作。"
            f"请在本次调用带上 device_id（可选：{', '.join(str(c['device_name'] or c['device_id']) for c in candidates)}）。"
        )
    else:
        hint = "当前没有具备内建浏览器能力（executor.browser）的在线执行端 —— 需要在目标机器上运行 FlopsDesktop。"
    return {
        "success": False,
        "error": f"{function_name} requires an explicit device_id (browser tools never fall back to the session default executor).",
        "error_code": "browser_device_id_required",
        "requires_device_id": True,
        "tool_name": function_name,
        "browser_executors": candidates,
        "hint": hint,
    }


def computer_use_device_required_refusal(
    *,
    function_name: str,
    online_executors: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """桌面控制工具缺 ``device_id`` 时的拒绝（**不回落到会话默认执行端**）。

    与浏览器工具同理：屏幕与键鼠输入是物理设备独占资源，必须由本次调用显式指定目标机器，
    绝不能依赖用户不可见的会话默认绑定而误控其它电脑。
    """
    candidates = [
        {
            "device_id": ex.get("device_id"),
            "device_name": ex.get("device_name"),
            "online": bool(ex.get("online")),
        }
        for ex in (online_executors or [])
        if "executor.computer_use" in (ex.get("capabilities") or [])
    ]
    if candidates:
        hint = (
            "桌面控制（Computer Use）直接操作目标电脑的屏幕与键鼠，必须显式指定 device_id。"
            f"请在本次调用带上 device_id（可选：{', '.join(str(c['device_name'] or c['device_id']) for c in candidates)}）。"
        )
    else:
        hint = "当前没有具备桌面控制能力（executor.computer_use）的在线执行端 —— 需要在目标 macOS 或 Windows 机器上运行 FlopsDesktop。"
    return {
        "success": False,
        "error": f"{function_name} requires an explicit device_id (computer use tools never fall back to the session default executor).",
        "error_code": "computer_use_device_id_required",
        "requires_device_id": True,
        "tool_name": function_name,
        "computer_use_executors": candidates,
        "hint": hint,
    }


__all__ = [
    "SESSION_SCOPED_TOOLS",
    "session_owner_routing",
    "ambiguous_target_refusal",
    "unresolved_selector_refusal",
    "pick_active_device",
    "bound_device_is_offline",
    "bound_device_offline_refusal",
    "no_target_refusal",
    "browser_device_required_refusal",
    "computer_use_device_required_refusal",
]
