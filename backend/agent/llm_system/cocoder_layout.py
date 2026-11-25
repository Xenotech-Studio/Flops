"""Cocoder 投影：把 agent 自建的终端挂进用户当前对话的代码工作区。

``local_terminal_open`` 是一个**执行端能力**（无头 CLI 上同样成立，见 executor/terminal.py 的
``open_session``）；本模块是它可选的**投影层** —— 把新 term_id 写进会话的 ``cowriter_layout``
分桶（``cocoder.open_files`` 里的 ``term:{deviceId}:{termId}`` 通道），用户客户端的终端面板
于是多出这一个 tab；他点开时客户端连 WS、执行端 ``_attach`` 重放全部 scrollback —— agent 先
干活、用户后来看到全过程。无头环境下这一步写了也无人消费，无副作用。

与 cowriter/coplanner 的两个 apply 同构（同一条 read-modify-write 根 key 的路径，见
``cowriter_layout`` 模块头），但 SSE 帧刻意发**整桶格式**（不带 ``layout_mode``），有两个原因：

1. **不抢焦点。** 单模式 delta 分支在客户端是无条件 ``setChatLayoutMode("cocoder")``：用户正
   在写文档，agent 后台开个终端就把他的左栏掀了。整桶分支按桶里的 ``active_mode`` 决定可见
   mode，我们不动它 —— tab 悄悄加上，用户切过去才看到。
2. **不会漏字段。** 单模式 delta 对缺省字段是破坏性的：不带 ``expanded_keys`` 会把用户的目录
   树全收起、不带 ``preview_file`` 会清掉预览 tab，而且随后被客户端的整桶 persist 固化。整桶
   走的是与 hydrate 同一条代码路径，天然不存在这类遗漏。

**前提：本对话已经开着 Cocoder 工作区**（``project_ids`` 非空）。客户端在没有 root 时会把
``open_files`` 整个丢掉（终端 tab 也在其中），推了也不会显示；而「顺手替用户加一个工作区根」
是另一件事（属于 cocoder_open_workspace_root 那条线），不该由开终端顺带做掉。
"""
from __future__ import annotations

from agent.tools.cocoder_identity import encode_identity, normalize_slot

import logging
import re
from typing import Any, Dict, List, Optional, cast

# 与 cowriter_layout 同一条 read-modify-write 根 key 的路径，模块头已说明；
# 三个私有助手是与之同构的另一 apply（cocoder 而非 cowriter/coplanner）跨文件复用
from agent.llm_system.cowriter_layout import (
    _persist_layout_pair,  # pyright: ignore[reportPrivateUsage]
    _root_layout_base,  # pyright: ignore[reportPrivateUsage]
    _tool_result_ok,  # pyright: ignore[reportPrivateUsage]
    bucketize_cowriter_layout,
)

logger = logging.getLogger(__name__)

TERMINAL_OPEN_TOOL = "local_terminal_open"
TERMINAL_CLOSE_TOOL = "local_terminal_close"

_TERM_PREFIX = "term:"
_TERM_NAME_SEP = "||"
#: agent 自建终端在终端面板上的显示名。第二个起加序号（"Agent 终端 2"）。
_AGENT_TERM_NAME = "Agent 终端"
_AGENT_TERM_NAME_RE = re.compile(r"^Agent 终端(?:\s*(\d+))?$")


