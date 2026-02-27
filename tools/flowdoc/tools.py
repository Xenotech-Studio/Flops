"""
FlowDoc 文档工具：获取树（供 LLM 规划放置位置）、开始/停止文档录制（录音机隐喻）。
"""
import logging
from typing import Optional

from tools.flowdoc.client import create_document, get_tree

logger = logging.getLogger(__name__)

# 工具定义（litellm 风格）
TOOL_GET_DOC_TREE = {
    "type": "function",
    "function": {
        "name": "get_doc_tree",
        "description": "获取当前用户在 FlowDoc 中的完整文档树（扁平列表），用于规划新文档的放置位置。每个节点含 id、name、type（document/folder/transcription/webpage）、parentId、children（子节点 id 列表）等。确定 parent_id 与标题后，再调用 start_doc_recording 开始「录」文档。",
        "parameters": {
            "type": "object",
            "properties": {
                "root_id": {
                    "type": "string",
                    "description": "可选。若提供，只返回以该节点为根的子树；不传则返回完整树。",
                },
            },
            "required": [],
        },
    },
}

TOOL_START_DOC_RECORDING = {
    "type": "function",
    "function": {
        "name": "start_doc_recording",
        "description": "开始「文档录制」：像按录音键一样，在 FlowDoc 里创建一篇文档（传 parent_id、title），之后你输出的每一段话都会被「录」进这篇文档（录的是 Markdown，不是语音）。所以调用返回后，直接开始「说」文档内容——用 Markdown 写标题、段落、列表、代码块等；不要先对用户说「开始录了」或「文档已创建」。录完后调用 stop_doc_recording 并传入返回的 doc_id，文档才会保存。",
        "parameters": {
            "type": "object",
            "properties": {
                "parent_id": {
                    "type": "string",
                    "description": "父节点 ID（文件夹或根文件夹的 id）。新文档将创建在该节点下。",
                },
                "title": {
                    "type": "string",
                    "description": "文档标题。",
                },
            },
            "required": ["parent_id", "title"],
        },
    },
}

TOOL_STOP_DOC_RECORDING = {
    "type": "function",
    "function": {
        "name": "stop_doc_recording",
        "description": "停止「文档录制」：像按停止键，把刚才「录」下的内容保存到 FlowDoc。传入 start_doc_recording 返回的 doc_id。调用后，你之后说的话恢复为普通聊天；若要向用户说明「已保存」或「需要修改吗」，请在调用本工具之后再说。",
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "start_doc_recording 返回的文档 ID。",
                },
            },
            "required": ["doc_id"],
        },
    },
}


async def get_doc_tree_handler(
    root_id: Optional[str] = None,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """获取文档树；若 root_id 提供则只返回子树（由调用方过滤）。"""
    tree = await get_tree(base_url, auth_header)
    if root_id:
        by_id = {n["id"]: n for n in tree}
        if root_id not in by_id:
            return {"success": False, "error": f"root_id {root_id} 不在树中"}
        root = by_id[root_id]
        ids = {root_id}
        frontier = list(root.get("children") or [])
        while frontier:
            nid = frontier.pop()
            if nid in ids:
                continue
            ids.add(nid)
            node = by_id.get(nid)
            if node and node.get("children"):
                frontier.extend(node["children"])
        tree = [n for n in tree if n["id"] in ids]
    return {"success": True, "tree": tree}


async def start_doc_recording_handler(
    parent_id: str,
    title: str,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """在 FlowDoc 中创建空文档并开始「录制」，返回 doc_id。"""
    item = await create_document(base_url, auth_header, title=title, parent_id=parent_id or None)
    doc_id = item.get("id")
    if not doc_id:
        return {"success": False, "error": "FlowDoc 未返回文档 ID"}
    return {
        "success": True,
        "doc_id": doc_id,
        "message": "录音已开。接下来你输出的内容会被录进这篇文档（请直接写 Markdown，如 # 标题、段落、列表）。录完后调用 stop_doc_recording 并传入此 doc_id。",
    }


async def stop_doc_recording_handler(doc_id: str) -> dict:
    """停止录制，结束文档块。实际写入与快照由前端在收到本工具调用后执行。"""
    return {
        "success": True,
        "doc_id": doc_id,
        "message": "录制已停止，内容将由前端写入 FlowDoc 并创建快照。",
    }
