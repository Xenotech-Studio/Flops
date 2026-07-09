"""飞书同步 Agent 工具：列出某文档的同步目标、触发推送、查看同步概览。

飞书同步子系统住在 flowdoc-server；本模块是 Flops 侧的工具定义 + 处理器，全部经 HTTP
（见 client.py）转发，与 flowbase / paper 工具同构。触发推送时正文用与 doc_read 相同的
导出链路（crawl_export_doc 爬前端 export 页拿 Markdown），再 POST 给 push-all——因为
flowdoc-server 不解码 Yjs，正文须由前端序列化后带上。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from tools.feishu_sync.client import list_targets, push_all, get_overview
from tools.flowdoc.crawler import crawl_export_doc

logger = logging.getLogger(__name__)

_STATUS_CN = {"ok": "已同步", "syncing": "同步中", "error": "失败", "never": "未同步"}


def _access_token(auth_header: Optional[str]) -> str:
    """从 'Bearer xxx' 提取裸 token（供 crawl_export_doc 用）。"""
    s = (auth_header or "").strip()
    return s[7:].strip() if s.lower().startswith("bearer ") else s


# ── 工具定义（litellm 风格）─────────────────────────────────────────────────

TOOL_FEISHU_SYNC_LIST_TARGETS = {
    "type": "function",
    "function": {
        "name": "feishu_sync_list_targets",
        "description": (
            "列出某篇 FlowDoc 文档配置的**飞书同步目标**（一篇文档可绑多个飞书云文档）。"
            "每个目标返回：飞书文档链接、所用飞书账号、最近同步状态（已同步/同步中/失败/未同步）、"
            "最近同步时间、以及飞书端是否有外部改动（drifted）。用于在触发推送前查看有哪些目标、状态如何。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "FlowDoc 文档 id（doc_get_tree 中的完整节点 id，一般 12 位十六进制）。",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_FEISHU_SYNC_PUSH = {
    "type": "function",
    "function": {
        "name": "feishu_sync_push",
        "description": (
            "把某篇 FlowDoc 文档的**最新正文推送到它配置的全部飞书同步目标**（单向 FlowDoc → 飞书，"
            "增量优先、必要时全量覆盖）。正文由服务端从该文档导出为 Markdown 后推送，无需手动提供内容。"
            "该文档若尚未配置任何同步目标，会返回提示（先在 FlowDoc 前端「同步管理」里添加目标）。"
            "返回每个目标的成功/失败情况。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "要推送的 FlowDoc 文档 id。",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_FEISHU_SYNC_OVERVIEW = {
    "type": "function",
    "function": {
        "name": "feishu_sync_overview",
        "description": (
            "查看**同步概览**：列出所有配置了飞书同步目标的 FlowDoc 文档，每篇含标题、同步目标数量、"
            "聚合状态、最近同步时间。用于全局盘点哪些文档设了同步、整体状态如何。无参数。"
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


# ── 处理器 ──────────────────────────────────────────────────────────────────

async def feishu_sync_list_targets_handler(
    *, args: dict, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored
) -> dict:
    doc_id = str((args or {}).get("doc_id") or "").strip()
    if not doc_id:
        return {"success": False, "error": "doc_id 不能为空"}
    targets = await list_targets(base_url, auth_header, doc_id)
    simplified = [
        {
            "target_id": t.get("target_id"),
            "feishu_url": t.get("external_url"),
            "account": t.get("credential_label") or t.get("credential_feishu_name"),
            "status": _STATUS_CN.get(t.get("last_status"), t.get("last_status")),
            "last_synced_at": t.get("last_synced_at"),
            "last_error": t.get("last_error"),
            "drifted": t.get("drifted"),
        }
        for t in (targets or [])
    ]
    return {
        "success": True,
        "doc_id": doc_id,
        "target_count": len(simplified),
        "targets": simplified,
        "message": (
            f"该文档有 {len(simplified)} 个飞书同步目标。"
            if simplified
            else "该文档还没有配置任何飞书同步目标。"
        ),
    }


async def feishu_sync_push_handler(
    *, args: dict, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored
) -> dict:
    doc_id = str((args or {}).get("doc_id") or "").strip()
    if not doc_id:
        return {"success": False, "error": "doc_id 不能为空"}

    # 先确认有目标，避免白爬一次正文
    targets = await list_targets(base_url, auth_header, doc_id)
    if not targets:
        return {
            "success": False,
            "error": "该文档还没有配置任何飞书同步目标，请先在 FlowDoc「同步管理」里添加。",
        }

    # 正文：与 doc_read 同源，爬前端 export 页导出 Markdown（flowdoc-server 不解码 Yjs）
    exported = await crawl_export_doc(base_url, doc_id, _access_token(auth_header))
    if not isinstance(exported, dict) or not exported.get("success"):
        return {
            "success": False,
            "error": "导出文档正文失败：" + str((exported or {}).get("error") or "unknown"),
        }
    markdown = exported.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return {"success": False, "error": "文档正文为空，已跳过（避免用空内容覆盖飞书文档）。"}

    result = await push_all(base_url, auth_header, doc_id, content=markdown, title="")
    total = result.get("total", len(targets))
    succeeded = result.get("succeeded", 0)
    failed = result.get("failed", 0)
    return {
        "success": failed == 0,
        "doc_id": doc_id,
        "total": total,
        "succeeded": succeeded,
        "failed": failed,
        "results": result.get("results", []),
        "message": f"推送到全部目标：{succeeded} 成功 / {total}" + (f"，{failed} 失败" if failed else "。"),
    }


async def feishu_sync_overview_handler(
    *, args: dict, base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored
) -> dict:
    docs = await get_overview(base_url, auth_header)
    simplified = [
        {
            "doc_id": d.get("flowdoc_doc_id"),
            "title": d.get("title"),
            "target_count": d.get("target_count"),
            "status": _STATUS_CN.get(d.get("status"), d.get("status")),
            "last_synced_at": d.get("last_synced_at"),
        }
        for d in (docs or [])
    ]
    return {
        "success": True,
        "doc_count": len(simplified),
        "docs": simplified,
        "message": f"共有 {len(simplified)} 篇文档配置了飞书同步。",
    }


_HANDLERS = {
    "feishu_sync_list_targets": feishu_sync_list_targets_handler,
    "feishu_sync_push": feishu_sync_push_handler,
    "feishu_sync_overview": feishu_sync_overview_handler,
}


async def execute_feishu_sync_tool(
    function_name: str, args: Any, *, base_url: Optional[str] = None, auth_header: Optional[str] = None
) -> dict:
    """分发一次 ``feishu_sync_*`` 工具调用。client 抛出的 ValueError（含 ApiError）转成
    ``{"success": False, "error": ...}``，让 LLM 看到干净信息而非 traceback。"""
    handler = _HANDLERS.get(function_name)
    if handler is None:
        return {"success": False, "error": f"unknown feishu_sync tool: {function_name}"}
    if not isinstance(args, dict):
        args = {}
    try:
        return await handler(args=args, base_url=base_url, auth_header=auth_header)
    except (ValueError, LookupError) as e:
        return {"success": False, "error": str(e)}
