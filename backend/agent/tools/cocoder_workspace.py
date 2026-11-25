"""Cocoder 工作区只读快照（纯服务端工具 ``cocoder_workspace_state``）。

用户在客户端右侧 Cocoder 里打开着哪些根目录 / 文件 tab / 终端 / Git 面板，这份状态**本来就在
服务端**：客户端每次改动都经 ``POST /api/conversations/{cid}/cowriter_layout`` 落到会话根 meta 的
``cowriter_layout.cocoder`` 桶（见 server.py 该端点的 coplanner/cocoder 分支）。所以本工具不新增
任何链路——读根 key（``llm_system.cowriter_layout._root_layout_base``，与布局写者同一条 read 路径），
把桶拆成 agent 好读的结构即可。**只读，不写回任何状态、不碰用户设备。**

桶结构（服务端字段白名单重建，见 server.py）::

    {"project_ids": [...], "active_project_id": "...", "open_files": [...],
     "active_file": "...", "preview_file": "...", "active_term": "...",
     "expanded_keys": [...], "safe_mode": bool}

其中 ``open_files`` 是一条**复合字符串通道**（服务端不认新字段，客户端只好把三类 tab 混在一起
落库），三种前缀各有编码（前端事实源：``FlopsDesktop/src/cocoder-ui-core/lib/cocoderIdentity.js``，
根、Git、磁盘透镜与终端共用）：

* 文件 tab：``{deviceId}:{absPath}``——与 ``project_ids`` 里的 root id 同构；设备部分使用版本化转义，兼容旧自有设备及共享布局。
* Git tab：``git:{deviceId}:{absPath}``——文件 key 多一层 ``git:`` 前缀；与文件 tab 同住一条 tab 栏，
  因此它也可能是 ``active_file``。
* 终端：``term:{deviceId}:{termId}||{name}``——住底部终端面板（与 tab 栏分开），``active_term``
  另记且存的是**裸 key**（不带 ``||name``）。名字是用户起的，仅编码在落库 key 里。
"""
from __future__ import annotations

from agent.tools.cocoder_identity import decode_identity, encode_identity, normalize_slot
from infra import redis_clients
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

from agent.tools.output_truncate import truncate_tool_output
from agent.llm_system.cowriter_layout import (
    _root_layout_base,  # pyright: ignore[reportPrivateUsage]
    bucketize_cowriter_layout,
)
from agent.tools.registry import ToolContext

logger = logging.getLogger(__name__)

_GIT_PREFIX = "git:"
_TERM_PREFIX = "term:"
_TERM_NAME_SEP = "||"


def _split_device_and_path(s: str) -> Optional[Tuple[str, str]]:
    """``{deviceId}:{absPath}`` → ``(deviceId, path)``；deviceId 或 path 为空视作畸形（None）。

    严格版，用于 git / term 前缀（对齐前端 parseGitTabKey / parseTerminalKey 的 ``i <= 0 → null``）。
    """
    device_id, path = decode_identity(s)
    if not device_id or not path:
        return None
    return device_id, path


def _parse_root(raw: str) -> Optional[Dict[str, str]]:
    """root id / 文件 key → ``{device_id, path}``（对齐前端 parseRootId：无冒号则 deviceId 为空）。"""
    device_id, path = decode_identity(raw)
    if not path:
        return None
    return {"device_id": device_id, "path": path}


def _parse_terminal(raw: str) -> Optional[Dict[str, str]]:
    """``term:{deviceId}:{termId}[||name]`` → ``{device_id, term_id, name, _bare}``。

    termId 是纯 hex，``|`` 不会出现在名字之前，故**首个** ``||`` 即名字分界（名字本身可含 ``||``）。
    ``_bare`` 是去掉名字后的裸 key，用于与 ``active_term`` 比对（客户端存的是裸 key）。
    """
    rest = raw[len(_TERM_PREFIX):]
    parsed = _split_device_and_path(rest)
    if parsed is None:
        return None
    device_id, tail = parsed
    j = tail.find(_TERM_NAME_SEP)
    if j < 0:
        term_id, name = tail, ""
    else:
        term_id, name = tail[:j], tail[j + len(_TERM_NAME_SEP):]
    if not term_id:
        return None
    return {
        "device_id": device_id,
        "term_id": term_id,
        "name": name,
        "_bare": _TERM_PREFIX + encode_identity(device_id, term_id),
    }


