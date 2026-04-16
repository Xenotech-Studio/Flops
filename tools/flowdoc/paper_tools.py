"""
FlowDoc Paper（arxiv HTML）Agent 工具：经 flowdoc-server /api/paper/agent/* 访问。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import httpx

from tools.utils import truncate_tool_output

TOOL_DOC_PAPER_GET_SECTIONS = {
    "type": "function",
    "function": {
        "name": "doc_paper_get_sections",
        "description": (
            "读取 FlowDoc 中 **paper** 类型节点的论文章节结构（一至三级标题），"
            "仅使用**已缓存**的 arXiv 实验性 HTML（与前端「不强制重爬」一致）。"
            "须先用 get_doc_tree 找到 paper 的节点 id。若返回 error_code=html_not_cached，"
            "先调用 doc_paper_bake_html 抓取后再试；若 no_html_available 则该论文可能没有 HTML 版。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "paper 节点的 item id（与 read_doc 所用 id 同源，来自 get_doc_tree）。",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_DOC_PAPER_READ = {
    "type": "function",
    "function": {
        "name": "doc_paper_read",
        "description": (
            "读取 paper 的正文：默认返回**全文纯文本摘录**（有 max_chars 截断）；"
            "指定 section_id（get_sections 返回）、outline_index（同上列表下标）或 "
            "section_path（如 [\"3\",\"2\"] 表示 3.2 节）则返回该**章节**子树内容。"
            "output=text 为纯文本，output=html 为 HTML 片段。仅读已缓存 HTML；"
            "未缓存时须先 doc_paper_bake_html。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "paper 节点 id。"},
                "section_id": {
                    "type": "string",
                    "description": "可选。doc_paper_get_sections 返回的 section_id。",
                },
                "outline_index": {
                    "type": "integer",
                    "description": "可选。章节在 get_sections 列表中的 outline_index。",
                },
                "section_path": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": '可选。章节编号路径，如 ["3","2"] 对应 3.2 节。',
                },
                "max_chars": {
                    "type": "integer",
                    "description": "输出最大字符数（默认 24000，上限 200000）。",
                    "default": 24000,
                },
                "output": {
                    "type": "string",
                    "description": 'text（默认）或 html。',
                    "enum": ["text", "html"],
                    "default": "text",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_DOC_PAPER_BAKE_HTML = {
    "type": "function",
    "function": {
        "name": "doc_paper_bake_html",
        "description": (
            "对 paper 触发 **arXiv HTML 抓取并写入缓存**（Playwright，与前端拉取 HTML 一致）。"
            "在 doc_paper_get_sections / doc_paper_read 报 html_not_cached 时调用。"
            "html_locked 时会失败。无实验性 HTML 时返回 no_html_available。"
            "抓取耗时可能较长；成功后用 get_sections 再读结构。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "paper 节点 id。"},
                "force_refresh": {
                    "type": "boolean",
                    "description": "是否强制重新爬取覆盖缓存（默认 false）。",
                    "default": False,
                },
            },
            "required": ["doc_id"],
        },
    },
}


async def _paper_agent_post(
    base_url: str,
    auth_header: str,
    path_suffix: str,
    json_body: Dict[str, Any],
    *,
    timeout: float = 120.0,
) -> Any:
    url = f"{base_url.rstrip('/')}/api/paper/agent/{path_suffix}"
    headers = {"Authorization": auth_header.strip(), "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(url, headers=headers, json=json_body)
    try:
        return r.json()
    except Exception:
        return {"ok": False, "error": (r.text or "")[:2000] or f"HTTP {r.status_code}"}


def _map_paper_agent_result(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {"success": False, "error": "FlowDoc Paper API 返回非 JSON"}
    if data.get("ok") is True:
        out: Dict[str, Any] = {**data, "success": True}
        out.pop("ok", None)
        return truncate_tool_output(out)
    msg = data.get("error") or data.get("message") or "paper agent 请求失败"
    err_code = data.get("error_code")
    slim: Dict[str, Any] = {
        "success": False,
        "error": msg,
    }
    if err_code:
        slim["error_code"] = err_code
    for k in ("extract_arxiv", "item_id", "arxiv_html_url", "detail", "hint"):
        if k in data and data[k] is not None:
            slim[k] = data[k]
    return slim


async def doc_paper_get_sections_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    data = await _paper_agent_post(
        base_url,
        auth_header,
        "get-sections",
        {"item_id": (doc_id or "").strip()},
        timeout=90.0,
    )
    return _map_paper_agent_result(data)


async def doc_paper_read_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    section_id: Optional[str] = None,
    outline_index: Optional[int] = None,
    section_path: Optional[List[str]] = None,
    max_chars: int = 24000,
    output: str = "text",
) -> dict:
    body: Dict[str, Any] = {"item_id": (doc_id or "").strip(), "max_chars": int(max_chars), "output": output}
    if section_id:
        body["section_id"] = str(section_id).strip()
    if outline_index is not None:
        body["outline_index"] = int(outline_index)
    if section_path:
        body["section_path"] = [str(x) for x in section_path if str(x).strip()]
    data = await _paper_agent_post(base_url, auth_header, "read", body, timeout=90.0)
    return _map_paper_agent_result(data)


async def doc_paper_bake_html_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    force_refresh: bool = False,
) -> dict:
    data = await _paper_agent_post(
        base_url,
        auth_header,
        "bake-html",
        {"item_id": (doc_id or "").strip(), "force_refresh": bool(force_refresh)},
        timeout=300.0,
    )
    return _map_paper_agent_result(data)
