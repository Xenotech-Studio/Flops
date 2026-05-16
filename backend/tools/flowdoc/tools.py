"""
FlowDoc 文档工具：获取树、开始/停止文档录制、删除/移动文档、读全文、
以 Markdown 整篇写入或按 old_string→new_string 精确编辑（默认要求唯一匹配、可选 replace_all、弯直引号归一，思路参考 claudecode FileEditTool）。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple

import os
import re
import uuid
from urllib.parse import unquote, urlparse

from tools.flowdoc.client import (
    create_document,
    create_tree_item,
    delete_item,
    get_item,
    get_tree,
    move_item,
    promote_subdoc_to_tree,
    update_tree_item,
)
from tools.flowdoc.crawler import crawl_export_doc, crawl_import_to_doc
from common.output_truncate import truncate_tool_output
from flow_upload import copy_object_to_cos_url, DEFAULT_BUCKET, DEFAULT_REGION

logger = logging.getLogger(__name__)

_DOC_TYPE_CN = {
    "folder": "文件夹",
    "document": "文档",
    "paper": "论文",
    "transcription": "转写",
    "webpage": "网页",
}


def _sanitize_one_line(text: object, max_len: int = 80) -> str:
    if text is None:
        return ""
    s = " ".join(str(text).split())
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


def _markdown_change_digest(
    before_md: str,
    old_span: str,
    new_span: str,
    *,
    window_chars: int = 200,
    max_span_preview: int = 800,
) -> dict:
    """
    替换点前后 Markdown 文摘 + 被删/被插正文预览，供 LLM 理解改动；纯删除时 after 侧仍有上下文。
    """
    md = before_md if isinstance(before_md, str) else ""
    o = str(old_span or "")
    n = str(new_span or "")
    prev_o = o[:max_span_preview] + ("..." if len(o) > max_span_preview else "")
    prev_n = n[:max_span_preview] + ("..." if len(n) > max_span_preview else "")
    pos = md.find(o)
    if pos < 0:
        return {
            "anchor_found": False,
            "markdown_before_snippet": "",
            "markdown_after_snippet": "",
            "replaced_span_preview": prev_o,
            "inserted_span_preview": prev_n,
            "replaced_len": len(o),
            "inserted_len": len(n),
        }
    after_start = pos + len(o)
    return {
        "anchor_found": True,
        "replace_offset": pos,
        "markdown_before_snippet": md[max(0, pos - window_chars) : pos],
        "markdown_after_snippet": md[after_start : after_start + window_chars],
        "replaced_span_preview": prev_o,
        "inserted_span_preview": prev_n,
        "replaced_len": len(o),
        "inserted_len": len(n),
    }


def _format_item_id(raw_id: object) -> str:
    """FlowDoc 节点 id 通常为 12 位 hex，直接完整展示，便于复制到 read_doc / delete_doc 等。"""
    if raw_id is None or raw_id == "":
        return "?"
    return str(raw_id).strip()


def _compact_updated_at_ms(raw: object) -> str:
    if raw is None:
        return "—"
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        return "—"
    try:
        sec = ms / 1000.0
        dt = datetime.fromtimestamp(sec, tz=timezone.utc).replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def _doc_node_label(node: dict) -> str:
    nid_disp = _format_item_id(node.get("id"))
    t = str(node.get("type") or "node").strip()
    t_cn = _DOC_TYPE_CN.get(t, t)
    name = _sanitize_one_line(node.get("name") or "(未命名)")
    extras: List[str] = []
    if t == "document" and node.get("isEmpty") is True:
        extras.append("空")
    um = _compact_updated_at_ms(node.get("updatedAt"))
    if um != "—":
        extras.append(f"更新 {um}")
    extra_s = (" | " + " | ".join(extras)) if extras else ""
    return f"[{t_cn}] {name} ({nid_disp}){extra_s}"


def build_doc_tree_lines(nodes: List[dict]) -> Tuple[List[str], Dict[str, object]]:
    """
    按 parentId + 父节点 children 顺序生成类似 Unix tree 的文本（与 Planning 包 show_task_tree_in_project 风格一致）。
    节点 id 完整输出（FlowDoc 一般为 12 位 hex，无需再缩写）。
    """
    by_id: Dict[str, dict] = {}
    for n in nodes:
        if not isinstance(n, dict):
            continue
        nid = n.get("id")
        if nid is not None:
            by_id[str(nid)] = n

    id_set = set(by_id.keys())
    if not id_set:
        return (["FlowDoc 文档树", "（无节点）"], {"node_count": 0, "root_count": 0})

    def parent_in_tree(n: dict) -> Optional[str]:
        p = n.get("parentId")
        if p is None or p == "":
            return None
        ps = str(p)
        return ps if ps in id_set else None

    children_of: Dict[str, List[str]] = defaultdict(list)
    for nid, n in by_id.items():
        p = parent_in_tree(n)
        if p is not None:
            children_of[p].append(nid)

    def order_children(parent_id: str, child_ids: List[str]) -> List[str]:
        parent = by_id.get(parent_id)
        raw = parent.get("children") if parent and isinstance(parent.get("children"), list) else None
        if not raw:
            return sorted(child_ids)
        order_map = {str(c): i for i, c in enumerate(raw)}
        return sorted(child_ids, key=lambda cid: (order_map.get(cid, 10**9), cid))

    for pid in list(children_of.keys()):
        children_of[pid] = order_children(pid, children_of[pid])

    roots = sorted(
        [nid for nid in id_set if parent_in_tree(by_id[nid]) is None],
        key=lambda i: (_sanitize_one_line(by_id[i].get("name") or ""), i),
    )

    title = "FlowDoc 文档树"
    if len(roots) == 1:
        rn = _sanitize_one_line(by_id[roots[0]].get("name") or "", max_len=60)
        if rn:
            title = f"FlowDoc（{rn}）"

    meta: Dict[str, object] = {
        "node_count": len(by_id),
        "root_count": len(roots),
    }

    lines: List[str] = [title]
    placed: Set[str] = set()

    def walk_children(parent_ids: List[str], prefix: str) -> None:
        visible = [pid for pid in parent_ids if pid in by_id]
        for i, nid in enumerate(visible):
            node = by_id[nid]
            is_last = i == len(visible) - 1
            branch = "└── " if is_last else "├── "
            next_prefix = prefix + ("    " if is_last else "│   ")
            if nid in placed:
                lines.append(
                    f"{prefix}{branch}↪ 已在树中: {_doc_node_label(node)}",
                )
                continue
            placed.add(nid)
            lines.append(f"{prefix}{branch}{_doc_node_label(node)}")
            subs = children_of.get(nid, [])
            if subs:
                walk_children(subs, next_prefix)

    walk_children(roots, "")
    return lines, meta

# 工具定义（litellm 风格）
TOOL_GET_DOC_TREE = {
    "type": "function",
    "function": {
        "name": "get_doc_tree",
        "description": "获取当前用户在 FlowDoc 中的文档树，返回**类似 Linux tree 的文本**（与 Planning 包任务树风格一致：├── / └── / │），便于浏览层级。每行含节点类型（文件夹/文档/论文/转写/网页）、名称、**完整节点 id**（FlowDoc 一般为 12 位十六进制；**论文 paper** 用 doc_paper_get_sections / doc_paper_read / doc_paper_bake_html，其余类型 read_doc 等）、以及文档「空」标记与最近更新时间等摘要。**不再返回整棵树的原始 JSON**。",
        "parameters": {
            "type": "object",
            "properties": {
                "root_id": {
                    "type": "string",
                    "description": "可选。若提供，只返回以该节点为根的子树（仍输出树状文本）。",
                },
            },
            "required": [],
        },
    },
}

TOOL_CREATE_DOC_FROM_MD = {
    "type": "function",
    "function": {
        "name": "create_doc_from_md",
        "description": (
            "在 FlowDoc 中**新建一篇文档**（document），可选在创建时一次性写入 **initial_content_from_md**（Markdown）。"
            "正文在服务端经与 write_doc_as_md 相同的导入链路写入，无需再调 start/stop 或把 Markdown 当作聊天流输出。"
            "若只需空文档，传空的 initial_content_from_md 或省略该参数，之后用 read_doc / edit_doc_as_md 等继续。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "parent_id": {
                    "type": "string",
                    "description": "父节点 ID（文件夹、根文件夹，**或另一篇文档**的 id）。新文档将作为该节点的子项创建在侧栏树中。注意：**文件夹的父节点只能是文件夹**，但文档类节点（document/transcription/webpage/paper）可以挂在任意类型节点下，包括另一篇文档。",
                },
                "title": {
                    "type": "string",
                    "description": "文档标题（树中显示名称）。",
                },
                "initial_content_from_md": {
                    "type": "string",
                    "description": "可选。创建后立即写入的完整 Markdown 正文；省略或空字符串则创建空文档。",
                    "default": "",
                },
            },
            "required": ["parent_id", "title"],
        },
    },
}

TOOL_CREATE_FOLDER = {
    "type": "function",
    "function": {
        "name": "create_folder",
        "description": (
            "在 FlowDoc 文档树中**新建一个空文件夹**（folder）。"
            "新建文档时把 **`create_doc_from_md` 的 `parent_id`** 设为该文件夹的 id，即可建在文件夹内。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "文件夹名称（树中显示）。",
                },
                "parent_id": {
                    "type": "string",
                    "description": "父节点 id（某文件夹或用户根文件夹）；**省略或空字符串**则在用户**根**下创建。",
                },
            },
            "required": ["name"],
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
                    "description": "目标父节点 ID（文件夹、根文件夹，**或另一篇文档**的 id）。注意：文件夹只能移到文件夹下；文档类节点（document/transcription/webpage/paper）可移到文件夹或另一篇文档下。",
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
        "description": "读取 FlowDoc 中指定文档的完整 Markdown 正文。须先用 get_doc_tree 取 doc_id。要改已有正文时**默认**用 edit_doc_as_md / patch_doc_as_md；准备它们时**每次都要再调本工具**。对话里更早的 read_doc **可能已过时**，不得凭记忆拼 old_string。本工具成功后：**不要**先用长篇 assistant 文字复述或铺垫，应**立即**在同一轮或下一轮直接发出**编辑类**工具调用（勿为省事改用 write_doc_as_md 整篇覆盖）。",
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

TOOL_WRITE_DOC_AS_MD = {
    "type": "function",
    "function": {
        "name": "write_doc_as_md",
        "description": (
            "将 Markdown **整篇覆盖**写入指定文档（**破坏性**：未出现在参数里的旧正文全部丢失）。"
            "**默认禁止**用本工具改已有文档：只要是在改「现成一篇」里的局部内容，必须用 edit_doc_as_md 或 patch_doc_as_md，**禁止**为省事、怕麻烦或「一次写完」而整篇覆盖。"
            "**仅**在下列情况之一才可用本工具：（1）**新建**文档后首次写入、或目标文档**实质为空**需一次性灌入；（2）用户**明确要求**整篇重写/清空重写；（3）正文已**损坏**、无法可靠用替换修复（先简要说明为何不能 edit/patch）。"
            "新建带初稿的文档请优先用 **create_doc_from_md**（一次完成创建 + initial_content_from_md）。"
            "若只是润色、增删段落、改几处措辞，**一律 edit/patch**。若需参考当前正文再决定怎么写，**先 read_doc**（历史 read 可能过时）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "目标文档 ID。",
                },
                "markdown": {
                    "type": "string",
                    "description": "将**完全替换**文档现有内容的 Markdown；调用前须确认符合工具描述中的例外情形，否则应改用 edit_doc_as_md / patch_doc_as_md。",
                },
            },
            "required": ["doc_id", "markdown"],
        },
    },
}

TOOL_EDIT_DOC_AS_MD = {
    "type": "function",
    "function": {
        "name": "edit_doc_as_md",
        "description": (
            "对文档 Markdown 做一次精确字符串替换（read-modify-write：先导出再写回）。**改已有文档时的默认手段**；勿改用 write_doc_as_md 除非符合该工具的少数例外。"
            "**本调用前必须刚 read_doc 过同一 doc_id**；"
            "历史里的 read_doc 不算，正文可能已变。old_string 从**最近一次** read_doc 的 markdown 原样复制。**read 成功后应直接调本工具**，中间不要长篇复述文档或向用户解释计划。服务端会做**有界**容错：弯/直引号、尾部换行差异、NBSP 与空格、"
            "零宽字符剥离、常见全角/半角标点（如 ！与 !）。默认 replace_all=false：匹配须在文中**唯一**，否则失败；"
            "可加长上下文或 replace_all=true。new_string 可为空表示删除。"
            "成功时返回 change_digest（替换点前后 Markdown 文摘与被删/被插预览，便于理解纯删除等改动）；"
            "affected_blocks 含 top_level_index（0-based 顶层块序号）供客户端在 blockId 漂移时滚动到大致位置。"
            "若要在 new_string 里插入文件附件，先用 doc_attach_file_from_url 把源 URL 转存到该文档，直接复用对话域 URL 会让资源跟着对话一起消失。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "要编辑的文档 ID。"},
                "old_string": {
                    "type": "string",
                    "description": "要被替换的原文片段；默认须在文中唯一出现一次（除非 replace_all=true）。尽量用能唯一锚定的最短连续片段（通常 2～4 行上下文即可）。",
                },
                "new_string": {
                    "type": "string",
                    "description": "替换后的文本；空字符串表示删除 old_string 匹配段。须与 old_string 不同。",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "为 true 时替换所有 old_string 出现；为 false（默认）时要求 old_string 在文中恰好出现一次。",
                    "default": False,
                },
            },
            "required": ["doc_id", "old_string", "new_string"],
        },
    },
}

TOOL_PATCH_DOC_AS_MD = {
    "type": "function",
    "function": {
        "name": "patch_doc_as_md",
        "description": (
            "多处局部替换时优先用本工具，**勿**为图方便改用 write_doc_as_md 整篇覆盖。"
            "**本调用前必须刚 read_doc 过同一 doc_id**（历史 read 可能过时）。read 成功后**直接调本工具**，勿先输出大段自然语言。按顺序在同一文档上应用多处替换；任一步失败则**整次不写回**。"
            "每项默认 replace_all=false：old_string 须在**当前步骤**剩余正文中唯一出现（与 edit_doc_as_md 相同的有界归一）；"
            "也可对单项设 replace_all=true。勿让后一步的 old 仅落在此前某步 new 插入的文本中（会失败）。"
            "成功时返回 change_digests（与 edits 顺序对应的文摘，含每项替换点前后片段与预览）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "要编辑的文档 ID。"},
                "edits": {
                    "type": "array",
                    "description": "按顺序应用的替换列表。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_string": {
                                "type": "string",
                                "description": "要被替换的原文片段；默认须在当步正文中唯一（除非该项 replace_all=true）。",
                            },
                            "new_string": {
                                "type": "string",
                                "description": "替换后的文本；可为空表示删除。须与 old_string 不同。",
                            },
                            "replace_all": {
                                "type": "boolean",
                                "description": "为 true 时该项替换所有出现；默认 false。",
                                "default": False,
                            },
                        },
                        "required": ["old_string", "new_string"],
                    },
                },
            },
            "required": ["doc_id", "edits"],
        },
    },
}

TOOL_DOC_ATTACH_FILE_FROM_URL = {
    "type": "function",
    "function": {
        "name": "doc_attach_file_from_url",
        "description": (
            "把一个 COS HTTPS 直链（含本对话用户/Agent 已上传的附件链接）转存为该文档名下的附件，"
            "返回**文档域**新 URL 与可直接复制进 markdown 的卡片 / 内联两种片段。"
            "**插入文档前必须先经本工具**：直接复用对话域链接（CHAT_FILES/）会让资源跟着对话生命周期，文档侧拿到的就成了悬挂链接。"
            "得到的 markdown_card / markdown_inline 字段可原样塞进 edit_doc_as_md 的 new_string。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "要把附件挂到的文档 ID（document 节点）。",
                },
                "source_url": {
                    "type": "string",
                    "description": "源文件的 COS 直链（*.myqcloud.com），可以是对话里现有的附件、之前工具上传过的文件等。",
                },
                "filename": {
                    "type": "string",
                    "description": "可选。新文件在文档下的显示文件名；不填则从 source_url 末段推断。",
                },
            },
            "required": ["doc_id", "source_url"],
        },
    },
}


async def get_doc_tree_handler(
    root_id: Optional[str] = None,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """获取文档树，返回树状文本（供模型阅读）；若 root_id 提供则只返回子树。"""
    flat = await get_tree(base_url, auth_header)
    if root_id:
        rid = str(root_id).strip()
        by_id = {str(n["id"]): n for n in flat if isinstance(n, dict) and n.get("id") is not None}
        if rid not in by_id:
            return {"success": False, "error": f"root_id {root_id} 不在树中"}
        root = by_id[rid]
        ids: Set[str] = {rid}
        frontier = list(root.get("children") or [])
        while frontier:
            nid = frontier.pop()
            ns = str(nid)
            if ns in ids:
                continue
            ids.add(ns)
            node = by_id.get(ns)
            if node and node.get("children"):
                frontier.extend(node["children"])
        flat = [n for n in flat if isinstance(n, dict) and str(n.get("id")) in ids]

    if not isinstance(flat, list):
        flat = []

    tree_lines, meta = build_doc_tree_lines(flat)
    tree_text = "\n".join(tree_lines)
    result = {
        "success": True,
        "tree": tree_text,
        "meta": meta,
            "message": (
            f"共 {meta['node_count']} 个节点，{meta['root_count']} 个根；"
            "括号内为完整节点 id（可直接用于 read_doc、create_doc_from_md、create_folder、doc_create_subdoc、doc_manage_subdoc、"
            "doc_paper_create_note_subdoc、doc_paper_create_exp_subdoc、write_doc_as_md、edit_doc_as_md、patch_doc_as_md、delete_doc、move_doc、parent_id）。"
            "**重要**：create_doc_from_md / move_doc 的 parent_id 不限于文件夹——文档类节点（document/transcription/webpage/paper）也可以直接作为父节点，新文档将在侧栏树中以缩进子项形式显示；只有 create_folder 的 parent 必须是文件夹。"
        ),
    }
    return truncate_tool_output(result)


async def create_doc_from_md_handler(
    parent_id: str,
    title: str,
    initial_content_from_md: str = "",
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """创建文档；若提供 Markdown 则立即整篇导入（与 write_doc_as_md 同源）。"""
    item = await create_document(base_url, auth_header, title=title, parent_id=parent_id or None)
    doc_id = item.get("id")
    if not doc_id:
        return {"success": False, "error": "FlowDoc 未返回文档 ID"}
    md = initial_content_from_md if isinstance(initial_content_from_md, str) else ""
    if not md.strip():
        return truncate_tool_output(
            {
                "success": True,
                "doc_id": doc_id,
                "message": "已创建空文档。可随后用 read_doc、write_doc_as_md、edit_doc_as_md 等继续编辑。",
            }
        )
    access_token = _extract_access_token(auth_header)
    imp = await crawl_import_to_doc(base_url, doc_id, md, access_token)
    if not imp.get("success"):
        return {
            "success": False,
            "error": imp.get("error", "写入初始 Markdown 失败"),
            "doc_id": doc_id,
        }
    out: Dict[str, object] = {
        "success": True,
        "doc_id": doc_id,
        "message": "已创建文档并写入初始 Markdown。",
    }
    for k in ("affected_block_ids", "affected_blocks"):
        if k in imp:
            out[k] = imp[k]
    return truncate_tool_output(out)


async def create_folder_handler(
    name: str,
    parent_id: Optional[str] = None,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """在文档树下新建空文件夹。"""
    pid_raw = "" if parent_id is None else str(parent_id).strip()
    pid = pid_raw or None
    nm = (name or "").strip() or "未命名"
    item = await create_tree_item(
        base_url,
        auth_header,
        name=nm,
        item_type="folder",
        parent_id=pid,
    )
    fid = item.get("id")
    if not fid:
        return {"success": False, "error": "FlowDoc 未返回文件夹 ID"}
    return truncate_tool_output(
        {
            "success": True,
            "folder_id": fid,
            "message": f"已创建文件夹「{nm}」；folder_id={fid}，可作为 create_doc_from_md 等的 parent_id。",
        }
    )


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


# --- 与 claudecode FileEditTool 类似的引号容错：模型常输出直引号，正文可能是弯引号 ---
_LEFT_SINGLE_CURLY = "\u2018"
_RIGHT_SINGLE_CURLY = "\u2019"
_LEFT_DOUBLE_CURLY = "\u201c"
_RIGHT_DOUBLE_CURLY = "\u201d"


def _normalize_quotes_for_match(s: str) -> str:
    return (
        s.replace(_LEFT_SINGLE_CURLY, "'")
        .replace(_RIGHT_SINGLE_CURLY, "'")
        .replace(_LEFT_DOUBLE_CURLY, '"')
        .replace(_RIGHT_DOUBLE_CURLY, '"')
    )


def _find_actual_substring(haystack: str, needle: str) -> Optional[str]:
    """
    在 haystack 中定位与 needle 匹配的片段；先精确匹配，再尝试仅归一化弯/直引号后匹配。
    返回 haystack 中实际子串（长度与 needle 一致），未找到返回 None。
    """
    if needle in haystack:
        return needle
    norm_needle = _normalize_quotes_for_match(needle)
    norm_hay = _normalize_quotes_for_match(haystack)
    idx = norm_hay.find(norm_needle)
    if idx == -1:
        return None
    end = idx + len(needle)
    return haystack[idx:end]


# 常见全角/半角混用（模型从 read 里抄仍可能抄错形态）
_FW_HW_PUNCT: Tuple[Tuple[str, str], ...] = (
    ("！", "!"),
    ("，", ","),
    ("。", "."),
    ("：", ":"),
    ("；", ";"),
    ("（", "("),
    ("）", ")"),
)

_INVISIBLE_STRIP = ("\u200b", "\u200c", "\u200d", "\ufeff")


def _strip_invisible_chars(s: str) -> str:
    t = s
    for ch in _INVISIBLE_STRIP:
        t = t.replace(ch, "")
    return t


def _old_string_search_candidates(needle: str) -> List[str]:
    """
    在「仍以 read_doc 正文为准」的前提下，对模型传入的 old_string 做有界变体，
    缓解尾部换行、NBSP、零宽字符、常见全半角标点不一致导致的伪失败。
    变体数量有上限，避免组合爆炸。
    """
    seen: Set[str] = set()
    out: List[str] = []

    def add(x: str) -> None:
        if not x or x in seen or len(seen) >= 48:
            return
        seen.add(x)
        out.append(x)

    add(needle)
    add(needle.replace("\u00a0", " "))
    add(_strip_invisible_chars(needle))
    add(_strip_invisible_chars(needle).replace("\u00a0", " "))
    add(needle.rstrip("\n"))
    add(needle.rstrip())
    if needle.endswith("\n\n"):
        add(needle[:-1])
    if needle.endswith("\n") and len(needle) >= 1:
        add(needle + "\n")

    wave = list(out)
    for s in wave:
        for fw, hw in _FW_HW_PUNCT:
            if fw in s:
                add(s.replace(fw, hw))
            if hw in s:
                add(s.replace(hw, fw))
    return out


def _resolve_old_string_in_document(haystack: str, needle: str, *, replace_all: bool) -> Optional[str]:
    """
    按「优先更长、更贴近原文」的顺序尝试候选 old_string；
    replace_all=false 时仅接受在 haystack 中唯一出现的匹配，避免宽松变体误命中多处。
    """
    dedup = list(dict.fromkeys(_old_string_search_candidates(needle)))
    dedup.sort(key=len, reverse=True)

    for cand in dedup:
        hit = _find_actual_substring(haystack, cand)
        if hit is None:
            continue
        occ = haystack.count(hit)
        if occ == 0:
            continue
        if not replace_all and occ > 1:
            continue
        return hit
    return None


def _occurrence_count(haystack: str, needle: str) -> int:
    if not needle:
        return 0
    return haystack.count(needle)


def _parse_replace_all_flag(raw: object) -> bool:
    if raw is True:
        return True
    if isinstance(raw, str) and raw.strip().lower() in ("true", "1", "yes"):
        return True
    return False


def _patch_old_conflicts_with_previous_new_strings(
    actual_old: str, applied_new_strings: List[str], edit_index: int
) -> Optional[str]:
    """与 claudecode getPatchForEdits 类似：避免后续 old 落在此前某次 new 插入的文本里导致误匹配。"""
    check = actual_old.rstrip("\n")
    if not check:
        return None
    for prev in applied_new_strings:
        if check in prev:
            return (
                f"edits[{edit_index}]: old_string (or its trailing-newline-stripped form) appears inside "
                "new_string from a previous edit; use more surrounding context or reorder edits."
            )
    return None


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


def _pair_old_new_from_payload(payload: dict, field_prefix: str = "") -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """从工具参数解析 old_string / new_string，兼容 oldText / newText。返回 (old, new, error_msg)。"""
    old_s = payload.get("old_string") if payload.get("old_string") is not None else payload.get("oldText")
    if old_s is None:
        return None, None, f"Missing {field_prefix or 'old_string'}"
    old_s = str(old_s)
    if old_s == "":
        return None, None, (f"{field_prefix}: " if field_prefix else "") + "old_string must be non-empty"
    if "new_string" in payload:
        new_s = payload["new_string"]
    elif "newText" in payload:
        new_s = payload["newText"]
    else:
        return None, None, f"Missing {field_prefix or 'new_string'}"
    if new_s is None:
        new_s = ""
    return old_s, str(new_s), None


async def write_doc_as_md_handler(
    doc_id: str,
    markdown: str,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    """通过爬取前端 import 页面将 Markdown 整篇写入文档。"""
    access_token = _extract_access_token(auth_header)
    return await crawl_import_to_doc(base_url, doc_id, markdown, access_token)


async def edit_doc_as_md_handler(
    doc_id: str,
    old_string: str,
    new_string: str,
    *,
    base_url: str,
    auth_header: str,
    replace_all: bool = False,
    export_timeout_ms: int = 30000,
    import_timeout_ms: int = 45000,
) -> dict:
    """导出 Markdown → 按 old_string 精确替换 → 再整篇写回（默认要求 old_string 唯一）。"""
    access_token = _extract_access_token(auth_header)
    exported = await crawl_export_doc(
        base_url, doc_id, access_token, timeout_ms=export_timeout_ms, headless=True
    )
    if not exported.get("success"):
        return exported
    content = exported.get("markdown")
    if not isinstance(content, str):
        return {"success": False, "error": "导出结果缺少 markdown 字段"}
    if old_string == "":
        return {"success": False, "error": "old_string must be non-empty"}
    if old_string == new_string:
        return {"success": False, "error": "No changes: old_string and new_string are identical."}
    actual_old = _resolve_old_string_in_document(content, old_string, replace_all=replace_all)
    if actual_old is None:
        return {
            "success": False,
            "error": (
                "old_string not found, or matched more than once while replace_all is false. "
                "Server tries bounded fixes: curly vs straight quotes, trailing newlines, NBSP vs space, "
                "stripping zero-width chars, common full/half-width punctuation (e.g. ！ vs !). "
                "Prefer copying the exact substring from the latest read_doc markdown, "
                "or use a longer unique anchor / replace_all=true."
            ),
        }
    if actual_old == new_string:
        return {"success": False, "error": "No changes: new_string equals the matched text."}
    occ = _occurrence_count(content, actual_old)
    new_content = content.replace(actual_old, new_string) if replace_all else content.replace(actual_old, new_string, 1)
    if replace_all:
        imp = await crawl_import_to_doc(
            base_url, doc_id, new_content, access_token, timeout_ms=import_timeout_ms
        )
    else:
        imp = await crawl_import_to_doc(
            base_url,
            doc_id,
            "",
            access_token,
            timeout_ms=import_timeout_ms,
            edit_old_string=actual_old,
            edit_new_string=new_string,
        )
    if not imp.get("success"):
        return imp
    replaced_n = occ if replace_all else 1
    out = {
        "success": True,
        "message": (
            f"Edit applied ({replaced_n} occurrence(s) replaced)."
            if replace_all
            else "Edit applied (single occurrence replaced)."
        ),
        "replace_all": replace_all,
        "occurrences_replaced": replaced_n,
    }
    ab = imp.get("affected_block_ids")
    out["affected_block_ids"] = ab if isinstance(ab, list) else []
    abx = imp.get("affected_blocks")
    out["affected_blocks"] = abx if isinstance(abx, list) else []
    out["change_digest"] = _markdown_change_digest(content, actual_old, new_string)
    return out


async def patch_doc_as_md_handler(
    doc_id: str,
    edits: List[object],
    *,
    base_url: str,
    auth_header: str,
    export_timeout_ms: int = 30000,
    import_timeout_ms: int = 45000,
) -> dict:
    """导出一次，在内存中按顺序应用多处 replace(..., 1)，再整篇写回；任一步失败则不写回。"""
    if not isinstance(edits, list) or len(edits) == 0:
        return {"success": False, "error": "edits must be a non-empty array"}
    access_token = _extract_access_token(auth_header)
    exported = await crawl_export_doc(
        base_url, doc_id, access_token, timeout_ms=export_timeout_ms, headless=True
    )
    if not exported.get("success"):
        return exported
    content = exported.get("markdown")
    if not isinstance(content, str):
        return {"success": False, "error": "导出结果缺少 markdown 字段"}
    current = content
    applied_new_strings: List[str] = []
    change_digests: List[dict] = []
    for i, ed in enumerate(edits):
        if not isinstance(ed, dict):
            return {"success": False, "error": f"edits[{i}] must be an object"}
        old_s, new_s, err = _pair_old_new_from_payload(ed, field_prefix=f"edits[{i}]")
        if err:
            return {"success": False, "error": err}
        if old_s == new_s:
            return {"success": False, "error": f"edits[{i}]: old_string and new_string are identical."}
        replace_all_i = _parse_replace_all_flag(ed.get("replace_all"))
        actual_old = _resolve_old_string_in_document(current, old_s, replace_all=replace_all_i)
        if actual_old is None:
            return {
                "success": False,
                "error": (
                    f"edits[{i}]: old_string not found in current document, or not unique while replace_all is false "
                    "(same bounded normalization as edit_doc_as_md: quotes, trailing newlines, NBSP, "
                    "zero-width chars, common full/half-width punctuation)."
                ),
            }
        if actual_old == new_s:
            return {"success": False, "error": f"edits[{i}]: new_string equals matched text (no change)."}
        conflict = _patch_old_conflicts_with_previous_new_strings(actual_old, applied_new_strings, i)
        if conflict:
            return {"success": False, "error": conflict}
        d = _markdown_change_digest(current, actual_old, new_s)
        d["edit_index"] = i
        change_digests.append(d)
        current = (
            current.replace(actual_old, new_s) if replace_all_i else current.replace(actual_old, new_s, 1)
        )
        applied_new_strings.append(new_s)
    imp = await crawl_import_to_doc(
        base_url, doc_id, current, access_token, timeout_ms=import_timeout_ms
    )
    if not imp.get("success"):
        return imp
    out = {
        "success": True,
        "message": f"Applied {len(edits)} edit(s).",
        "applied_count": len(edits),
    }
    ab = imp.get("affected_block_ids")
    out["affected_block_ids"] = ab if isinstance(ab, list) else []
    abx = imp.get("affected_blocks")
    out["affected_blocks"] = abx if isinstance(abx, list) else []
    out["change_digests"] = change_digests
    return out


_SUBDOC_ANCHOR_TYPES = frozenset({"document", "transcription", "webpage", "paper"})

_DEFAULT_SUBDOC_DISPLAY_NAMES = {
    "document": "新文档",
    "webpage": "新网页",
    "transcription": "新录音转写",
    "paper": "新 PDF 论文",
}


def _item_is_embedded_subdoc(item: dict) -> bool:
    m = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    return bool(m.get("subdocOf"))


def _paper_non_richtext_subdoc_default_name(subdoc_type: str) -> str:
    return {
        "webpage": "WEB",
        "transcription": "REC",
        "paper": "REF",
    }.get(subdoc_type, _DEFAULT_SUBDOC_DISPLAY_NAMES.get(subdoc_type, "未命名"))


TOOL_DOC_CREATE_SUBDOC = {
    "type": "function",
    "function": {
        "name": "doc_create_subdoc",
        "description": (
            "在支持内嵌文档的**锚点**下新建一条 subdoc（不出现在侧栏树，挂在宿主 meta.subdocs）。"
            "锚点类型：document / transcription / webpage / paper（与 FlowDoc 一致）。"
            "**paper 下若要新建富文本（document）内嵌稿**，勿用本工具，须用 **doc_paper_create_note_subdoc** / **doc_paper_create_exp_subdoc**。"
            "本工具适用于 **webpage** 等锚点下新建网页/转写/论文子文档，或 paper 锚点下新建 **非 document** 类型子文档；"
            "未传 name 时使用与客户端「新建内嵌文档」一致的默认标题（webpage 锚点下如「新网页」；paper 下网页/转写/论文子稿默认 WEB/REC/REF）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "parent_id": {
                    "type": "string",
                    "description": "锚点文档节点 id（须为可挂 subdoc 的类型，且不能本身是别人的 subdoc）。",
                },
                "subdoc_type": {
                    "type": "string",
                    "description": "内嵌条目类型：document | webpage | transcription | paper。",
                    "enum": ["document", "webpage", "transcription", "paper"],
                },
                "name": {
                    "type": "string",
                    "description": "可选。树中与 tab 上显示的标题；省略则用默认名。",
                },
            },
            "required": ["parent_id", "subdoc_type"],
        },
    },
}

TOOL_DOC_MANAGE_SUBDOC = {
    "type": "function",
    "function": {
        "name": "doc_manage_subdoc",
        "description": (
            "对内嵌文档（subdoc）做**罕见**操作：**delete** 永久删除；**promote_to_tree** 转为侧栏普通节点（与锚点同级、紧挨其后）。"
            "subdoc_id 为内嵌文档自己的节点 id（read_doc / get_doc_tree 可见；subdoc 亦可能有独立 id）。"
            "须该条目 meta.subdocOf 指向宿主；否则报错。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "subdoc_id": {"type": "string", "description": "内嵌文档条目 id。"},
                "action": {
                    "type": "string",
                    "description": "delete：删除内嵌文档；promote_to_tree：移入侧栏树。",
                    "enum": ["delete", "promote_to_tree"],
                },
            },
            "required": ["subdoc_id", "action"],
        },
    },
}


async def doc_create_subdoc_handler(
    parent_id: str,
    subdoc_type: str,
    name: Optional[str] = None,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    pid = (parent_id or "").strip()
    st = (subdoc_type or "").strip()
    if not pid:
        return {"success": False, "error": "parent_id 不能为空"}
    if st not in ("document", "webpage", "transcription", "paper"):
        return {"success": False, "error": f"不支持的 subdoc_type: {st}"}
    try:
        parent = await get_item(base_url, auth_header, pid)
    except Exception as e:
        return {"success": False, "error": f"无法读取父节点: {e}"}
    ptype = str(parent.get("type") or "")
    if ptype not in _SUBDOC_ANCHOR_TYPES:
        return {"success": False, "error": f"父类型「{ptype}」不能挂内嵌文档"}
    if _item_is_embedded_subdoc(parent):
        return {"success": False, "error": "父节点本身是内嵌文档，不能再建 subdoc"}
    if ptype == "paper" and st == "document":
        return {
            "success": False,
            "error": "论文下的富文本内嵌文档请用 doc_paper_create_note_subdoc / doc_paper_create_exp_subdoc。",
        }

    nm = (name or "").strip() if name is not None else ""
    if nm:
        final_name = nm
    else:
        final_name = (
            _paper_non_richtext_subdoc_default_name(st)
            if ptype == "paper"
            else _DEFAULT_SUBDOC_DISPLAY_NAMES.get(st, "未命名")
        )

    try:
        item = await create_tree_item(
            base_url,
            auth_header,
            final_name,
            st,
            parent_id=pid,
            skip_tree_attach=True,
        )
    except Exception as e:
        return {"success": False, "error": str(e)}
    sid = str(item.get("id") or "").strip()
    if not sid:
        return {"success": False, "error": "创建后未返回 subdoc id"}
    return truncate_tool_output(
        {
            "success": True,
            "subdoc_id": sid,
            "doc_id": sid,
            "parent_id": pid,
            "subdoc_type": st,
            "title": final_name,
            "message": f"已创建内嵌文档 subdoc_id={sid}（类型 {st}）。",
        }
    )


async def doc_manage_subdoc_handler(
    subdoc_id: str,
    action: str,
    *,
    base_url: str,
    auth_header: str,
) -> dict:
    sid = (subdoc_id or "").strip()
    act = (action or "").strip().lower()
    if not sid:
        return {"success": False, "error": "subdoc_id 不能为空"}
    if act not in ("delete", "promote_to_tree"):
        return {"success": False, "error": "action 须为 delete 或 promote_to_tree"}

    try:
        sub = await get_item(base_url, auth_header, sid)
    except Exception as e:
        return {"success": False, "error": f"无法读取 subdoc: {e}"}
    sm = sub.get("meta") if isinstance(sub.get("meta"), dict) else {}
    anchor_id = str(sm.get("subdocOf") or "").strip()
    if not anchor_id:
        return {"success": False, "error": "该节点不是内嵌文档（缺少 meta.subdocOf）"}

    if act == "promote_to_tree":
        try:
            promoted = await promote_subdoc_to_tree(base_url, auth_header, sid)
        except Exception as e:
            return {"success": False, "error": str(e)}
        return truncate_tool_output(
            {
                "success": True,
                "action": act,
                "subdoc_id": sid,
                "anchor_id": anchor_id,
                "item": promoted,
                "message": "已将该内嵌文档移入侧栏树（与锚点同级，紧挨其后）。",
            }
        )

    try:
        parent = await get_item(base_url, auth_header, anchor_id)
    except Exception as e:
        return {"success": False, "error": f"无法读取锚点文档: {e}"}
    pm = dict(parent.get("meta") or {})
    raw_subs = pm.get("subdocs")
    if not isinstance(raw_subs, list):
        raw_subs = []
    new_subs = [
        x
        for x in raw_subs
        if not (isinstance(x, dict) and str(x.get("id") or "").strip() == sid)
    ]
    try:
        await update_tree_item(base_url, auth_header, anchor_id, meta={**pm, "subdocs": new_subs})
    except Exception as e:
        return {"success": False, "error": f"更新锚点 meta.subdocs 失败: {e}"}
    try:
        await delete_item(base_url, auth_header, sid)
    except Exception as e:
        return {"success": False, "error": f"删除子文档失败（锚点 meta 已从列表移除）: {e}"}
    return truncate_tool_output(
        {
            "success": True,
            "action": act,
            "subdoc_id": sid,
            "anchor_id": anchor_id,
            "message": "已删除该内嵌文档。",
        }
    )


def _cos_url_to_source_key(url: str) -> Optional[Tuple[str, str, str]]:
    """
    解析 *.cos.<region>.myqcloud.com 直链 → (bucket, region, key)。
    非 myqcloud 主机或路径为空返回 None。
    """
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        u = urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if not host.endswith(".myqcloud.com"):
        return None
    # 形如 <bucket>.cos.<region>.myqcloud.com
    m = re.match(r"^([a-z0-9\-]+)\.cos\.([a-z0-9\-]+)\.myqcloud\.com$", host)
    if not m:
        return None
    bucket = m.group(1)
    region = m.group(2)
    key = unquote((u.path or "").lstrip("/"))
    if not key:
        return None
    return bucket, region, key


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-一-鿿()\[\]]")


def _safe_attachment_basename(raw: str, fallback_from_key: str = "") -> str:
    base = (raw or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    base = base.strip() or fallback_from_key.rsplit("/", 1)[-1] or "file.bin"
    base = _SAFE_NAME_RE.sub("_", base)
    if not base or base in (".", ".."):
        base = "file.bin"
    if len(base) > 120:
        # 保留扩展名再截断主体
        stem, _, ext = base.rpartition(".")
        if stem and ext and len(ext) <= 12:
            base = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            base = base[:120]
    return base


def _flopsfile_title(display: str, mime_type: Optional[str], size_bytes: Optional[int]) -> str:
    mt = (mime_type or "").strip()
    sz = str(size_bytes) if isinstance(size_bytes, int) and size_bytes >= 0 else ""
    title = f"flopsfile:{display}:{mt}:{sz}"
    # 末尾连续 ':' 去掉，跟前端 fileAttachmentToMarkdown 保持一致
    return re.sub(r":+$", "", title)


def _md_link(label: str, url: str, title: str) -> str:
    safe_label = (label or "attachment").replace("]", r"\]")
    return f"[{safe_label}]({url} \"{title}\")"


async def doc_attach_file_from_url_handler(
    doc_id: str,
    source_url: str,
    *,
    base_url: str,
    auth_header: str,
    filename: Optional[str] = None,
) -> dict:
    """
    把一个 *.myqcloud.com 上的对象复制到 DOC_ATTACHMENTS/<doc_id>/ 下，
    返回文档域新 URL 与可直接复制进 markdown 的卡片 / 内联两种片段。
    要求调用者对该 doc 有访问权（通过 FlowDoc API 校验）。
    """
    did = (doc_id or "").strip()
    src = (source_url or "").strip()
    if not did:
        return {"success": False, "error": "doc_id is required"}
    if not src:
        return {"success": False, "error": "source_url is required"}

    parsed = _cos_url_to_source_key(src)
    if not parsed:
        return {"success": False, "error": "source_url must be a *.myqcloud.com COS direct link"}
    src_bucket, src_region, src_key = parsed

    # 用 get_item 校验：能取到说明当前 user 有该节点的读权限
    try:
        item = await get_item(base_url, auth_header, did)
    except Exception as e:
        return {"success": False, "error": f"无法访问文档 {did}: {e}"}
    item_type = str((item or {}).get("type") or "").lower()
    if item_type and item_type not in ("document", "paper"):
        return {"success": False, "error": f"doc_id 指向的不是文档（type={item_type}）"}

    fn_input = (filename or "").strip()
    base_name = _safe_attachment_basename(fn_input or src_key.rsplit("/", 1)[-1])
    ts = datetime.now(timezone.utc).astimezone().strftime("%y%m%d%H%M")
    prefix = uuid.uuid4().hex[:8]
    object_name = f"{prefix}_{ts}_{base_name}"
    folder_name = f"DOC_ATTACHMENTS/{did}"

    try:
        cp = copy_object_to_cos_url(
            src_key,
            folder_name=folder_name,
            object_name=object_name,
            bucket=DEFAULT_BUCKET,
            source_bucket=src_bucket,
            source_region=src_region,
        )
    except Exception as e:
        logger.exception("doc_attach_file_from_url: copy failed")
        return {"success": False, "error": f"COS copy 失败: {e}"}

    new_url = str(cp.get("url") or "")
    if not new_url:
        return {"success": False, "error": "COS copy 未返回新 URL"}
    size_bytes = cp.get("size_bytes") if isinstance(cp.get("size_bytes"), int) else None
    mime_type = cp.get("mime_type") if isinstance(cp.get("mime_type"), str) else None

    title_card = _flopsfile_title("card", mime_type, size_bytes)
    title_inline = _flopsfile_title("inline", mime_type, size_bytes)
    return {
        "success": True,
        "url": new_url,
        "filename": base_name,
        "mime_type": mime_type,
        "size_bytes": size_bytes,
        "markdown_card": _md_link(base_name, new_url, title_card),
        "markdown_inline": _md_link(base_name, new_url, title_inline),
        "message": (
            "已转存到文档命名空间（DOC_ATTACHMENTS/）。"
            "把 markdown_card 或 markdown_inline 整段塞进 edit_doc_as_md 的 new_string 即可。"
        ),
    }
