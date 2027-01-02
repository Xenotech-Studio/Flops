"""Subagent / local-executor tool routing helpers.

Small pure helpers that read the static tool tables to answer routing
questions: which agent-type a subagent tool targets, its required caps, how a
subagent tool translates to an executor call, and whether a tool is
executor-routed.  Split out of tool_defs.py.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple, cast

from flops_agent.tools import DEFAULT_REGISTRY

from agent.tools.tool_defs import (
    LOCAL_TOOL_CAPABILITY_REQUIREMENTS,
    RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS,
)


SUBAGENT_TYPES: Dict[str, Dict[str, Any]] = {
    "grok": {
        "label": "Grok · X 研究", "requires_executor": False, "server_side": True,
        "capability": None, "tracks": ("notify", "none"),
    },
    "claude": {
        "label": "Claude Code",
        "requires_executor": True,
        "capability": "executor.claude.agent",
        "executor_run_tool": "local_claude_agent",
        "executor_list_tool": "local_claude_agent_list_sessions",
        "executor_get_tool": "local_claude_agent_get_session",
        # track（结果关注度/执行模式）允许集：本地 CLI 型三档全支持
        "tracks": ("sync", "notify", "none"),
    },
    "cursor": {
        "label": "Cursor",
        "requires_executor": True,
        "capability": "executor.cursor.agent",
        "executor_run_tool": "local_cursor_agent",
        "executor_list_tool": "local_cursor_agent_list_sessions",
        "executor_get_tool": "local_cursor_agent_get_session",
        "tracks": ("sync", "notify", "none"),
    },
    "codex": {
        "label": "Codex CLI",
        "requires_executor": True,
        "capability": "executor.codex.agent",
        "executor_run_tool": "local_codex_agent",
        "executor_list_tool": "local_codex_agent_list_sessions",
        "executor_get_tool": "local_codex_agent_get_session",
        "tracks": ("sync", "notify", "none"),
    },
    "agy": {
        "label": "Antigravity CLI", "requires_executor": True,
        "capability": "executor.agy.agent", "executor_run_tool": "local_agy_agent",
        "executor_list_tool": "local_agy_agent_list_sessions", "executor_get_tool": "local_agy_agent_get_session",
        "tracks": ("sync", "notify", "none"),
    },
    "flops": {
        # 云端对话型 sub agent：一个新的 Flops conversation 作为可编排子 agent。
        # 不经执行端（server_side），在服务器进程内 self-call chat_stream 驱动。
        "label": "Flops 对话",
        "requires_executor": False,
        "server_side": True,
        "capability": None,
        # flops 型暂不支持 sync（阻塞等云端 run 风险高）；只允许异步两档。
        "tracks": ("notify", "none"),
    },
}


# track（结果关注度/执行模式）的全集与语义见 docs/devdoc/subagent_orchestration_plan.md
SUBAGENT_TRACKS = frozenset({"sync", "notify", "none"})


def _subagent_track(arguments: Any) -> str:
    if isinstance(arguments, dict):
        return str(cast(Dict[str, Any], arguments).get("track") or "").strip().lower()
    return ""


def validate_subagent_title(function_name: str, arguments: Any) -> Optional[str]:
    """Runtime boundary: JSON-schema defaults do not reject unknown fields."""
    if function_name not in ("subagent_start", "subagent_continue"):
        return None
    a: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    if function_name == "subagent_continue" and "title" in a:
        return "subagent_continue 禁止 title 字段；随消息改名请使用 update_title。"
    if function_name == "subagent_start" and "update_title" in a:
        return "subagent_start 使用必填 title，不接受 update_title。"
    field = "title" if function_name == "subagent_start" else "update_title"
    _allow_untitled_start = (
        function_name == "subagent_start"
        and a.get("__direct_subagent_allow_untitled") is True
        and "title" not in a
    )
    if (field == "title" and not _allow_untitled_start) or field in a:
        value = a.get(field)
        if not isinstance(value, str) or not value.strip():
            return f"{field} 必须是非空白字符串。"
    if not isinstance(a.get("prompt"), str) or not a["prompt"].strip():
        return "prompt 必须是非空白字符串；标题管理必须随消息发送。"
    return None


def validate_subagent_track(function_name: str, arguments: Any) -> Optional[str]:
    """校验 subagent_start / subagent_continue 的 track（均必填、按 kind 约束取值）。

    返回 None = 通过；返回字符串 = 拒绝原因（供上层包成 refusal）。
    start 与 continue 的 track 都必填、每次显式给出——continue 不再隐式继承会话原 track
    （隐式继承有状态：依赖注册表未被清空 + 时序正确，实测会断链导致"按后台跑却无后台标识"）。
    显式传参无状态、与 start 对称、报错胜过静默跑错。find/get/stop 不涉及。
    """
    if function_name not in ("subagent_start", "subagent_continue"):
        return None
    kind = _subagent_agent_type(arguments)
    spec = SUBAGENT_TYPES.get(kind)
    if not spec:
        return None  # 未知类型交由 translate/分流层处理，不在此报 track 错
    track = _subagent_track(arguments)
    if not track:
        # start 与 continue 均必填（continue 不再隐式继承）：
        return "参数 track 必填（无默认）：sync=阻塞等结果、notify=异步完成后通知、none=异步不追踪。请显式选一个。"
    if track not in SUBAGENT_TRACKS:
        return f"track 取值非法：{track!r}。只能是 sync / notify / none。"
    allowed = spec.get("tracks") or SUBAGENT_TRACKS
    if track not in allowed:
        return (
            f"{spec.get('label') or kind} 型不支持 track={track}；"
            f"可用：{'/'.join(allowed)}。（flops 型只支持 notify/none）"
        )
    return None


def normalize_local_browser_console_arguments(arguments: Any) -> Dict[str, Any]:
    """Drop strict-gateway filler fields before dispatching the Console tool."""
    raw: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    action = str(raw.get("action") or "query")
    out: Dict[str, Any] = {"action": action}
    for key in ("window_id", "device_id"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    if action == "clear":
        return out
    if raw.get("levels"):
        out["levels"] = raw["levels"]
    for key in ("since_seq", "limit"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    document_scope = str(raw.get("document_scope") or "all")
    out["document_scope"] = document_scope
    if document_scope == "specified":
        out["document_seq"] = raw.get("document_seq")
    return out


def normalize_local_computer_window_observe_arguments(arguments: Any) -> Dict[str, Any]:
    """Normalize neutral collaboration_decision fillers before executor dispatch.

    - Omitted / None / empty string / 'none' are dropped so normal observations
      never transmit a state-mutating collaboration decision.
    - 'allow_for_binding' and 'keep_paused' are trimmed and forwarded.
    - Unknown strings or non-string values are preserved verbatim so the executor
      and Desktop fail closed with invalid_arguments instead of silently coercing.
    """
    raw: Dict[str, Any] = cast(Dict[str, Any], arguments) if isinstance(arguments, dict) else {}
    out: Dict[str, Any] = dict(raw)
    if "collaboration_decision" not in out:
        return out
    decision = out["collaboration_decision"]
    if decision is None:
        out.pop("collaboration_decision", None)
        return out
    if isinstance(decision, str):
        trimmed = decision.strip()
        if trimmed in ("", "none"):
            out.pop("collaboration_decision", None)
            return out
        if trimmed in ("allow_for_binding", "keep_paused"):
            out["collaboration_decision"] = trimmed
            return out
    return out


SUBAGENT_TOOL_NAMES = frozenset(
    {"subagent_start", "subagent_continue", "subagent_find_sessions", "subagent_get_session", "subagent_stop", "subagent_list_models"}
)


def _subagent_agent_type(arguments: Any) -> str:
    if isinstance(arguments, dict):
        return str(cast(Dict[str, Any], arguments).get("agent_type") or "").strip().lower()
    return ""


def _subagent_required_caps(function_name: str, arguments: Any) -> List[str]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 server.py 引用
    """按工具及参数决定执行端能力门。"""
    if function_name in SUBAGENT_TOOL_NAMES:
        spec = SUBAGENT_TYPES.get(_subagent_agent_type(arguments))
        if spec and spec.get("capability"):
            return [spec["capability"]]
        return []
    required = LOCAL_TOOL_CAPABILITY_REQUIREMENTS.get(function_name) or []
    if function_name == "local_browser_scroll" and isinstance(arguments, dict):
        args = cast(Dict[str, Any], arguments)
        # Match the Core's coordinate-mode selector. Older Core builds would
        # otherwise ignore the coordinate fields and scroll the document down.
        if args.get("mode") == "coordinates" or any(
            key in args for key in ("x", "y", "delta_x", "delta_y", "modifiers")
        ):
            return [*required, "executor.browser.pointer.v1"]
    return required


def _subagent_translate_to_executor(function_name: str, args: Dict[str, Any]) -> Tuple[Optional[str], Dict[str, Any]]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 server.py 引用
    """把 subagent_*(executor 类型) 翻译成执行端真实工具名 + 参数。

    返回 (executor_tool_name, executor_args)；无法翻译（未知类型 / Phase 1b 未实现）返回 (None, {})。
    start/continue → run_*_agent；find → *_list_sessions；get/stop 暂未在执行端落地（Phase 1b）。
    """
    a = args if isinstance(args, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance] —— args 来自 LLM 工具调用参数，运行时类型不受静态声明保证
    spec = SUBAGENT_TYPES.get(_subagent_agent_type(a)) or {}
    passthrough = ("prompt", "cwd", "model", "timeout_seconds", "stream_idle_timeout_seconds", "device_id", "title", "update_title")
    # track 是服务端概念，执行端只认 background：notify/none → 异步 spawn（bg_task_registry 托管，
    # 完成发 task_finished）；sync → 阻塞（原路径，不带 background）。旧执行端不识别 background 时会
    # 忽略并同步返回（服务端据「结果有无 task_id」判定实际是否异步，见 _execute_via_executor）。
    _is_async = _subagent_track(a) in ("notify", "none")
    if function_name == "subagent_list_models":
        return "local_subagent_list_models", {k: a[k] for k in ("agent_type", "cwd", "refresh", "device_id") if k in a}
    if function_name == "subagent_start":
        ea = {k: a[k] for k in passthrough if a.get(k) is not None}
        if not (a.get("__direct_subagent_allow_untitled") is True and "title" not in a):
            ea["_subagent_title_v1"] = True
        if _is_async:
            ea["background"] = True
            ea["_subagent_track"] = _subagent_track(a)
        return spec.get("executor_run_tool"), ea
    if function_name == "subagent_continue":
        ea = {k: a[k] for k in passthrough if a.get(k) is not None}
        ea["_subagent_title_v1"] = True
        sid = str(a.get("session_id") or "").strip()
        if sid:
            ea["resume_session_id"] = sid
        if _is_async:
            ea["background"] = True
            ea["_subagent_track"] = _subagent_track(a)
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
            for k in ("session_id", "cwd", "device_id", "mode", "offset", "limit", "tail", "keyword", "context", "rounds_mode")
            if a.get(k) is not None
        }
        return spec.get("executor_get_tool"), ea
    return None, {}


# ---- 路由判定：问注册表 ----
# 「哪个工具归执行端 / 归资源节点」不再是这里的一张名单，而是每个工具**登记时的 route 标注**
#（框架 register_tool(route=…)；分流本身在框架 dispatch）。下面几个函数只是注册表查询的旧名壳，
# 供 server.py / chat_toolset / chat_dispatch 的既有调用点使用。

#: 资源节点通道的路由标注（与框架 ROUTE_EXECUTOR 并列；识别在 chat_dispatch 的资源节点执行器）。
ROUTE_RESOURCE_NODE = "resource_node"


def _is_local_executor_routed_tool(function_name: str) -> bool:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 server.py / tools/chat_toolset.py 引用
    return DEFAULT_REGISTRY.is_executor_routed(function_name)


def _required_domain_for_local_executor_tool(function_name: str) -> Optional[str]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 server.py / tools/chat_toolset.py 引用
    return DEFAULT_REGISTRY.domain_of(function_name)


# ---- 资源节点路由（Phase 1）：与 executor(local_*) 平行的一条 INVOKE 通道 ----
RESOURCE_NODE_TOOL_NAMES = frozenset(RESOURCE_NODE_TOOL_CAPABILITY_REQUIREMENTS.keys())


def _is_resource_node_routed_tool(function_name: str) -> bool:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 tools/chat_toolset.py / tools/chat_dispatch.py 引用
    """是否为「经资源节点 INVOKE 执行」的工具（如微信）。与 _is_local_executor_routed_tool 互斥。"""
    return DEFAULT_REGISTRY.route_of(function_name) == ROUTE_RESOURCE_NODE


def _required_domain_for_resource_node_tool(function_name: str) -> Optional[str]:  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 tools/chat_toolset.py 引用
    return DEFAULT_REGISTRY.domain_of(function_name)
