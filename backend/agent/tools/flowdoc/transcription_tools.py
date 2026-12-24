"""
FlowDoc Transcription（会议记录 / 转写）Agent 工具：创建节点、结构化读写。
正文经 /api/transcription/agent/{read,write} 使用真正的 transcription-entry 块。
register_transcription_tools 注册子包；server.py 的统一 adapter 注入 base_url/auth_header。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, cast

import httpx
from infra.device_attribution import origin_headers

from agent.tools.output_truncate import truncate_tool_output
from agent.tools.flowdoc.client import create_tree_item

logger = logging.getLogger(__name__)

TOOL_DOC_TRANSCRIPTION_READ = {
    "type": "function",
    "function": {
        "name": "doc_transcription_read",
        "description": (
            "读取 FlowDoc 中 **transcription（会议记录 / 转写）** 类型节点的转写正文"
            "（transcription-entry 块，含说话人与时间线）。transcription 节点**不要**用 `doc_read`"
            "（那是富文本 Markdown）——须用本工具。默认返回**纯文本摘录**（有 max_chars 截断）；"
            "output=json 时返回结构化条目。须先用 get_doc_tree 找到 transcription 节点 id。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "transcription 节点的 item id（与 read_doc 所用 id 同源，来自 get_doc_tree）。",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "输出最大字符数（默认 24000，上限 200000）。",
                    "default": 24000,
                },
                "output": {
                    "type": "string",
                    "description": "text（默认，纯文本摘录）或 json（结构化转写条目）。",
                    "enum": ["text", "json"],
                    "default": "text",
                },
            },
            "required": ["doc_id"],
        },
    },
}


TOOL_DOC_TRANSCRIPTION_WRITE = {
    "type": "function",
    "function": {
        "name": "doc_transcription_write",
        "description": (
            "结构化写入会议记录 / 对话 / 转写，生成真正的 transcription-entry 块，保留说话人和时间线。"
            "transcription 节点必须用本工具，禁止用 doc_write_as_md。"
            "mode=append 追加；replace（默认）覆盖全部正文，已有内容应先 doc_transcription_read，"
            "仅在用户要求重写时覆盖。metadata 只更新提供的键，null 清空该键。"
            "entry_count 返回本次写入条数。新节点先用 doc_transcription_create。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "transcription 节点 id。"},
                "mode": {"type": "string", "enum": ["replace", "append"], "default": "replace"},
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "speaker": {"type": ["string", "null"]},
                            "time": {
                                "type": ["string", "null"],
                                "description": "HH:MM:SS；未知时省略、null 或空字符串。",
                                "pattern": r"^(?:[0-9]{2}:[0-5][0-9]:[0-5][0-9])?$",
                            },
                            "content": {"type": "string", "description": "该条发言的纯文本。"},
                        },
                        "required": ["content"],
                        "additionalProperties": False,
                    },
                },
                "metadata": {
                    "type": "object",
                    "properties": {
                        "time": {"type": ["string", "null"], "description": "会议时间。"},
                        "location": {"type": ["string", "null"]},
                        "speakerList": {"type": ["array", "null"], "items": {"type": "string"}},
                    },
                    "additionalProperties": False,
                },
            },
            "required": ["doc_id", "entries"],
        },
    },
}


TOOL_DOC_TRANSCRIPTION_CREATE = {
    "type": "function",
    "function": {
        "name": "doc_transcription_create",
        "description": "在侧栏树中创建 transcription（会议记录 / 转写）节点，返回 doc_id；随后用 doc_transcription_write 写结构化条目。",
        "parameters": {
            "type": "object",
            "properties": {
                "parent_id": {
                    "type": "string",
                    "description": "可选。父节点 id；省略或空字符串 \"\" 表示用户正式根目录。正式会议记录/转写属用户交付物，应放入正式目录（遵从指定目录或结合上下文与 doc_get_tree 合理落位；真不清楚时用 ask_user_question 给出真实目录选项）；仅临时/过程性草稿或用户明确要求放「Flops草稿区」时才传 \"@drafts\"。",
                },
                "title": {"type": "string", "description": "会议记录标题。"},
            },
            "required": ["title"],
        },
    },
}


async def _transcription_agent_post(
    base_url: str,
    auth_header: str,
    path_suffix: str,
    json_body: Dict[str, Any],
    *,
    timeout: float = 90.0,
) -> Any:
    url = f"{base_url.rstrip('/')}/api/transcription/agent/{path_suffix}"
    headers = {"Authorization": auth_header.strip(), "Content-Type": "application/json"}
    # FlowDoc 内部兄弟调用：强制直连，不读进程 proxy env（否则重演 502）
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, headers=origin_headers()) as client:
        r = await client.post(url, headers=headers, json=json_body)
    try:
        return r.json()
    except Exception:
        return {"ok": False, "error": (r.text or "")[:2000] or f"HTTP {r.status_code}"}


def _map_transcription_agent_result(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {"success": False, "error": "FlowDoc Transcription API 返回非 JSON"}
    data = cast(Dict[str, Any], data)
    if data.get("ok") is True:
        out: Dict[str, Any] = {**data, "success": True}
        out.pop("ok", None)
        return truncate_tool_output(out)
    msg = data.get("error") or data.get("message") or data.get("detail") or "transcription agent 请求失败"
    err_code = data.get("error_code")
    slim: Dict[str, Any] = {
        "success": False,
        "error": msg,
    }
    if err_code:
        slim["error_code"] = err_code
    for k in ("item_id", "detail", "hint"):
        if k in data and data[k] is not None:
            slim[k] = data[k]
    return slim


async def doc_transcription_read_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    max_chars: int = 24000,
    output: str = "text",
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "doc_id": (doc_id or "").strip(),
        "max_chars": int(max_chars),
        "output": output,
    }
    data = await _transcription_agent_post(base_url, auth_header, "read", body, timeout=90.0)
    return _map_transcription_agent_result(data)


async def doc_transcription_write_handler(
    doc_id: str,
    entries: list[Dict[str, Any]],
    *,
    base_url: str,
    auth_header: str,
    mode: str = "replace",
    metadata: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"doc_id": (doc_id or "").strip(), "mode": mode, "entries": entries}
    if metadata is not None:
        body["metadata"] = metadata
    data = await _transcription_agent_post(base_url, auth_header, "write", body)
    return _map_transcription_agent_result(data)


async def doc_transcription_create_handler(
    title: str,
    parent_id: str = "",
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    item = await create_tree_item(
        base_url, auth_header, name=title, item_type="transcription", parent_id=parent_id or None,
    )
    doc_id = item.get("id")
    if not doc_id:
        return {"success": False, "error": "FlowDoc 未返回文档 ID"}
    return {"success": True, "doc_id": doc_id, "message": "已创建会议记录；请用 doc_transcription_write 写入结构化条目。"}


def register_transcription_tools(register_tool: Callable[..., None]) -> None:
    """注册 /tools/flowdoc/transcription 的创建、读、写工具。"""
    register_tool(
        "/tools/flowdoc/transcription",
        "doc_transcription_read",
        TOOL_DOC_TRANSCRIPTION_READ,
        doc_transcription_read_handler,
    )
    register_tool(
        "/tools/flowdoc/transcription", "doc_transcription_write",
        TOOL_DOC_TRANSCRIPTION_WRITE, doc_transcription_write_handler,
    )
    register_tool(
        "/tools/flowdoc/transcription", "doc_transcription_create",
        TOOL_DOC_TRANSCRIPTION_CREATE, doc_transcription_create_handler,
    )
