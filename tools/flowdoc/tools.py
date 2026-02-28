"""
FlowDoc 文档工具：获取树、开始/停止文档录制、删除文档、移动文档。
"""
import logging
from typing import List, Optional

from tools.flowdoc.client import create_document, delete_item, get_tree, move_item
from tools.flowdoc.crawler import crawl_export_doc, crawl_import_to_doc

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

TOOL_DELETE_DOC = {
    "type": "function",
    "function": {
        "name": "delete_doc",
        "description": "删除 FlowDoc 中的文档或文件夹。可单篇删除（item_ids 传一个 id）或批量删除（传多个 id）。删除文件夹会递归删除其下所有子项。根文件夹不可删除。",
        "parameters": {
            "type": "object",
            "properties": {
                "item_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要删除的文档或文件夹 ID 列表。可从 get_doc_tree 获取。",
                },
            },
            "required": ["item_ids"],
        },
    },
}

TOOL_MOVE_DOC = {
    "type": "function",
    "function": {
        "name": "move_doc",
        "description": "将 FlowDoc 中的文档或文件夹移动到新的父节点下。",
        "parameters": {
            "type": "object",
            "properties": {
                "item_id": {
                    "type": "string",
                    "description": "要移动的文档或文件夹 ID。",
                },
                "parent_id": {
                    "type": "string",
                    "description": "目标父节点 ID（文件夹或根文件夹的 id）。",
                },
            },
            "required": ["item_id", "parent_id"],
        },
    },
}

TOOL_READ_DOC = {
    "type": "function",
    "function": {
        "name": "read_doc",
        "description": "读取 FlowDoc 中指定文档的完整内容，返回 Markdown 格式。需先通过 get_doc_tree 获取 doc_id。",
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "要读取的文档 ID（document 类型节点的 id）。",
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_IMPORT_TO_DOC = {
    "type": "function",
    "function": {
        "name": "import_to_doc",
        "description": "将 Markdown 内容写入 FlowDoc 中指定文档，完全替换原有内容。",
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "目标文档 ID。",
                },
                "markdown": {
                    "type": "string",
                    "description": "要写入的 Markdown 内容，将完全替换文档现有内容。",
                },
            },
            "required": ["doc_id", "markdown"],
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


async def delete_doc_handler(
    item_ids: List[str],
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """删除一个或多个文档/文件夹。"""
    if not item_ids:
        return {"success": False, "error": "item_ids 不能为空"}
    deleted = []
    errors = []
    for iid in item_ids:
        if not iid or not isinstance(iid, str):
            errors.append({"item_id": iid, "error": "无效的 item_id"})
            continue
        try:
            await delete_item(base_url, auth_header, iid)
            deleted.append(iid)
        except Exception as e:
            errors.append({"item_id": iid, "error": str(e)})
    return {
        "success": len(errors) == 0,
        "deleted": deleted,
        "errors": errors if errors else None,
    }


async def move_doc_handler(
    item_id: str,
    parent_id: str,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """将文档或文件夹移动到新父节点下。"""
    item = await move_item(base_url, auth_header, item_id, parent_id)
    return {
        "success": True,
        "item": item,
        "message": f"已移动到 {parent_id} 下。",
    }


def _extract_access_token(auth_header: str) -> str:
    """从 auth_header（如 'Bearer xxx'）提取 token。"""
    if not auth_header:
        return ""
    s = auth_header.strip()
    if s.lower().startswith("bearer "):
        return s[7:].strip()
    return s


async def read_doc_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    timeout_ms: int = 30000,
    headless: bool = True,
) -> dict:
    """通过爬取前端 export 页面获取文档的 Markdown 内容。"""
    access_token = _extract_access_token(auth_header)
    return await crawl_export_doc(base_url, doc_id, access_token, timeout_ms=timeout_ms, headless=headless)


async def import_to_doc_handler(
    doc_id: str,
    markdown: str,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """通过爬取前端 import 页面将 Markdown 写入文档。"""
    access_token = _extract_access_token(auth_header)
    return await crawl_import_to_doc(base_url, doc_id, markdown, access_token)
