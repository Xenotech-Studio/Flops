"""
FlowDoc Transcription（会议记录 / 转写）Agent 工具：经 flowdoc-server
/api/transcription/agent/read 读取 transcription 类型文档里的转写正文
（transcription-entry 块）。仿照 paper_tools.py，但只做纯读取——没有章节、
没有 bake/pending、没有导入。

Wiring（与 paper 一致，见 Flops/server.py）：
  * 顶部 import ``TOOL_DOC_TRANSCRIPTION_READ`` + ``doc_transcription_read_handler``
    （或直接 ``register_transcription_tools``）
  * ``init_tool_registry()`` 里调用 ``register_transcription_tools(register_tool)``
  * ``execute_tool`` 加一条 ``elif function_name == "doc_transcription_read"`` 分支，
    注入 ``base_url`` / ``auth_header`` 后调 handler（与 doc_paper_read 分支同款）。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, cast

import httpx

from agent.tool_system.output_truncate import truncate_tool_output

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
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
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
    msg = data.get("error") or data.get("message") or "transcription agent 请求失败"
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


def register_transcription_tools(register_tool: Callable[..., None]) -> None:
    """在 init_tool_registry 中调用：把 doc_transcription_read 注册到子包 /tools/flowdoc/transcription。"""
    register_tool(
        "/tools/flowdoc/transcription",
        "doc_transcription_read",
        TOOL_DOC_TRANSCRIPTION_READ,
        doc_transcription_read_handler,
    )