def _strs(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    raw = cast(List[Any], raw)
    return [str(x).strip() for x in raw if str(x).strip()]


def _bare_term_key(raw: str) -> str:
    """``term:{dev}:{id}||name`` → ``term:{dev}:{id}``（客户端内存里用的就是这个裸 key）。"""
    i = raw.find(_TERM_NAME_SEP)
    return raw if i < 0 else raw[:i]


def _next_agent_term_name(open_files: List[str]) -> str:
    """按已有的 "Agent 终端 N" 续号。与客户端 openCocoderTerminal 的命名逻辑同款思路：
    从现存名字推导而不是纯计数 —— 关掉几个之后不至于撞名。"""
    max_n = 0
    for raw in open_files:
        if not raw.startswith(_TERM_PREFIX):
            continue
        i = raw.find(_TERM_NAME_SEP)
        if i < 0:
            continue
        m = _AGENT_TERM_NAME_RE.match(raw[i + len(_TERM_NAME_SEP):].strip())
        if m:
            max_n = max(max_n, int(m.group(1)) if m.group(1) else 1)
    return _AGENT_TERM_NAME if max_n == 0 else f"{_AGENT_TERM_NAME} {max_n + 1}"


def apply_cocoder_layout_after_terminal_open(
    conversation: Dict[str, Any],
    conversation_id: str,
    tool_name: str,
    parsed_args: Dict[str, Any],
    result: Any,
    user_id: str = "",
    redis_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """``local_terminal_open`` 成功后把终端挂进 cocoder 桶；返回可经 SSE 下发的整桶帧，否则 None。"""
    if tool_name != TERMINAL_OPEN_TOOL:
        return None
    if not _tool_result_ok(result):
        return None
    # 类型标注是契约；parsed_args 来自模型工具调用参数解析，防模型产出非 dict 参数
    if not isinstance(parsed_args, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
        parsed_args = {}
    if not isinstance(result, dict):
        return None
    result = cast(Dict[str, Any], result)
    # 默认投影；显式传 false 才不投（"这个终端只有我自己用"）。
    if parsed_args.get("show_in_workspace") is False:
        return None
    # device_id 由服务端在结果里补齐（_augment_local_result_with_executor），args 里的只是回退。
    device_id = str(result.get("device_id") or parsed_args.get("device_id") or "").strip()
    term_id = str(result.get("term_id") or "").strip()
    if not device_id or not term_id:
        return None

    base = _root_layout_base(conversation, user_id, conversation_id, redis_client)
    bucket = bucketize_cowriter_layout(base.get("cowriter_layout"))
    cocoder = bucket.get("cocoder")
    if not isinstance(cocoder, dict) or not cocoder:
        return None
    cocoder = normalize_slot(cast(Dict[str, Any], cocoder))
    if not _strs(cocoder.get("project_ids")):
        # 没有工作区根 → 客户端会把 open_files 整个丢掉（见模块头），推了也白推。
        return None

    key = _TERM_PREFIX + encode_identity(device_id, term_id)
    open_files = _strs(cocoder.get("open_files"))
    if any(_bare_term_key(x) == key for x in open_files):
        return None  # 已经在里面了（重放/重试），不重复加也不白发一帧

    slot = dict(cocoder)
    slot["open_files"] = [*open_files, f"{key}{_TERM_NAME_SEP}{_next_agent_term_name(open_files)}"]
    # 终端面板的激活项指向新终端（用户切过去就看到 agent 正在用的那个）；
    # active_file 是**文件 tab 栏**的状态，与终端面板无关，一个字都不能动。
    slot["active_term"] = key
    bucket["cocoder"] = slot
    # active_mode 保持原样：见模块头「不抢焦点」。

    seq = int(base.get("cowriter_layout_seq") or 0) + 1
    conversation["cowriter_layout"] = bucket
    conversation["cowriter_layout_seq"] = seq
    _persist_layout_pair(conversation, user_id, conversation_id, redis_client)
    return {
        "type": "cowriter_layout",
        "conversation_id": conversation_id,
        "seq": seq,
        # 整桶格式（无 layout_mode）：客户端走 hydrate 同款分支。
        "layout": bucket,
    }


def apply_cocoder_layout_after_terminal_close(
    conversation: Dict[str, Any],
    conversation_id: str,
    tool_name: str,
    parsed_args: Dict[str, Any],
    result: Any,
    user_id: str = "",
    redis_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """``local_terminal_close`` 成功后把对应终端 tab 从 cocoder 桶里摘掉；返回整桶 SSE 帧或 None。

    关掉的是 PTY，而 tab 是布局桶里的一条记录 —— 不同步的话用户会留着一个点开就"复活"成空壳
    shell 的死 tab（执行端的 term_open 是 create-or-attach）。attach_only 已经从另一头堵住了
    复活，这里再把记录本身清掉，让「agent 关了终端」在界面上就是"tab 消失"，与用户自己点 X 一致。

    只覆盖**经工具关闭**这一条路：shell 自己 exit、detached TTL 回收都不经过这里，那些由客户端
    的 term_exit / session_gone 分支标成「已结束」。

    摘 tab 是**减法**，与投影那边的"只增"不同，所以判据要严：只摘 device_id + term_id 都对上的
    那一条，绝不碰同名/同设备的其它终端。
    """
    if tool_name != TERMINAL_CLOSE_TOOL:
        return None
    if not _tool_result_ok(result):
        return None
    # 类型标注是契约；parsed_args 来自模型工具调用参数解析，防模型产出非 dict 参数
    if not isinstance(parsed_args, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
        parsed_args = {}
    if not isinstance(result, dict):
        return None
    result = cast(Dict[str, Any], result)
    device_id = str(result.get("device_id") or parsed_args.get("device_id") or "").strip()
    term_id = str(result.get("term_id") or parsed_args.get("term_id") or "").strip()
    if not device_id or not term_id:
        return None

    base = _root_layout_base(conversation, user_id, conversation_id, redis_client)
    bucket = bucketize_cowriter_layout(base.get("cowriter_layout"))
    cocoder = bucket.get("cocoder")
    if not isinstance(cocoder, dict) or not cocoder:
        return None
    cocoder = normalize_slot(cast(Dict[str, Any], cocoder))
    key = _TERM_PREFIX + encode_identity(device_id, term_id)
    open_files = _strs(cocoder.get("open_files"))
    kept = [x for x in open_files if _bare_term_key(x) != key]
    if len(kept) == len(open_files):
        return None  # 这个终端本来就不在布局里（没投影过 / 用户已关掉）——不白发一帧

    slot = dict(cocoder)
    slot["open_files"] = kept
    if str(cocoder.get("active_term") or "").strip() == key:
        # 激活项被摘了：退到剩下的第一个终端，一个都不剩就清空（与客户端 hydrate 的取法一致）。
        remaining = [_bare_term_key(x) for x in kept if x.startswith(_TERM_PREFIX)]
        slot["active_term"] = remaining[0] if remaining else None
    bucket["cocoder"] = slot
    # active_mode 不动：关个终端不该把用户的左栏切走（同投影那边的理由）。

    seq = int(base.get("cowriter_layout_seq") or 0) + 1
    conversation["cowriter_layout"] = bucket
    conversation["cowriter_layout_seq"] = seq
    _persist_layout_pair(conversation, user_id, conversation_id, redis_client)
    return {
        "type": "cowriter_layout",
        "conversation_id": conversation_id,
        "seq": seq,
        "layout": bucket,
    }


__all__ = [
    "TERMINAL_CLOSE_TOOL",
    "TERMINAL_OPEN_TOOL",
    "apply_cocoder_layout_after_terminal_close",
    "apply_cocoder_layout_after_terminal_open",
]