def cocoder_workspace_state_from_bucket(bucket: Dict[str, Any]) -> Dict[str, Any]:
    """``cowriter_layout`` 分桶 → 工具返回结构。纯函数（无 IO），便于单测/离线自测。"""
    cocoder_raw = bucket.get("cocoder")
    active_mode = str(bucket.get("active_mode") or "default").strip().lower()
    if not isinstance(cocoder_raw, dict) or not cocoder_raw:
        return {
            "success": True,
            "open": False,
            "active_mode": active_mode,
            "roots": [],
            "open_files": [],
            "git_tabs": [],
            "lens_tabs": [],
            "terminals": [],
            "safe_mode": False,
            "message": "本对话当前没有打开的 Cocoder 工作区（用户未在客户端右侧打开代码工作区，或已全部关闭）。",
        }
    cocoder = normalize_slot(cast(Dict[str, Any], cocoder_raw))

    def _strs(key: str) -> List[str]:
        raw = cocoder.get(key)
        if not isinstance(raw, list):
            return []
        raw_list = cast(List[Any], raw)
        return [str(x).strip() for x in raw_list if str(x).strip()]

    active_file = str(cocoder.get("active_file") or "").strip()
    preview_file = str(cocoder.get("preview_file") or "").strip()
    active_term = str(cocoder.get("active_term") or "").strip()
    active_root = str(cocoder.get("active_project_id") or "").strip()

    roots: List[Dict[str, Any]] = []
    for raw in _strs("project_ids"):
        r = _parse_root(raw)
        if r is None:
            continue
        roots.append({**r, "active": raw == active_root})

    open_files: List[Dict[str, Any]] = []
    git_tabs: List[Dict[str, Any]] = []
    lens_tabs: List[Dict[str, Any]] = []
    terminals: List[Dict[str, Any]] = []
    for raw in _strs("open_files"):
        if raw.startswith("pref:"):
            continue
        if raw.startswith(("lens:", "lensp:")):
            pending = raw.startswith("lensp:")
            parsed = _split_device_and_path(raw[6 if pending else 5:])
            if parsed:
                lens_tabs.append({"device_id": parsed[0], "path": parsed[1], "pending": pending, "active": raw == active_file})
            continue
        if raw.startswith(_TERM_PREFIX):
            t = _parse_terminal(raw)
            if t is None:
                continue
            terminals.append({
                "device_id": t["device_id"],
                "term_id": t["term_id"],
                "name": t["name"],
                "active": bool(active_term) and t["_bare"] == active_term,
            })
            continue
        if raw.startswith(_GIT_PREFIX):
            g = _split_device_and_path(raw[len(_GIT_PREFIX):])
            if g is None:
                continue
            # git tab 与文件 tab 同住一条 tab 栏 → 它的「激活」也由 active_file 决定。
            git_tabs.append({
                "device_id": g[0],
                "repo_path": g[1],
                "active": raw == active_file,
            })
            continue
        f = _parse_root(raw)
        if f is None:
            continue
        open_files.append({
            **f,
            "active": raw == active_file,
            # 预览 tab（VS Code 风格的临时 tab，标签斜体）：与 active 各自独立，可能不是同一个。
            "preview": bool(preview_file) and raw == preview_file,
        })

    return {
        "success": True,
        "open": True,
        "active_mode": active_mode,
        "roots": roots,
        "open_files": open_files,
        "git_tabs": git_tabs,
        "lens_tabs": lens_tabs,
        "terminals": terminals,
        # 保护模式：开启后前端**停自动保存** → 用户编辑器里的内容可能与磁盘上的文件不一致。
        "safe_mode": bool(cocoder.get("safe_mode")),
    }


async def cocoder_workspace_state_handler(
    user_id: str,
    conversation_id: str,
    redis_client: Any = None,
) -> Dict[str, Any]:
    """读会话根 meta 的 ``cowriter_layout.cocoder`` 桶，返回当前 Cocoder 工作区快照（只读）。"""
    uid = str(user_id or "").strip()
    cid = str(conversation_id or "").strip()
    if not uid or not cid:
        return {"success": False, "error": "缺少 user_id / conversation_id（本工具只看当前对话）"}
    r = redis_client if redis_client is not None else redis_clients.redis_client_user
    if r is None:
        return {"success": False, "error": "Redis 不可用，无法读取会话布局状态"}
    # 与布局的两个写者同一条 read 路径：只有根 key 才是「用户此刻真正开着哪些 tab」的真相。
    meta = _root_layout_base({}, uid, cid, r)
    bucket = bucketize_cowriter_layout(meta.get("cowriter_layout"))
    return truncate_tool_output(cocoder_workspace_state_from_bucket(bucket))


async def _u_cocoder_workspace_state(arguments: Dict[str, Any], ctx: "ToolContext") -> Dict[str, Any]:
    """统一签名 adapter：本工具无参数，user_id / conversation_id 全取自 ctx。"""
    _ = arguments
    return await cocoder_workspace_state_handler(
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
    )


TOOL_COCODER_WORKSPACE_STATE: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "cocoder_workspace_state",
        "description": (
            "查看**本对话**的 Cocoder 工作区状态：用户此刻在客户端右侧代码工作区里打开着哪些根目录、"
            "文件 tab（哪个激活、哪个是预览 tab）、终端（含用户起的名字）与 Git 面板。"
            "纯服务端只读（读会话布局状态），无参数，不访问用户设备、不改动任何状态。"
            "用户提到「我打开的这个文件」「刚才那个终端」「这个仓库」却没给路径时，先用它对齐，"
            "不要凭猜测选路径。返回里的 device_id 即执行端 ID，可直接用于 local_* 工具的 device_id 参数；"
            "返回的 terminals[].term_id 可直接喂 local_terminal_send（往该面板终端打字）/ local_terminal_read（回看输出）。"
            "safe_mode=true 表示用户开了保护模式（前端停自动保存），编辑器里的内容可能与磁盘不一致。"
            "未开工作区时返回 open=false。属根级工具，无需先打开工具包。"
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}


def register_cocoder_workspace_tools(
    register_tool: Callable[[str, str, Dict[str, Any], Optional[Callable[..., Any]]], None],
    register_unified_handler: Callable[[str, str, Callable[[Dict[str, Any], "ToolContext"], Any]], None],
) -> None:
    """在 init_tool_registry 中调用：把 cocoder_workspace_state 注册到根包 /tools。

    根级常驻（对标 memory_recall / select_default_executor_for_current_session）：它回答的是
    「当前对话此刻的状态」，模型问出这个问题时不该先被要求 open_tool_packages。
    """
    register_tool("/tools", "cocoder_workspace_state", TOOL_COCODER_WORKSPACE_STATE, cocoder_workspace_state_handler)
    register_unified_handler("/tools", "cocoder_workspace_state", _u_cocoder_workspace_state)


__all__ = [
    "TOOL_COCODER_WORKSPACE_STATE",
    "cocoder_workspace_state_from_bucket",
    "cocoder_workspace_state_handler",
    "register_cocoder_workspace_tools",
]
