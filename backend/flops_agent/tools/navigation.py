"""根导航工具：打开 / 关闭工具包（框架自带）。

工具按路径分包后，模型需要两个动作来改变"这场会话开了什么"：``open_tool_packages`` 与
``close_tool_packages``。它们只操作会话状态（``Runtime.open_packages`` / ``close_packages``，
落盘由框架做），不含任何产品文案；产品层可传自己的工具定义（文案）替换默认。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .registry import DEFAULT_REGISTRY, ToolContext, ToolRegistry

OPEN_TOOL_PACKAGES_DEF: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "open_tool_packages",
        "description": "打开一个或多个工具包（累加）。",
        "parameters": {
            "type": "object",
            "properties": {
                "package_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要打开的工具包路径列表，例如 ['/tools/xxx']",
                }
            },
            "required": ["package_paths"],
        },
    },
}

CLOSE_TOOL_PACKAGES_DEF: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "close_tool_packages",
        "description": "关闭一个或多个工具包。",
        "parameters": {
            "type": "object",
            "properties": {
                "package_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要关闭的工具包路径列表",
                }
            },
            "required": ["package_paths"],
        },
    },
}


async def _session_and_runtime(ctx: ToolContext) -> Any:
    """取本次调用的会话对象：run 内 ctx 直接带；run 外（产品层的测试路径）经 runtime 装载。"""
    runtime = ctx.runtime
    if runtime is None:
        return None, {"success": False, "error": "open/close_tool_packages 需要 Runtime（ctx.runtime 为空）"}
    session = ctx.session
    if session is None:
        session = await runtime.load_session(ctx.conversation_id, owner_id=ctx.user_id)
    return (session, runtime), None


async def _open(arguments: Dict[str, Any], ctx: ToolContext) -> Any:
    got, err = await _session_and_runtime(ctx)
    if err is not None:
        return err
    session, runtime = got
    return runtime.open_packages(session, arguments.get("package_paths"))


async def _close(arguments: Dict[str, Any], ctx: ToolContext) -> Any:
    got, err = await _session_and_runtime(ctx)
    if err is not None:
        return err
    session, runtime = got
    return runtime.close_packages(session, arguments.get("package_paths"))


def register_navigation_tools(
    registry: Optional[ToolRegistry] = None, *,
    open_def: Optional[Dict[str, Any]] = None,
    close_def: Optional[Dict[str, Any]] = None,
) -> None:
    """把开关包两个工具挂到根路径 ``/tools``。``open_def`` / ``close_def`` 传产品层自己的文案。"""
    reg = registry if registry is not None else DEFAULT_REGISTRY
    reg.register_tool("/tools", "open_tool_packages", open_def or OPEN_TOOL_PACKAGES_DEF)
    reg.register_unified_handler("/tools", "open_tool_packages", _open)
    reg.register_tool("/tools", "close_tool_packages", close_def or CLOSE_TOOL_PACKAGES_DEF)
    reg.register_unified_handler("/tools", "close_tool_packages", _close)


__all__ = ["OPEN_TOOL_PACKAGES_DEF", "CLOSE_TOOL_PACKAGES_DEF", "register_navigation_tools"]
