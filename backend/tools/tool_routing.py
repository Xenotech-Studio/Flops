"""Subagent / local-executor tool routing helpers.

Small pure helpers that read the static tool tables to answer routing
questions: which agent-type a subagent tool targets, its required caps, how a
subagent tool translates to an executor call, and whether a tool is
executor-routed.  Split out of tool_defs.py.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from tools.tool_defs import (
    LOCAL_EXECUTOR_TOOLS_BY_DOMAIN,
    LOCAL_TOOL_CAPABILITY_REQUIREMENTS,
    RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS,
    RESOURCE_NODE_TOOLS_BY_DOMAIN,
)


SUBAGENT_TYPES: Dict[str, Dict[str, Any]] = {
    "claude": {
        "label": "Claude Code",
        "requires_executor": True,
        "capability": "executor.claude.agent",
        "executor_run_tool": "local_claude_agent",
        "executor_list_tool": "local_claude_agent_list_sessions",
        "executor_get_tool": "local_claude_agent_get_session",
    },
    "cursor": {
        "label": "Cursor",
        "requires_executor": True,
        "capability": "executor.cursor.agent",
        "executor_run_tool": "local_cursor_agent",
        "executor_list_tool": "local_cursor_agent_list_sessions",
        "executor_get_tool": "local_cursor_agent_get_session",
    },
}


SUBAGENT_TOOL_NAMES = frozenset(
    {"subagent_start", "subagent_continue", "subagent_find_sessions", "subagent_get_session", "subagent_stop"}
)


def _subagent_agent_type(arguments: Any) -> str:
    if isinstance(arguments, dict):
        return str(arguments.get("agent_type") or "").strip().lower()
    return ""


def _subagent_required_caps(function_name: str, arguments: Any) -> List[str]:
    """subagent_* 的能力门是动态的：按 arguments.agent_type 解析；其它工具仍走静态表。"""
    if function_name in SUBAGENT_TOOL_NAMES:
        spec = SUBAGENT_TYPES.get(_subagent_agent_type(arguments))
        if spec and spec.get("capability"):
            return [spec["capability"]]
        return []
    return LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get(function_name) or []


def _subagent_translate_to_executor(function_name: str, args: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:
    """把 subagent_*(executor 类型) 翻译成执行端真实工具名 + 参数。

    返回 (executor_tool_name, executor_args)；无法翻译（未知类型 / Phase 1b 未实现）返回 (None, {})。
    start/continue → run_*_agent；find → *_list_sessions；get/stop 暂未在执行端落地（Phase 1b）。
    """
    a = args if isinstance(args, dict) else {}
    spec = SUBAGENT_TYPES.get(_subagent_agent_type(a)) or {}
    passthrough = ("prompt", "cwd", "model", "timeout_seconds", "stream_idle_timeout_seconds", "device_id")
    if function_name == "subagent_start":
        ea = {k: a[k] for k in passthrough if a.get(k) is not None}
        return spec.get("executor_run_tool"), ea
    if function_name == "subagent_continue":
        ea = {k: a[k] for k in passthrough if a.get(k) is not None}
        sid = str(a.get("session_id") or "").strip()
        if sid:
            ea["resume_session_id"] = sid
        return spec.get("executor_run_tool"), ea
    if function_name == "subagent_find_sessions":
        ea = {
            k: a[k]
            for k in ("cwd", "limit", "device_id", "keyword", "updated_after", "updated_before", "running")
            if a.get(k) is not None
        }
        return spec.get("executor_list_tool"), ea
    if function_name == "subagent_get_session":
        ea = {
            k: a[k]
            for k in ("session_id", "cwd", "device_id", "mode", "offset", "limit", "tail", "keyword", "context")
            if a.get(k) is not None
        }
        return spec.get("executor_get_tool"), ea
    return None, {}


def _is_local_executor_routed_tool(function_name: str) -> bool:
    return (
        bool(function_name and function_name.startswith("local_"))
        or function_name in SUBAGENT_TOOL_NAMES
        or function_name in (
            "install_skill_on_executor",
            "invoke_skill_on_executor",
            "transfer_skill_to_global",
        )
    )


def _required_domain_for_local_executor_tool(function_name: str) -> Optional[str]:
    for dom, tools in LOCAL_EXECUTOR_TOOLS_BY_DOMAIN.items():
        if function_name in tools:
            return dom
    if function_name in ("install_skill_on_executor", "invoke_skill_on_executor", "transfer_skill_to_global"):
        return "/tools/skills"
    return None


# ---- 资源节点路由（Phase 1）：与 executor(local_*) 平行的一条 INVOKE 通道 ----
RESOURCE_NODE_TOOL_NAMES = frozenset(RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS.keys())


def _is_resource_node_routed_tool(function_name: str) -> bool:
    """是否为「经资源节点 INVOKE 执行」的工具（如微信）。与 _is_local_executor_routed_tool 互斥。"""
    return bool(function_name) and function_name in RESOURCE_NODE_TOOL_NAMES


def _resource_node_required_caps(function_name: str) -> List[str]:
    return RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS.get(function_name) or []


def _required_domain_for_resource_node_tool(function_name: str) -> Optional[str]:
    for dom, tools in RESOURCE_NODE_TOOLS_BY_DOMAIN.items():
        if function_name in tools:
            return dom
    return None
