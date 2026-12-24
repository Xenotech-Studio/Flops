"""
FlowDoc 文档工具：获取树、开始/停止文档录制、删除/移动文档、读全文、
以 Markdown 整篇写入或按 old_string→new_string 精确编辑（默认要求唯一匹配、可选 replace_all、弯直引号归一，思路参考 claudecode FileEditTool）。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple, cast

import difflib
import hashlib
import json
import re
import uuid
from urllib.parse import quote, unquote, urlparse

from agent.tools.flowdoc.client import (
    create_document,
    create_tree_item,
    delete_item,
    get_item,
    get_tree,
    move_item,
    search_docs_api,
    promote_subdoc_to_tree,
    update_tree_item,
)
from agent.flowdoc_protocol import PROTOCOL
from agent.tools.flowdoc.crawler import crawl_export_doc, crawl_import_to_doc
from agent.tools.flowdoc.draft_area import (
    DRAFT_ALIAS,
    DRAFT_ROOT_DISPLAY_NAME,
    classify_draft_tree,
    filter_tree_for_session,
    resolve_root_id_for_read,
    session_draft_logical_path,
)
from agent.tools.output_truncate import MAX_TOOL_OUTPUT_LENGTH, truncate_tool_output
from infra.flow_upload import copy_object_to_cos_url, DEFAULT_BUCKET  # pyright: ignore[reportUnknownVariableType] —— copy_object_to_cos_url 返回裸 dict（外部子模块签名，调用处已 cast）
from infra.time_policy import DEFAULT_USER_TIME_ZONE, normalize_time_zone, zone_for
from infra.upload_metadata import get_upload_metadata

logger = logging.getLogger(__name__)

_DOC_TYPE_CN = {
    "folder": "文件夹",
    "document": "文档",
    "paper": "论文",
    "transcription": "转写",
    "webpage": "网页",
    "flowbase": "多维表格",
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
) -> Dict[str, Any]:
    """
    替换点前后 Markdown 文摘 + 被删/被插正文预览，供 LLM 理解改动；纯删除时 after 侧仍有上下文。
    """
    md = before_md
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
    """FlowDoc 节点 id 通常为 12 位 hex，直接完整展示，便于复制到 doc_read / doc_delete 等。"""
    if raw_id is None or raw_id == "":
        return "?"
    return str(raw_id).strip()


def _compact_updated_at_ms(raw: object, time_zone: str = DEFAULT_USER_TIME_ZONE) -> str:
    if raw is None:
        return "—"
    try:
        ms = int(cast(Any, raw))
    except (TypeError, ValueError):
        return "—"
    try:
        sec = ms / 1000.0
        zone = normalize_time_zone(time_zone)
        dt = datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(zone_for(zone))
        return dt.isoformat(timespec="minutes")
    except (OSError, OverflowError, ValueError):
        return "—"


def _doc_node_label(
    node: Dict[str, Any], time_zone: str = DEFAULT_USER_TIME_ZONE
) -> str:
    nid_disp = _format_item_id(node.get("id"))
    t = str(node.get("type") or "node").strip()
    t_cn = _DOC_TYPE_CN.get(t, t)
    name = _sanitize_one_line(node.get("name") or "(未命名)")
    extras: List[str] = []
    if t == "document" and node.get("isEmpty") is True:
        extras.append("空")
    um = _compact_updated_at_ms(node.get("updatedAt"), time_zone)
    if um != "—":
        extras.append(f"更新 {um}")
    extra_s = (" | " + " | ".join(extras)) if extras else ""
    return f"[{t_cn}] {name} ({nid_disp}){extra_s}"


def build_doc_tree_lines(
    nodes: List[Dict[str, Any]],
    *,
    max_depth: Optional[int] = None,
    char_budget: Optional[int] = None,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
) -> Tuple[List[str], Dict[str, object]]:
    """
    按 parentId + 父节点 children 顺序生成类似 Unix tree 的文本（与 Planning 包 show_task_tree_in_project 风格一致）。
    节点 id 完整输出（FlowDoc 一般为 12 位 hex，无需再缩写）。

    max_depth：只展开到第 N 层（根=第 0 层；depth=1 即根+直接子节点），更深的子树折叠成
    「(+N 子节点已折叠, …root_id 展开)」单行标注。
    char_budget：未显式给 max_depth 时的字符预算——全量超预算就自动从深到浅收层级，
    找到能放下的最大深度；连第 0 层都放不下时按行截尾。超限绝不再整树丢弃
    （旧行为：truncate_tool_output 全有全无，271 节点超 7% 预算 → 模型一个节点都看不到）。
    meta 增补：applied_depth（自动/显式生效的层深，None=全量）、folded_descendants、clipped_lines。
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    for n in nodes:
        if not isinstance(n, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— nodes 标的是 List[Dict[str, Any]]，但源头是 FlowDoc 树 HTTP 响应的扁平节点表，运行期形状不受类型注解约束
            continue
        nid = n.get("id")
        if nid is not None:
            by_id[str(nid)] = n

    if not by_id:
        return (["FlowDoc 文档树", "（无节点）"], {"node_count": 0, "root_count": 0})

    children_of: Dict[str, List[str]] = defaultdict(list)
    root_ids: List[str] = []
    for nid, n in by_id.items():
        p = n.get("parentId")
        if p is not None and p != "":
            ps = str(p)
            if ps in by_id:
                children_of[ps].append(nid)
                continue
        root_ids.append(nid)

    roots = sorted(
        root_ids,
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

    # 按需排序子节点：大树折叠或浅 max_depth 时跳过深层未展开目录的排序开销。
    sorted_parents: Set[str] = set()

    def get_ordered_children(pid: str) -> Optional[List[str]]:
        child_ids = children_of.get(pid)
        if not child_ids:
            return None
        if len(child_ids) > 1 and pid not in sorted_parents:
            sorted_parents.add(pid)
            parent = by_id[pid]
            raw: Optional[List[Any]] = parent.get("children")
            if isinstance(raw, list) and raw:
                order_map = {str(c): i for i, c in enumerate(raw)}
                child_ids.sort(key=lambda cid: (order_map.get(cid, 10**9), cid))
            else:
                child_ids.sort()
        return child_ids

    # 单次纯结构遍历同时计算 subtree_size（折叠标注用）与全树最大层深（零字符串/时区格式化）。
    subtree_size: Dict[str, int] = {}
    max_seen_full = 0
    seen_measure: Set[str] = set()
    stack_m: List[Tuple[str, int, bool]] = [(r, 0, False) for r in reversed(roots)]
    while stack_m:
        nid, d, expanded = stack_m.pop()
        if expanded:
            total = 0
            for c in children_of.get(nid, ()):
                total += 1 + subtree_size.get(c, 0)
            subtree_size[nid] = total
            continue
        if nid in seen_measure:
            continue
        seen_measure.add(nid)
        if d > max_seen_full:
            max_seen_full = d
        subs = children_of.get(nid)
        if subs:
            stack_m.append((nid, d, True))
            for c in reversed(subs):
                stack_m.append((c, d + 1, False))
        else:
            subtree_size[nid] = 0

    # 时区解析提前至树级一次；节点标签按需懒算并跨回退深度复用，避免超预算逐层重算。
    tz_obj = zone_for(normalize_time_zone(time_zone))
    label_cache: Dict[str, str] = {}

    def get_label(nid: str, node: Dict[str, Any]) -> str:
        cached = label_cache.get(nid)
        if cached is not None:
            return cached
        nid_disp = _format_item_id(node.get("id"))
        t = str(node.get("type") or "node").strip()
        t_cn = _DOC_TYPE_CN.get(t, t)
        name = _sanitize_one_line(node.get("name") or "(未命名)")
        extras: List[str] = []
        if t == "document" and node.get("isEmpty") is True:
            extras.append("空")
        raw_ms = node.get("updatedAt")
        if raw_ms is not None:
            try:
                ms = int(raw_ms)
                dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(tz_obj)
                extras.append(f"更新 {dt.isoformat(timespec='minutes')}")
            except (TypeError, ValueError, OSError, OverflowError):
                pass
        extra_s = (" | " + " | ".join(extras)) if extras else ""
        lbl = f"[{t_cn}] {name} ({nid_disp}){extra_s}"
        label_cache[nid] = lbl
        return lbl

    def render(depth_limit: Optional[int], budget_abort: Optional[int] = None) -> Optional[Tuple[List[str], int]]:
        """按层深上限渲染；超 budget_abort 立即早停返回 None，否则返回 (lines, folded_descendants)。"""
        lines: List[str] = [title]
        running_len = len(title) + 1
        if budget_abort is not None and running_len > budget_abort:
            return None
        placed: Set[str] = set()
        folded = 0
        stack: List[Tuple[List[str], str, int, int]] = [(roots, "", 0, 0)]
        while stack:
            parent_ids, prefix, d, idx = stack.pop()
            if idx >= len(parent_ids):
                continue
            if idx + 1 < len(parent_ids):
                stack.append((parent_ids, prefix, d, idx + 1))
            nid = parent_ids[idx]
            node = by_id[nid]
            is_last = idx == len(parent_ids) - 1
            branch = "└── " if is_last else "├── "
            if nid in placed:
                line = f"{prefix}{branch}↪ 已在树中: {get_label(nid, node)}"
                lines.append(line)
                running_len += len(line) + 1
                if budget_abort is not None and running_len > budget_abort:
                    return None
                continue
            placed.add(nid)
            subs = children_of.get(nid)
            if subs and depth_limit is not None and d >= depth_limit:
                n_desc = subtree_size.get(nid) or len(subs)
                folded += n_desc
                line = f'{prefix}{branch}{get_label(nid, node)} (+{n_desc} 子节点已折叠, 传 root_id="{nid}" 展开)'
                lines.append(line)
                running_len += len(line) + 1
                if budget_abort is not None and running_len > budget_abort:
                    return None
                continue
            line = f"{prefix}{branch}{get_label(nid, node)}"
            lines.append(line)
            running_len += len(line) + 1
            if budget_abort is not None and running_len > budget_abort:
                return None
            if subs:
                ordered_subs = get_ordered_children(nid)
                if ordered_subs:
                    next_prefix = prefix + ("    " if is_last else "│   ")
                    stack.append((ordered_subs, next_prefix, d + 1, 0))
        return lines, folded

    def _text_len(ls: List[str]) -> int:
        return sum(len(l) + 1 for l in ls)

    applied_depth: Optional[int] = None
    if max_depth is not None:
        res = render(max(0, int(max_depth)))
        assert res is not None
        lines, folded = res
        applied_depth = max(0, int(max_depth))
    else:
        res = render(None, budget_abort=char_budget)
        if res is not None:
            lines, folded = res
        else:
            lines = []
            folded = 0
            found = False
            for d in range(max(max_seen_full - 1, 0), -1, -1):
                applied_depth = d
                res_d = render(d, budget_abort=char_budget if d > 0 else None)
                if res_d is not None:
                    lines, folded = res_d
                    found = True
                    break
            if not found:
                res_0 = render(0, budget_abort=None)
                assert res_0 is not None
                lines, folded = res_0
                applied_depth = 0

    clipped = 0
    if char_budget is not None and _text_len(lines) > char_budget:
        # 连第 0 层都放不下（根特别多）：按行截尾，永远保住开头层级
        kept: List[str] = []
        used = 0
        for l in lines:
            if used + len(l) + 1 > char_budget - 120:  # 给尾注留空间
                break
            kept.append(l)
            used += len(l) + 1
        clipped = len(lines) - len(kept)
        kept.append(f"… 另有 {clipped} 行未显示（传 root_id 查看特定子树，或用 doc_search 按标题搜索）")
        lines = kept

    meta["applied_depth"] = applied_depth
    meta["folded_descendants"] = folded if (max_depth is not None or applied_depth is not None) else 0
    meta["clipped_lines"] = clipped
    return lines, meta

# 工具定义（litellm 风格）
TOOL_DOC_GET_TREE: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "doc_get_tree",
        "description": "获取当前用户在 FlowDoc 中的文档树，返回**类似 Linux tree 的文本**（与 Planning 包任务树风格一致：├── / └── / │），便于浏览层级。每行含节点类型（文件夹/文档/论文/转写/网页/多维表格）、名称、**完整节点 id**（FlowDoc 一般为 12 位十六进制；**论文 paper** 用 doc_paper_get_sections / doc_paper_read / doc_paper_bake_html；**多维表格 flowbase** 用 flowbase_content_list（把节点 id 当 base_id 直接传）查看其表/仪表盘，再用 flowbase_table_rows_query 等读数据，**切勿对多维表格用 doc_read**；其余类型 doc_read 等）、以及文档「空」标记与最近更新时间等摘要。**不再返回整棵树的原始 JSON**。",
        "parameters": {
            "type": "object",
            "properties": {
                "root_id": {
                    "type": "string",
                    "description": "可选。若提供，只返回以该节点为根的子树（仍输出树状文本）；传 \"@drafts\" 可直接查看当前对话的「Flops草稿区」（/tmp/session-drafts-<sessionid>/）。",
                },
                "depth": {
                    "type": "integer",
                    "description": "可选。只展开到第 N 层（根=第 0 层；depth=1 即根+直接子节点）。更深子树折叠为「(+N 子节点已折叠, 传 root_id 展开)」单行。省略时返回全部层级；树过大时服务端会自动收层级并在 message 说明。",
                },
            },
            "required": [],
        },
    },
}

TOOL_DOC_SEARCH = {
    "type": "function",
    "function": {
        "name": "doc_search",
        "description": "搜索文档：标题+正文（正文命中带 snippet），返回 id/标题/类型/树内路径。找不到 doc_id 或只记得内容片段时首选。整串子串命中优先，多词按空格拆词 AND（大小写不敏感）。正文只覆盖普通文档（paper/转写/网页/多维表格只搜标题）。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词；整串子串命中优先，其次按空格拆词全部命中（AND）。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["title", "content", "both"],
                    "description": "搜索范围；默认 both（标题+正文）。只想按名字定位时用 title 更快。",
                },
                "root_id": {
                    "type": "string",
                    "description": "可选。只在该节点的子树内搜索；传 \"@drafts\" 仅在当前对话的「Flops草稿区」内搜索。",
                },
                "max_results": {
                    "type": "integer",
                    "description": "最多返回条数，默认 20。",
                },
            },
            "required": ["query"],
        },
    },
}

TOOL_DOC_CREATE_FROM_MD = {
    "type": "function",
    "function": {
        "name": "doc_create_from_md",
        "description": (
            "在 FlowDoc 中**新建一篇文档**（document），可选在创建时一次性写入 **initial_content_from_md**（Markdown）。"
            "正文在服务端经与 doc_write_as_md 相同的导入链路写入，无需再调 start/stop 或把 Markdown 当作聊天流输出。"
            "若只需空文档，传空的 initial_content_from_md 或省略该参数，之后用 doc_read / doc_edit_as_md 等继续。"
            "**写入正文必须遵守 `/tools/flowdoc` 包描述的「FlowDoc Markdown 协议约定（必读）」**——尤其段落之间用 `\\n\\n` 分隔（单 `\\n` 是 soft break 会被渲染成空格）。"
            + "\n" + PROTOCOL["short_reminder"]
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "parent_id": {
                    "type": "string",
                    "description": "父节点 ID（正式文件夹、用户根文件夹或另一篇文档的 id；**放用户正式根目录请传 `doc_get_tree` 中的根文件夹真实 id 或空字符串 `\"\"`**，禁止编造 `\"root\"` / `\"/\"` 等虚构值；**仅**存放真正临时/过程性中间资料或用户明确要求放「Flops草稿区」时才传 `\"@drafts\"`）。用户明确要求创建的正式交付文档应放入正式目录：优先遵从指定目录；未指定时结合上下文与 doc_get_tree 合理落位到真实正式目录（不必机械弹窗）；确实不清楚放哪时用 ask_user_question 给出从 doc_get_tree 查到的 2~4 个真实目录选项（卡片自带「其他（可自定义）」输入框支持自填路径），禁止猜测虚构目录，也不要默认塞进 `\"@drafts\"`。注意：**文件夹的父节点只能是文件夹**，但文档类节点（document/transcription/webpage/paper）可以挂在任意类型节点下，包括另一篇文档。",
                },
                "title": {
                    "type": "string",
                    "description": "文档标题（树中显示名称）。",
                },
                "initial_content_from_md": {
                    "type": "string",
                    "description": "可选。创建后立即写入的完整 Markdown 正文；省略或空字符串则创建空文档。**段落用 `\\n\\n` 分隔**——单 `\\n` 是 soft line break，渲染时会被并成一段用空格拼接（用户说「N 行」时几乎都是要 N 段、不是同段多软换行）。其余写入约定见 `/tools/flowdoc` 包描述「FlowDoc Markdown 协议约定（必读）」。",
                    "default": "",
                },
            },
            "required": ["parent_id", "title"],
        },
    },
}

TOOL_DOC_CREATE_FOLDER = {
    "type": "function",
    "function": {
        "name": "doc_create_folder",
        "description": (
            "在 FlowDoc 文档树中**新建一个空文件夹**（folder）。"
            "新建文档时把 **`doc_create_from_md` 的 `parent_id`** 设为该文件夹的 id，即可建在文件夹内。"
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
                    "description": "父节点 id（某正式文件夹或用户根文件夹）；**省略或空字符串 `\"\"`** 则在用户正式**根**下创建；仅在临时/过程性草稿或用户明确要求放「Flops草稿区」时才传 `\"@drafts\"`。",
                },
            },
            "required": ["name"],
        },
    },
}

TOOL_DOC_DELETE = {
    "type": "function",
    "function": {
        "name": "doc_delete",
        "description": "删除 FlowDoc 中的文档或文件夹。可单篇删除（item_ids 传一个 id）或批量删除（传多个 id）。删除文件夹会递归删除其下所有子项。根文件夹不可删除。",
        "parameters": {
            "type": "object",
            "properties": {
                "item_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要删除的文档或文件夹 ID 列表。可从 doc_get_tree 获取。",
                },
            },
            "required": ["item_ids"],
        },
    },
}

TOOL_DOC_MOVE = {
    "type": "function",
    "function": {
        "name": "doc_move",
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
                    "description": "目标父节点 ID（文件夹、根文件夹、另一篇文档的 id，或 \"@drafts\" 表示当前对话的「Flops草稿区」）。注意：文件夹只能移到文件夹下；文档类节点（document/transcription/webpage/paper）可移到文件夹或另一篇文档下。将草稿移动到正式目录会保持文档 ID、子文档、附件与历史引用。",
                },
            },
            "required": ["item_id", "parent_id"],
        },
    },
}

TOOL_DOC_UPDATE_META = {
    "type": "function",
    "function": {
        "name": "doc_update_meta",
        "description": (
            "更新文档 / 文件夹 / paper / subdoc 节点的**元信息**（**不动正文**）。"
            "当前唯一支持的字段是 `title`（标题/名称）；未来扩展 icon / cover / description / color 等其他 meta 字段时，会在本工具新增可选参数。"
            "改正文请用 doc_edit_as_md / doc_patch_as_md / doc_write_as_md，本工具不接受正文相关参数。"
            "参数采用 patch 风格：除 `item_id` 外的字段都是可选；**至少传一个** meta 字段才会真正调用服务端，否则报错。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "item_id": {
                    "type": "string",
                    "description": "要更新的节点 id（folder / document / transcription / webpage / paper / subdoc 均可）。",
                },
                "title": {
                    "type": "string",
                    "description": "新标题 / 名称。trim 后必须非空；文件夹与文档共用此字段（服务端字段名为 name）。不想改标题就**省略**此参数，不要传空串。",
                },
            },
            "required": ["item_id"],
        },
    },
}

TOOL_DOC_READ = {
    "type": "function",
    "function": {
        "name": "doc_read",
        "description": "读取 FlowDoc 中指定文档的完整 Markdown 正文。须先用 doc_get_tree 取 doc_id。要改已有正文时**默认**用 doc_edit_as_md；准备它时**每次都要再调本工具**。对话里更早的 doc_read **可能已过时**，不得凭记忆拼 old_string。本工具成功后：**不要**先用长篇 assistant 文字复述或铺垫，应**立即**在同一轮或下一轮直接发出**编辑类**工具调用（勿为省事改用 doc_write_as_md 整篇覆盖）。",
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

TOOL_DOC_WRITE_AS_MD = {
    "type": "function",
    "function": {
        "name": "doc_write_as_md",
        "description": (
            "transcription（会议记录 / 转写）节点禁止用本工具，必须用 doc_transcription_write 写结构化条目。"
            "将 Markdown **整篇覆盖**写入指定文档（**破坏性**：未出现在参数里的旧正文全部丢失）。"
            "**默认禁止**用本工具改已有文档：只要是在改「现成一篇」里的局部内容，必须用 doc_edit_as_md（多处就连发多次），**禁止**为省事、怕麻烦或「一次写完」而整篇覆盖。"
            "**仅**在下列情况之一才可用本工具：（1）**新建**文档后首次写入、或目标文档**实质为空**需一次性灌入；（2）用户**明确要求**整篇重写/清空重写；（3）正文已**损坏**、无法可靠用替换修复（先简要说明为何不能 edit/patch）。"
            "新建带初稿的文档请优先用 **doc_create_from_md**（一次完成创建 + initial_content_from_md）。"
            "若只是润色、增删段落、改几处措辞，**一律 edit/patch**。若需参考当前正文再决定怎么写，**先 doc_read**（历史 read 可能过时）。"
            "**写入正文必须遵守 `/tools/flowdoc` 包描述的「FlowDoc Markdown 协议约定（必读）」**——尤其段落之间用 `\\n\\n` 分隔（单 `\\n` 是 soft break 会被渲染成空格）。"
            + "\n" + PROTOCOL["short_reminder"]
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
                    "description": "将**完全替换**文档现有内容的 Markdown；调用前须确认符合工具描述中的例外情形，否则应改用 doc_edit_as_md。**段落用 `\\n\\n` 分隔**——单 `\\n` 是 soft line break，渲染时会被并成一段用空格拼接（用户说「N 行」时几乎都是要 N 段、不是同段多软换行）。",
                },
            },
            "required": ["doc_id", "markdown"],
        },
    },
}

TOOL_DOC_EDIT_AS_MD = {
    "type": "function",
    "function": {
        "name": "doc_edit_as_md",
        "description": (
            "对文档 Markdown 做一次精确替换（read-modify-write）。**改已有文档时的默认手段**。"
            "两种模式：传 `old_string`（精确）或 `prefix + suffix`（锚点，整段 `[prefix..suffix]` 含两端被 new_string 替换）。"
            "参数直接放顶层，不要再套 arguments。精确示例：{\"doc_id\":\"文档ID\",\"old_string\":\"原段\",\"new_string\":\"\"}；"
            "锚点示例：{\"doc_id\":\"文档ID\",\"prefix\":\"开头\",\"suffix\":\"结尾\",\"new_string\":\"索引\"}。"
            "missing/required 表示参数格式错误，应修参数后重试；禁止换锚点试探、猜写锁、让用户关客户端或升级成整篇 doc_write_as_md。"
            "只有明确的 not-found / multiple-match（正文未找到 / 多处匹配）才进入锚点诊断；no-change 探测也必须先通过参数解析，不能用 missing 判断是否匹配。"
            "**编辑约定（先读后改、锚点排序与 BOF/EOF 哨兵、`\\n` 换行规则、JSON-escape、code span verbatim 等）全部见 `/tools/flowdoc` 包描述的「编辑」段与「FlowDoc Markdown 协议约定（必读）」**，本工具不重复。"
            "本工具返回：`change_digest`（替换点前后片段 + 被删/被插预览）、`edit_mode`、`matched_old_string`、`affected_blocks`（含 `top_level_index` 供 blockId 漂移时滚动定位）；服务端触发兜底（如重叠 anchor 退化）时附 `warnings` 字段。"
            + "\n" + PROTOCOL["short_reminder"]
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string", "description": "要编辑的文档 ID。"},
                "old_string": {
                    "type": "string",
                    "description": "【精确模式】要被替换的原文片段，须逐字符从最近 doc_read 的 markdown 复制；默认须在文中唯一（除非 replace_all=true）。与 prefix/suffix 互斥。",
                },
                "prefix": {
                    "type": "string",
                    "description": "【锚点模式】要替换区间的**开头锚**，须从 doc_read 正文逐字符复制。与 suffix 同时给出，整段 [prefix..suffix] 含两端会被 new_string 替换。建议 ≥30 字 / 跨 ≥1 换行。**必须严格出现在 suffix 之前且不与 suffix 重叠**。特殊值 `\"<<BOF>>\"` = 区间从文档开头开始。",
                },
                "suffix": {
                    "type": "string",
                    "description": "【锚点模式】要替换区间的**结尾锚**，须从 doc_read 正文逐字符复制；服务端会为每个 prefix 起点配最近的 suffix。建议 ≥30 字 / 跨 ≥1 换行。**不要**把 suffix 字面塞进 prefix 尾部——锚点是围出一段而非标记一段的末尾，错写会触发兜底警告。特殊值 `\"<<EOF>>\"` = 区间一直延伸到文档末尾（从某处改写到 EOF 时首选）。",
                },
                "new_string": {
                    "type": "string",
                    "description": "替换后的文本；空字符串表示删除整段匹配。须与匹配文本不同。锚点模式下 **整段包含 prefix/suffix 都会被替换**——如需保留任一锚字面，在 new_string 里写回。",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "为 true 时替换所有出现（精确模式：所有 old_string；锚点模式：所有不同的配对区间）；为 false（默认）要求恰好 1 处匹配。",
                    "default": False,
                },
            },
            "required": ["doc_id", "new_string"],
        },
    },
}

TOOL_DOC_PATCH_AS_MD = {
    "type": "function",
    "function": {
        "name": "doc_patch_as_md",
        "description": (
            "**多处局部替换**的批量版 doc_edit_as_md：按顺序对同一 doc 应用多笔替换；**任一步失败则整次不写回**（事务性）。"
            "每笔 edit 项的字段 / 模式 / 约定与 doc_edit_as_md **完全相同**，详情见 `/tools/flowdoc` 包描述的「编辑」段与「FlowDoc Markdown 协议约定（必读）」。"
            "本工具特有的批量约束：每项默认 `replace_all=false`，匹配是在**当步剩余正文**中要求唯一；后一步的匹配段**不能仅落在此前某步 new 插入的文本中**（会失败）。"
            "本工具返回：`change_digests`（与 `edits` 顺序对应的文摘数组，每项含替换点前后片段、预览、`edit_mode`）；任一项触发兜底时附 `warnings` 字段（含项序号）。"
            + "\n" + PROTOCOL["short_reminder"]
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
                                "description": "【精确模式】要被替换的原文片段，须从最近 doc_read 逐字符复制。与 prefix/suffix 互斥。",
                            },
                            "prefix": {
                                "type": "string",
                                "description": "【锚点模式】要替换区间的开头锚（与 suffix 同时给出，整段含两端会被替换）；逐字符复制自 doc_read。**必须出现在 suffix 之前且不重叠**。特殊值 `\"<<BOF>>\"` = 从文档开头开始。",
                            },
                            "suffix": {
                                "type": "string",
                                "description": "【锚点模式】要替换区间的结尾锚；逐字符复制自 doc_read。**不要**把它塞进 prefix 尾部。特殊值 `\"<<EOF>>\"` = 一直延伸到文档末尾。",
                            },
                            "new_string": {
                                "type": "string",
                                "description": "替换后的文本；可为空表示删除。须与匹配文本不同。",
                            },
                            "replace_all": {
                                "type": "boolean",
                                "description": "为 true 时该项替换所有匹配段；默认 false（要求恰好 1 段）。",
                                "default": False,
                            },
                        },
                        "required": ["new_string"],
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
            "把一个 COS HTTPS 直链（含本对话用户/Agent 已上传的附件链接）转存到该文档命名空间下，"
            "返回**文档域**新 URL 与可直接塞进 doc_edit_as_md 的 markdown 片段。"
            "**插入文档前必须先经本工具**：直接复用对话域链接（CHAT_FILES/）会让资源跟着对话生命周期，文档侧拿到的就成了悬挂链接。"
            "\n两种用法（按 `as_image` 分支，互斥）：\n"
            "• **默认（as_image=false）：作为文件附件挂载**。返回 `markdown_card` / `markdown_inline` "
            "两种 `flopsfile:` 形态，渲染为文件胶囊（icon + 文件名 + 点开预览）。任意 MIME 都可。\n"
            "• **as_image=true：作为内嵌图片插入**。返回单个 `markdown` 字段（标准 `![alt](url)` 形态，"
            "可带 `flowdoc-image:` title 槽承载 width/caption），渲染为真正的行内 `<img>`。要求源 MIME 为 `image/*`；不是就硬拒绝。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "要把附件/图片挂到的文档 ID（document 或 paper 节点）。",
                },
                "source_url": {
                    "type": "string",
                    "description": "源文件的 COS 直链（*.myqcloud.com），可以是对话里现有的附件、之前工具上传过的文件等。",
                },
                "filename": {
                    "type": "string",
                    "description": "可选。新文件在文档下的存储文件名；不填优先使用图片上传时的原始名，否则从 source_url 末段推断。",
                },
                "as_image": {
                    "type": "boolean",
                    "description": "为 true 时走内嵌图片分支，返回 `![alt](url)` markdown，编辑器渲染为行内 `<img>`；要求源为 image/* MIME。默认 false（文件附件胶囊）。",
                    "default": False,
                },
                "alt": {
                    "type": "string",
                    "description": "仅 as_image=true 时使用。图片的 alt 文本（`![alt](url)` 里方括号内的内容）；不填默认取文件名 stem。",
                },
                "width": {
                    "type": "integer",
                    "description": "仅 as_image=true 时使用。**可选**——多数场景不要传，让图片按容器自适应。**只在用户明确要求某像素宽度时**才传；填正整数像素值（如 480）。会通过 title 槽 `flowdoc-image:w=...` 承载。",
                    "minimum": 1,
                },
                "caption": {
                    "type": "string",
                    "description": "仅 as_image=true 时使用。**可选**——只在用户明确要求加图注时再传，平时不要自作主张写。图片下方显示的图注文本；会通过 title 槽 `flowdoc-image:caption=...`（URL-encoded）承载。",
                },
                "crop": {
                    "type": "array",
                    "description": "仅 as_image=true 时使用。**可选**——非破坏裁剪矩形，4 个 [0,1] 浮点 `[x, y, width, height]`（分数 of 自然尺寸，**不影响 COS 上的源像素**，只改 image 节点的渲染裁剪）。**绝大多数情况不要传**——只在用户明确要求“裁剪显示某区域”时给。等价于全图（0,0,1,1）会被丢弃；任一分量越界 / 不合法也会被丢弃。",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                },
            },
            "required": ["doc_id", "source_url"],
        },
    },
}


def _filter_flat_to_subtree(flat: List[Dict[str, Any]], root_id: str) -> Optional[List[Dict[str, Any]]]:
    """把扁平节点表过滤为以 root_id 为根的子树；root_id 不存在返回 None。
    子边取 children 数组与 parentId 反向边的并集（与 build_doc_tree_lines 的 parentId 口径对齐）。"""
    rid = str(root_id).strip()
    valid: List[Dict[str, Any]] = [
        n for n in flat if isinstance(n, dict) and n.get("id") is not None  # pyright: ignore[reportUnnecessaryIsInstance] —— flat 标的是 List[Dict[str, Any]]，但源头是 FlowDoc 树 HTTP 响应的扁平节点表，运行期形状不受类型注解约束
    ]
    by_id: Dict[str, Dict[str, Any]] = {str(n["id"]): n for n in valid}
    if rid not in by_id:
        return None
    children_of: Dict[str, Set[str]] = defaultdict(set)
    for nid, n in by_id.items():
        children_raw: List[Any] = n.get("children") or []
        for c in children_raw:
            children_of[nid].add(str(c))
        p = n.get("parentId")
        if p not in (None, ""):
            children_of[str(p)].add(nid)
    ids: Set[str] = {rid}
    frontier = list(children_of.get(rid, ()))
    while frontier:
        ns = str(frontier.pop())
        if ns in ids:
            continue
        ids.add(ns)
        frontier.extend(children_of.get(ns, ()))
    return [
        n for n in valid if str(n.get("id")) in ids
    ]


# tree 文本预算：给 message/meta/JSON 包装留余量，保证最终结果稳过 truncate_tool_output
_DOC_TREE_TEXT_BUDGET = MAX_TOOL_OUTPUT_LENGTH - 2500


async def doc_get_tree_handler(
    root_id: Optional[str] = None,
    depth: Optional[int] = None,
    *,
    base_url: str,
    auth_header: str,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
    user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """获取文档树，返回树状文本（供模型阅读）。root_id 只返回子树（支持 @drafts）；depth 限制展开层级。
    树过大时自动收层级折叠而不是整树丢弃（历史事故：271 节点超预算 7% → 模型一个节点都看不到）。"""
    flat = await get_tree(base_url, auth_header)
    if not isinstance(flat, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— get_tree 标的是 List[Any]，但源头是 FlowDoc 树 HTTP 响应，运行期形状不受类型注解约束
        flat = []

    effective_root_id = root_id
    if user_id is not None:
        cid_s = conversation_id or ""
        resolved_root, is_empty_drafts, root_err = await resolve_root_id_for_read(
            root_id,
            user_id=user_id,
            conversation_id=cid_s,
            base_url=base_url,
            auth_header=auth_header,
            flat_tree=flat,
        )
        if root_err:
            return root_err
        if is_empty_drafts:
            logical_path = session_draft_logical_path(cid_s)
            return {
                "success": True,
                "tree": f"{DRAFT_ROOT_DISPLAY_NAME} ({DRAFT_ALIAS})\n（草稿区尚未创建或为空；逻辑路径 {logical_path}）",
                "meta": {"node_count": 0, "root_count": 0, "draft_area_exists": False},
                "message": (
                    f"当前对话的「{DRAFT_ROOT_DISPLAY_NAME}」尚未创建（按需创建，逻辑路径 {logical_path}）。"
                    f"首次向 parent_id=\"{DRAFT_ALIAS}\" 写入时会自动幂等创建。"
                ),
            }
        effective_root_id = resolved_root
        filtered_flat, _, _ = filter_tree_for_session(
            flat,
            user_id=user_id,
            current_conversation_id=cid_s,
        )
        flat = cast(List[Any], filtered_flat)

    if effective_root_id:
        sub = _filter_flat_to_subtree(flat, effective_root_id)
        if sub is None:
            return {
                "success": False,
                "error": f"root_id {root_id} 不在树中（注意 root_id 须是节点 id 而非标题；按标题找节点请用 doc_search）",
            }
        flat = cast(List[Any], sub)

    depth_int: Optional[int] = None
    if depth is not None:
        try:
            depth_int = max(0, int(depth))
        except (TypeError, ValueError):
            depth_int = None

    tree_lines, meta = build_doc_tree_lines(
        flat,
        max_depth=depth_int,
        char_budget=None if depth_int is not None else _DOC_TREE_TEXT_BUDGET,
        time_zone=time_zone,
    )
    tree_text = "\n".join(tree_lines)
    message = (
        f"共 {meta['node_count']} 个节点，{meta['root_count']} 个根；"
        "括号内为完整节点 id（可直接用于 doc_read、doc_create_from_md、doc_create_folder、doc_create_subdoc、doc_manage_subdoc、"
        "doc_paper_create_note_subdoc、doc_paper_create_exp_subdoc、doc_write_as_md、doc_edit_as_md、doc_delete、doc_move、parent_id）。"
        "**重要**：doc_create_from_md / doc_move 的 parent_id 不限于文件夹——文档类节点（document/transcription/webpage/paper）也可以直接作为父节点，新文档将在侧栏树中以缩进子项形式显示；只有 doc_create_folder 的 parent 必须是文件夹。"
    )
    _fold = meta.get("folded_descendants") or 0
    if depth_int is None and meta.get("applied_depth") is not None:
        message += (
            f"（树过大，已自动只展开到第 {meta['applied_depth']} 层，+{_fold} 个更深节点折叠；"
            '折叠行标注了各自的 root_id——传 root_id 展开对应子树，或用 doc_search 按标题搜索）'
        )
    elif depth_int is not None and _fold:
        message += f"（depth={depth_int}，+{_fold} 个更深节点已折叠，折叠行标注了展开用的 root_id）"
    if meta.get("clipped_lines"):
        message += f"（根层节点过多，另有 {meta['clipped_lines']} 行被截尾）"
    result = {
        "success": True,
        "tree": tree_text,
        "meta": meta,
        "message": message,
    }
    return truncate_tool_output(result)


async def doc_search_handler(
    query: str,
    mode: str = "both",
    root_id: Optional[str] = None,
    max_results: int = 20,
    *,
    base_url: str,
    auth_header: str,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
    user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """文档搜索：优先代理 FlowDoc 服务端 /api/search（标题+正文全文，服务端解码 Yjs
    快照匹配正文并带命中片段）；服务端不可用（旧版/网络故障）时回落本地标题搜索。
    匹配语义两侧一致：整串子串命中优先，其次空格拆词 AND；大小写不敏感。
    会话上下文存在时严格按草稿区权限过滤结果与 root_id（含服务端缓存命中防绕过）。"""
    q = str(query or "").strip()
    if not q:
        return {"success": False, "error": "query 不能为空"}
    mode_s = str(mode or "both").strip().lower() or "both"
    if mode_s not in ("title", "content", "both"):
        return {"success": False, "error": f"mode 必须是 title/content/both，收到 {mode!r}"}
    try:
        limit = max(1, min(int(max_results), 50))
    except (TypeError, ValueError):
        limit = 20

    session_scoped = user_id is not None
    filtered_flat: Optional[List[Dict[str, Any]]] = None
    hidden_container_ids: Set[str] = set()
    filtered_by_id: Dict[str, Dict[str, Any]] = {}
    effective_root_id = root_id

    if session_scoped:
        assert user_id is not None
        cid_s = conversation_id or ""
        try:
            raw_flat = await get_tree(base_url, auth_header)
        except Exception as exc:
            return {
                "success": False,
                "error_code": "draft_auth_check_unavailable",
                "error": f"无法校验搜索目录结构: {exc}",
            }
        if not isinstance(raw_flat, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 外部 HTTP 响应防御
            raw_flat = []
        # 搜索沿用 FlowDoc 既有账户权限语义：仅支持 root_id="@drafts" 别名并隐藏系统容器目录本身，
        # 不把草稿区目录树可见性升级为全局搜索阻断。
        resolved_root, is_empty_drafts, root_err = await resolve_root_id_for_read(
            root_id,
            user_id=user_id,
            conversation_id=cid_s,
            base_url=base_url,
            auth_header=auth_header,
            flat_tree=raw_flat,
            enforce_tree_visibility=False,
        )
        if root_err:
            return root_err
        if is_empty_drafts:
            return truncate_tool_output({
                "success": True,
                "query": q,
                "mode": mode_s,
                "results": [],
                "total_matched": 0,
                "message": f"当前对话的「{DRAFT_ROOT_DISPLAY_NAME}」尚未创建或为空，无命中。",
            })
        effective_root_id = resolved_root
        idx_search = classify_draft_tree(raw_flat)
        hidden_container_ids = (
            (idx_search.tmp_root_ids - idx_search.tmp_has_legacy_formal_children)
            | set(idx_search.session_folder_owner.keys())
            | idx_search.ambiguous_draft_node_ids
        )
        filtered_flat = []
        for raw_n in raw_flat:
            if not isinstance(raw_n, dict):
                continue
            nd = cast(Dict[str, Any], raw_n)
            if str(nd.get("id") or "").strip() in idx_search.ambiguous_draft_node_ids:
                continue
            filtered_flat.append(nd)
        filtered_by_id = {
            str(n["id"]): n for n in filtered_flat if n.get("id") is not None
        }

    def _filtered_path_of(nid: str) -> str:
        parts: List[str] = []
        seen: Set[str] = set()
        cur = filtered_by_id.get(nid)
        while cur is not None:
            cid = str(cur.get("id"))
            if cid in seen:
                break
            seen.add(cid)
            parts.append(_sanitize_one_line(cur.get("name") or "(未命名)", max_len=40))
            p = cur.get("parentId")
            cur = filtered_by_id.get(str(p)) if p not in (None, "") else None
        return " / ".join(reversed(parts))

    # ---- 首选：FlowDoc 服务端搜索 ----
    api_err: Optional[str] = None
    upstream_limit = 50 if session_scoped else limit
    try:
        api = await search_docs_api(
            base_url,
            auth_header,
            q=q,
            mode=mode_s,
            root_id=effective_root_id,
            max_results=upstream_limit,
        )
    except Exception as e:
        api = None
        api_err = repr(e)
    if isinstance(api, dict) and api.get("ok"):
        results: List[Dict[str, Any]] = []
        n_title = n_content = 0
        for e in cast(List[Dict[str, Any]], api.get("results") or []):
            eid = str(e.get("id") or "").strip()
            if session_scoped:
                if not eid or eid in hidden_container_ids:
                    continue
            if len(results) >= limit:
                break
            matched: List[Any] = e.get("matched") or []
            if "title" in matched:
                n_title += 1
            if "content" in matched:
                n_content += 1
            node_name = (
                filtered_by_id[eid].get("name")
                if (session_scoped and eid in filtered_by_id)
                else e.get("name")
            )
            entry_path = (
                _filtered_path_of(eid)
                if (session_scoped and eid in filtered_by_id)
                else e.get("path")
            )
            entry: Dict[str, Any] = {
                "id": e.get("id"),
                "type": e.get("type"),
                "label": _doc_node_label(
                    {"id": e.get("id"), "type": e.get("type"), "name": node_name,
                     "updatedAt": e.get("updatedAt")},
                    time_zone,
                ),
                "path": entry_path,
                "matched": matched,
            }
            if e.get("snippet"):
                entry["snippet"] = e["snippet"]
            results.append(entry)

        # 缓解 flowdoc-server /api/search 50 条硬上限截断导致合法正式文档标题被未授权草稿挤出的饥饿问题：
        # 当标题模式或混合模式下可见结果不足 limit 时，用已过滤全量树的标题命中补齐（绝不泄密）。
        upstream_results_raw = cast(List[Dict[str, Any]], api.get("results") or [])
        upstream_capped = bool(
            session_scoped
            and (int(api.get("total_matched") or 0) > len(results) or len(upstream_results_raw) >= upstream_limit)
        )
        if session_scoped and mode_s in ("title", "both") and len(results) < limit and filtered_flat is not None:
            pool_nodes: List[Dict[str, Any]] = filtered_flat
            if effective_root_id:
                sub_pool = _filter_flat_to_subtree(cast(List[Any], filtered_flat), effective_root_id)
                pool_nodes = sub_pool if sub_pool is not None else []
            seen_result_ids: Set[str] = {str(r.get("id") or "") for r in results}
            ql_sup = q.lower()
            terms_sup = [t for t in ql_sup.split() if t]
            exact_sup: List[Dict[str, Any]] = []
            term_sup: List[Dict[str, Any]] = []
            for n in pool_nodes:
                nid_s = str(n.get("id") or "")
                if not nid_s or nid_s in seen_result_ids or nid_s in hidden_container_ids:
                    continue
                nl_s = str(n.get("name") or "").lower()
                if ql_sup in nl_s:
                    exact_sup.append(n)
                elif len(terms_sup) > 1 and all(t in nl_s for t in terms_sup):
                    term_sup.append(n)
            def _updated_ts(x: Dict[str, Any]) -> float:
                v = x.get("updatedAt")
                return float(v) if isinstance(v, (int, float)) else 0.0

            exact_sup.sort(key=_updated_ts, reverse=True)
            term_sup.sort(key=_updated_ts, reverse=True)
            for n in exact_sup + term_sup:
                if len(results) >= limit:
                    break
                nid_s = str(n.get("id") or "")
                n_title += 1
                results.append({
                    "id": nid_s,
                    "type": str(n.get("type") or "node"),
                    "label": _doc_node_label(n, time_zone),
                    "path": _filtered_path_of(nid_s),
                    "matched": ["title"],
                })

        total = len(results) if session_scoped else (api.get("total_matched") or len(results))
        scanned = api.get("content_docs_scanned")
        message = f"命中 {total} 个节点（标题命中 {n_title}、正文命中 {n_content}"
        if isinstance(scanned, int) and mode_s in ("content", "both") and not session_scoped:
            message += f"；正文扫描 {scanned} 篇"
        message += "）。"
        if not session_scoped and total > limit:
            message += f"仅返回前 {limit} 个。"
        if upstream_capped and mode_s in ("content", "both"):
            message += "（注：上游正文搜索存在单次 50 条上限，已按当前会话权限过滤并用可见标题补齐；如需精准定位某目录请传 root_id。）"
        if not results:
            message = "无命中。可换更短的关键词重试（多词按 AND 匹配），或 doc_get_tree 浏览层级。"
        return truncate_tool_output({
            "success": True,
            "query": q,
            "mode": mode_s,
            "results": results,
            "total_matched": total,
            "message": message,
        })
    if isinstance(api, dict) and api.get("_status") == 404 and "root_id" in str(api.get("error") or ""):
        return {"success": False, "error": f"root_id {root_id} 不在树中"}
    if api_err is None and isinstance(api, dict):
        api_err = str(api.get("error") or f"http {api.get('_status')}")

    # ---- 回落：本地标题搜索（旧版 FlowDoc 服务端无 /api/search 时仍可用） ----
    flat: List[Any] = (
        [n for n in filtered_flat if str(n.get("id") or "").strip() not in hidden_container_ids]
        if (session_scoped and filtered_flat is not None)
        else await get_tree(base_url, auth_header)
    )
    if effective_root_id:
        sub = _filter_flat_to_subtree(flat, effective_root_id)
        if sub is None:
            return {"success": False, "error": f"root_id {root_id} 不在树中"}
        flat = cast(List[Any], sub)
    if not isinstance(flat, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— get_tree 标的是 List[Any]，但源头是 FlowDoc 树 HTTP 响应，运行期形状不受类型注解约束
        flat = []

    by_id: Dict[str, Dict[str, Any]] = {}
    for _n in flat:
        if isinstance(_n, dict):
            _n = cast(Dict[str, Any], _n)
            if _n.get("id") is not None:
                by_id[str(_n["id"])] = _n

    def _path_of(nid: str) -> str:
        parts: List[str] = []
        seen: Set[str] = set()
        cur = by_id.get(nid)
        while cur is not None:
            cid = str(cur.get("id"))
            if cid in seen:
                break
            seen.add(cid)
            parts.append(_sanitize_one_line(cur.get("name") or "(未命名)", max_len=40))
            p = cur.get("parentId")
            cur = by_id.get(str(p)) if p not in (None, "") else None
        return " / ".join(reversed(parts))

    q_lower = q.lower()
    terms = [t for t in q_lower.split() if t]
    exact_hits: List[Dict[str, Any]] = []
    term_hits: List[Dict[str, Any]] = []
    for n in by_id.values():
        name = str(n.get("name") or "")
        nl = name.lower()
        if q_lower in nl:
            exact_hits.append(n)
        elif len(terms) > 1 and all(t in nl for t in terms):
            term_hits.append(n)

    def _upd_key(n: Dict[str, Any]):
        u = n.get("updatedAt")
        return u if isinstance(u, (int, float)) else 0

    exact_hits.sort(key=_upd_key, reverse=True)
    term_hits.sort(key=_upd_key, reverse=True)
    ranked = (exact_hits + term_hits)[:limit]
    total = len(exact_hits) + len(term_hits)

    results = [
        {
            "id": str(n.get("id")),
            "type": str(n.get("type") or "node"),
            "label": _doc_node_label(n, time_zone),
            "path": _path_of(str(n.get("id"))),
        }
        for n in ranked
    ]
    message = f"标题命中 {total} 个节点" + (f"（返回前 {limit} 个）" if total > limit else "") + "。"
    if not results:
        message = (
            "标题无命中。可换更短的关键词重试（多词按 AND 匹配），或 doc_get_tree 浏览层级。"
        )
    message += "（FlowDoc 服务端搜索暂不可用，本次已回落为本地标题搜索"
    if mode_s in ("content", "both"):
        message += "，正文未搜索"
    message += "。）"
    out = {
        "success": True,
        "query": q,
        "mode": mode_s,
        "results": results,
        "total_matched": total,
        "message": message,
        "fallback": "local_title",
    }
    if api_err:
        out["server_search_error"] = api_err[:200]
    return truncate_tool_output(out)


async def doc_create_from_md_handler(
    parent_id: str,
    title: str,
    initial_content_from_md: str = "",
    *,
    base_url: str,
    auth_header: str,
    owner_id: str = "",
) -> Dict[str, Any]:
    """创建文档；若提供 Markdown 则立即整篇导入（与 doc_write_as_md 同源）。"""
    md = initial_content_from_md
    item = await create_document(base_url, auth_header, title=title, parent_id=parent_id or None)
    doc_id = item.get("id")
    if not doc_id:
        return {"success": False, "error": "FlowDoc 未返回文档 ID"}
    if not md.strip():
        return truncate_tool_output(
            {
                "success": True,
                "doc_id": doc_id,
                "message": "已创建空文档。可随后用 doc_read、doc_write_as_md、doc_edit_as_md 等继续编辑。",
            }
        )
    access_token = _extract_access_token(auth_header)
    imp = await crawl_import_to_doc(base_url, doc_id, md, access_token, owner_id=owner_id)
    if not imp.get("success"):
        return {
            "success": False,
            "error": "文档已创建，但初始正文导入失败：" + str(imp.get("error", "写入初始 Markdown 失败")),
            "doc_id": doc_id,
            "document_created": True,
            **{k: imp[k] for k in ("validation_errors", "body_unchanged") if k in imp},
        }
    out: Dict[str, object] = {
        "success": True,
        "doc_id": doc_id,
        "message": "已创建文档并写入初始 Markdown。",
    }
    for k in ("affected_block_ids", "affected_blocks", "snapshot_id"):
        if k in imp:
            out[k] = imp[k]
    return truncate_tool_output(out)


async def doc_create_folder_handler(
    name: str,
    parent_id: Optional[str] = None,
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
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
            "message": f"已创建文件夹「{nm}」；folder_id={fid}，可作为 doc_create_from_md 等的 parent_id。",
        }
    )


async def doc_delete_handler(
    item_ids: List[str],
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    """删除一个或多个文档/文件夹。"""
    if not item_ids:
        return {"success": False, "error": "item_ids 不能为空"}
    deleted: List[str] = []
    errors: List[Dict[str, Any]] = []
    for iid in item_ids:
        if not iid or not isinstance(iid, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— item_ids 来自 LLM 工具调用参数，运行时类型不受静态声明保证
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


async def doc_move_handler(
    item_id: str,
    parent_id: str,
    *,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    """将文档或文件夹移动到新父节点下。"""
    item = await move_item(base_url, auth_header, item_id, parent_id)
    return {
        "success": True,
        "item": item,
        "message": f"已移动到 {parent_id} 下。",
    }


async def doc_update_meta_handler(
    item_id: str,
    *,
    title: Optional[str] = None,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    """更新节点元信息（patch 风格，目前只接受 title）。"""
    iid = (item_id or "").strip()
    if not iid:
        return {"success": False, "error": "item_id 不能为空"}

    update_kwargs: Dict[str, Any] = {}
    if title is not None:
        new_title = title.strip()
        if not new_title:
            return {"success": False, "error": "title 去除首尾空白后为空；不想改标题请省略此参数。"}
        update_kwargs["name"] = new_title

    if not update_kwargs:
        return {"success": False, "error": "至少传一个 meta 字段（当前仅支持 title）才能调用 doc_update_meta。"}

    try:
        item = await update_tree_item(base_url, auth_header, iid, **update_kwargs)
    except Exception as e:
        return {"success": False, "error": str(e)}

    changed = sorted(update_kwargs.keys())
    return {
        "success": True,
        "item": item,
        "changed_fields": changed,
        "message": f"已更新 meta 字段：{', '.join(changed)}",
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


# JSON-escape-leak \u7c7b\u7684\u53cd\u659c\u6760\u8f6c\u4e49\uff1aagent \u770b doc_read \u5de5\u5177\u7ed3\u679c\u7684 JSON \u5b57\u7b26\u4e32\uff0c
# \u9519\u628a JSON \u534f\u8bae\u5c42\u7684 `\"` \u5f53\u6210 markdown \u5185\u5bb9\u91cc\u7684\u53cd\u659c\u6760\u8f6c\u4e49\u7167\u642c\uff0c\u5bfc\u81f4 old_string
# \u6bd4\u771f\u5b9e\u6587\u6863\u591a\u51fa\u53cd\u659c\u6760\u3002CommonMark \u5141\u8bb8\u7ed9\u4efb\u610f ASCII \u6807\u70b9\u52a0\u53cd\u659c\u6760\uff08\u8bed\u4e49\u4e0d\u53d8\uff09\uff0c
# \u4f46\u6211\u4eec\u53ea\u6562\u5265\u90a3\u4e9b markdown **\u6c38\u8fdc\u4e0d\u7528\u4f5c\u8bed\u4e49\u6807\u8bb0**\u7684\u5b57\u7b26\u2014\u2014\u5265 `\*` \u4f1a\u8bef\u4f24
# \u771f\u5b9e\u6587\u6863\u91cc\u9632 bold \u7684\u8f6c\u4e49\uff08\u5982 doc_read \u5e8f\u5217\u5316 literal `**` \u65f6\u5199\u6210 `\*\*`\uff09\u3002
#
# \u5b89\u5168\u7b56\u7565\uff1a\u4ec5\u4f5c\u4e3a\u989d\u5916\u5019\u9009\uff0c**\u4e0d\u66ff\u6362**\u539f needle \u2014\u2014 \u539f\u59cb\u5b57\u7b26\u4e32\u4ecd\u662f\u9996\u8981\u5019\u9009\u3002
# \u53ea\u6709\u5f53\u539f\u59cb\u5339\u914d\u5931\u8d25\u65f6\u8fd9\u4e2a\u5019\u9009\u624d\u6709\u673a\u4f1a\u3002\u8fd9\u6837\u4fdd\u8bc1\uff1a\u6587\u6863\u82e5\u771f\u7684\u5b58\u4e86 `\"` \u5b57\u9762\uff0c
# \u539f\u59cb needle \u76f4\u63a5\u547d\u4e2d\uff1b\u6587\u6863\u82e5\u53ea\u662f `"`\uff0c\u5265\u6389\u53cd\u659c\u6760\u540e\u7684\u5019\u9009\u4ecd\u80fd\u547d\u4e2d\u3002
# 注意：`$` 自 inline 公式上线后**不再**是"永远无语义"——`\$` 在 plain text 里是真转义
# （让本应被 eqRe 吃掉的 `$x$` 留作字面），脱掉它会把字面文本变成被识别的公式。所以从这条
# fallback 候选集合里摘掉 `$`，让 needle 里的 `\$` 保持原样匹配文档的 `\$`。
_REDUNDANT_ESCAPE_CHARS = "\"',;:?@%^{}/="
_BACKSLASH_ESCAPE_RE = re.compile(
    r"\\([" + re.escape(_REDUNDANT_ESCAPE_CHARS) + r"])"
)


def _strip_redundant_backslash_escapes(s: str) -> str:
    """\u5265\u6389 needle \u91cc markdown \u6c38\u8fdc\u4e0d\u9700\u8981\u7684\u53cd\u659c\u6760\u8f6c\u4e49\uff08JSON-leak \u515c\u5e95\uff09\u3002
    \u4fdd\u7559 `\\*` `\\_` `\\#` `\\[ \\]` `\\(\\)` `\\!` `\\|` `\\<>\\&` `\\~` `\\\\` \u7b49
    markdown \u771f\u7528\u5f97\u5230\u7684\u8f6c\u4e49\u4e0d\u52a8\uff0c\u907f\u514d\u8bef\u4f24\u9632 bold / \u9632 link \u4e4b\u7c7b\u7684\u771f\u5b9e\u6587\u6863\u5185\u5bb9\u3002
    """
    return _BACKSLASH_ESCAPE_RE.sub(r"\1", s)


_BACKSLASH_RUN_RE = re.compile(r"\\+")


def _halve_even_backslash_runs(s: str) -> str:
    """\u628a needle \u91cc\u300c\u5076\u6570\u957f\u5ea6\u300d\u7684\u53cd\u659c\u6760\u8fde\u6bb5\u6298\u534a\uff08`\\\\`\u2192`\\`\u3001`\\\\\\\\`\u2192`\\\\`\uff09\uff0c\u5947\u6570\u957f\u5ea6\u6bb5\u539f\u6837\u4e0d\u52a8\u3002

    \u4e13\u6cbb\uff1adoc_read \u628a\u6587\u6863\u539f\u6587\u5e8f\u5217\u5316\u6210 JSON \u5de5\u5177\u7ed3\u679c\u65f6\uff0c1 \u4e2a\u5b57\u9762\u53cd\u659c\u6760\uff08\u5982\u4ee3\u7801\u5757\u884c\u5c3e\u7eed\u884c\u7b26 `\\`\uff09
    \u663e\u793a\u4e3a `\\\\`\uff1bagent \u8bef\u628a\u8fd9\u4e2a\u534f\u8bae\u5c42\u7684 `\\\\` \u5f53\u6210\u5185\u5bb9\u3001\u6784\u9020 old_string \u65f6\u53c8 JSON-escape \u4e00\u5c42\uff0c
    \u6700\u7ec8\u4f20\u8fdb\u6765\u7684 needle \u6bd4\u771f\u5b9e\u6587\u6863\u591a\u7ffb\u4e00\u500d\u53cd\u659c\u6760 \u2192 exact \u5339\u914d\u5931\u8d25\uff08\u5178\u578b\u89c1 ``--world \\`` \u8fd9\u7c7b\u884c\uff09\u3002

    \u5b89\u5168\uff1a\u5076\u6570\u6bb5\u6298\u534a\u6b63\u662f\u300c\u53cc\u91cd\u8f6c\u4e49\u300d\u7684\u9006\u8fd0\u7b97\uff1b\u5947\u6570\u6bb5\uff08\u542b\u6b63\u786e\u7684\u5355\u4e2a `\\`\uff09\u4fdd\u6301\u4e0d\u53d8\uff0c\u4e0d\u4f1a\u8bef\u5220\u5408\u6cd5\u53cd\u659c\u6760\u3002
    \u4ec5\u4f5c\u515c\u5e95\u5019\u9009\uff0c\u539f needle \u4ecd\u4e3a\u9996\u8981\u5019\u9009\uff1b\u4e14 replace_all=false \u65f6\u8981\u6c42\u552f\u4e00\u547d\u4e2d\uff0c\u8fdb\u4e00\u6b65\u9650\u5236\u8bef\u4f24\u3002
    """
    def _repl(m: "re.Match[str]") -> str:
        n = len(m.group(0))
        return "\\" * (n // 2) if n % 2 == 0 else m.group(0)

    return _BACKSLASH_RUN_RE.sub(_repl, s)


def _old_string_search_candidates(needle: str) -> List[str]:
    """
    在「仍以 doc_read 正文为准」的前提下，对模型传入的 old_string 做有界变体，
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

    # JSON-escape-leak \u515c\u5e95\uff1a\u628a needle \u91cc\u591a\u4f59\u7684\u53cd\u659c\u6760\u8f6c\u4e49\u5265\u6389\u4f5c\u4e3a\u5019\u9009
    # \uff08\u6587\u6863\u771f\u7684\u5b58\u4e86 `\X` \u5b57\u9762\u7684\u8bdd\uff0c\u539f\u59cb needle \u4ecd\u662f\u9996\u8981\u5019\u9009\uff1b\u53ea\u5728\u539f\u59cb\u5339\u914d\u5931\u8d25\u65f6\u8fd9\u4e2a\u5019\u9009\u624d\u7528\u4e0a\uff09
    stripped = _strip_redundant_backslash_escapes(needle)
    if stripped != needle:
        add(stripped)
        add(stripped.rstrip("\n"))
        add(stripped.rstrip())

    # 代码块续行符等被 agent 过度转义（`\` → `\\`）时，把偶数反斜杠连段折半作为兜底候选
    halved = _halve_even_backslash_runs(needle)
    if halved != needle:
        add(halved)
        add(halved.rstrip("\n"))
        add(halved.rstrip())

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


ANCHOR_BOF_TOKEN = "<<BOF>>"
ANCHOR_EOF_TOKEN = "<<EOF>>"


def _resolve_anchor_range_in_document(
    haystack: str, prefix: str, suffix: str, *, replace_all: bool
) -> Tuple[Optional[List[Tuple[int, int]]], Optional[str], Optional[str]]:
    """
    锚点模式：用 prefix + suffix 唯一锁定区间 [prefix..suffix]（含两端）。
    返回 (ranges, error, advisory)。advisory 为 None 表示"姿势标准"；非 None 表示成功但触发了
    robustness 兜底（如 suffix 与 prefix 尾部重叠时自动退化为 prefix-as-old_string），调用方应
    把它原样回传给 agent 作为 warning，使其学到正确姿势。

    特殊哨兵（无需在文中存在）：
      - prefix == "<<BOF>>" 表示"从文档开头开始"
      - suffix == "<<EOF>>" 表示"延伸到文档末尾"
      二者不可同时使用（等价于整篇覆盖，应改用 doc_write_as_md）。

    replace_all=false 时仅在唯一配对成功才返回 1 段，否则错误信息中带候选预览。
    复用 _old_string_search_candidates 的有界容错。
    """
    if not (isinstance(prefix, str) and isinstance(suffix, str)):  # pyright: ignore[reportUnnecessaryIsInstance] —— 来自 LLM 工具调用参数（payload.get），运行时类型不受本函数声明类型保证
        return None, "anchor mode requires non-empty prefix and suffix", None
    if prefix == "" or suffix == "":
        return None, "anchor mode requires non-empty prefix and suffix", None

    bof = prefix == ANCHOR_BOF_TOKEN
    eof = suffix == ANCHOR_EOF_TOKEN

    if bof and eof:
        return None, (
            "anchor sentinels <<BOF>> and <<EOF>> together mean 'replace the entire document'; "
            "use doc_write_as_md for full overwrites instead."
        ), None

    # === A：suffix 出现在 prefix 内部（非末尾），属于无意义重叠，硬拒。 ===
    if not bof and not eof and suffix in prefix and not prefix.endswith(suffix):
        return None, (
            "anchor misuse: your `suffix` appears INSIDE `prefix` (not at its tail). "
            "Anchor mode replaces the region BETWEEN prefix-end and suffix-start, so they must "
            "not overlap. Pick a `suffix` that appears in the document AFTER `prefix` ends, "
            "or switch to old_string mode."
        ), None

    # === A.2：prefix 与 suffix 完全相等，无意义。 ===
    if not bof and not eof and prefix == suffix:
        return None, (
            "anchor misuse: `prefix` equals `suffix`. Anchor mode needs two distinct anchors "
            "framing a region; if you just want to replace one occurrence of this text, use "
            "old_string mode."
        ), None

    # ---- C：哨兵路径（<<BOF>> / <<EOF>>） ----
    if bof or eof:
        if bof:
            # 只匹配 suffix，region = [0, suffix_end]
            s_cands = sorted(dict.fromkeys(_old_string_search_candidates(suffix)), key=len, reverse=True)
            chosen_ranges: Optional[List[Tuple[int, int]]] = None
            for s_cand in s_cands:
                positions: List[int] = []
                i = haystack.find(s_cand)
                while i >= 0:
                    positions.append(i)
                    i = haystack.find(s_cand, i + 1)
                if positions:
                    chosen_ranges = sorted({(0, p + len(s_cand)) for p in positions})
                    break
            if not chosen_ranges:
                return None, (
                    "anchor <<BOF>> mode: `suffix` not found in document. "
                    "Copy the exact closing-anchor text from the latest doc_read markdown."
                ), None
        else:
            # eof: 只匹配 prefix，region = [prefix_start, len(haystack)]
            p_cands = sorted(dict.fromkeys(_old_string_search_candidates(prefix)), key=len, reverse=True)
            chosen_ranges = None
            doc_end = len(haystack)
            for p_cand in p_cands:
                positions: List[int] = []
                i = haystack.find(p_cand)
                while i >= 0:
                    positions.append(i)
                    i = haystack.find(p_cand, i + 1)
                if positions:
                    chosen_ranges = sorted({(p, doc_end) for p in positions})
                    break
            if not chosen_ranges:
                return None, (
                    "anchor <<EOF>> mode: `prefix` not found in document. "
                    "Copy the exact opening-anchor text from the latest doc_read markdown."
                ), None

        # sentinel 模式下所有 region 共享同一端点（BOF→0 或 EOF→len(haystack)）。
        # 多 region 必定重叠，replace_all 也救不了——直接拒绝，提示收紧另一端锚。
        if len(chosen_ranges) > 1:
            previews: List[str] = []
            for s, e in chosen_ranges[:5]:
                head = haystack[s : s + 60].replace("\n", " ⏎ ")
                line = haystack.count("\n", 0, s) + 1
                previews.append(f"  - line {line} (chars {s}..{e}): '{head}...'")
            more = "" if len(chosen_ranges) <= 5 else f"\n  (and {len(chosen_ranges) - 5} more)"
            anchor_label = "<<BOF>> + suffix" if bof else "prefix + <<EOF>>"
            return None, (
                f"{anchor_label} matches {len(chosen_ranges)} candidate regions but they all share "
                "the same sentinel endpoint, so any pair would overlap. "
                "Pick a more specific non-sentinel anchor (longer / more unique text).\n"
                + "\n".join(previews) + more
            ), None
        return chosen_ranges, None, None

    # ---- 常规双锚路径 ----
    p_cands = sorted(dict.fromkeys(_old_string_search_candidates(prefix)), key=len, reverse=True)
    s_cands = sorted(dict.fromkeys(_old_string_search_candidates(suffix)), key=len, reverse=True)

    def _all_positions(pat: str) -> List[int]:
        out: List[int] = []
        if not pat:
            return out
        i = haystack.find(pat)
        while i >= 0:
            out.append(i)
            i = haystack.find(pat, i + 1)
        return out

    # 按 (前缀+后缀) 综合长度优先，命中即停（更长候选 = 更贴近原文）
    chosen_ranges = None
    pair_order: List[Tuple[int, str, str]] = []
    for p_cand in p_cands:
        for s_cand in s_cands:
            pair_order.append((len(p_cand) + len(s_cand), p_cand, s_cand))
    pair_order.sort(key=lambda t: t[0], reverse=True)

    for _w, p_cand, s_cand in pair_order:
        p_positions = _all_positions(p_cand)
        if not p_positions:
            continue
        s_positions = _all_positions(s_cand)
        if not s_positions:
            continue
        regions: List[Tuple[int, int]] = []
        si = 0
        for pp in p_positions:
            pend = pp + len(p_cand)
            while si < len(s_positions) and s_positions[si] < pend:
                si += 1
            if si >= len(s_positions):
                break
            sp = s_positions[si]
            regions.append((pp, sp + len(s_cand)))
        uniq = sorted(set(regions))
        if uniq:
            chosen_ranges = uniq
            break

    # === B：常规路径无果，但 prefix 以 suffix 收尾 → 退化为 old_string=prefix 整段替换。 ===
    advisory: Optional[str] = None
    if not chosen_ranges and prefix.endswith(suffix):
        actual = _resolve_old_string_in_document(haystack, prefix, replace_all=replace_all)
        if actual is not None:
            L = len(actual)
            fb_ranges: List[Tuple[int, int]] = []
            start = 0
            while True:
                i = haystack.find(actual, start)
                if i < 0:
                    break
                fb_ranges.append((i, i + L))
                start = i + L
                if not replace_all:
                    break
            if fb_ranges:
                chosen_ranges = fb_ranges
                advisory = (
                    "anchor robustness fallback: your `suffix` was the literal tail of `prefix`, "
                    "so anchor pairing was impossible (suffix can't occur after prefix-end). "
                    "Server fell back to treating your `prefix` as an exact `old_string` and "
                    "replacing that whole region. Next time, pick a `suffix` that appears AFTER "
                    "`prefix` in the doc, or — if your intent was 'replace from here to end of "
                    "document' — pass `suffix: \"<<EOF>>\"` explicitly."
                )

    if not chosen_ranges:
        return None, (
            "anchor pair not found: prefix and/or suffix missing from document, or no suffix "
            "occurs after a prefix. Server applied same bounded fixes as old_string mode "
            "(quotes, NBSP, zero-width, full/half-width punctuation, JSON-leak backslash escapes like `\\\"`). "
            "Copy the exact text — including leading/trailing spaces and newlines — from the "
            "latest doc_read markdown. For open-ended edits use sentinels: "
            "`prefix: \"<<BOF>>\"` (replace from start) or `suffix: \"<<EOF>>\"` (replace to end)."
        ), None

    if not replace_all and len(chosen_ranges) > 1:
        previews: List[str] = []
        for s, e in chosen_ranges[:5]:
            head = haystack[s : s + 60].replace("\n", " ⏎ ")
            line = haystack.count("\n", 0, s) + 1
            previews.append(f"  - line {line} (chars {s}..{e}): '{head}...'")
        more = "" if len(chosen_ranges) <= 5 else f"\n  (and {len(chosen_ranges) - 5} more)"
        return None, (
            f"anchor pair matches {len(chosen_ranges)} distinct regions; refusing to edit. "
            "Use a longer/more specific prefix or suffix, or set replace_all=true.\n"
            + "\n".join(previews) + more
        ), None

    return chosen_ranges, None, advisory


def _splice_replacements(haystack: str, ranges: List[Tuple[int, int]], new_s: str) -> str:
    """按字节范围把 ranges 内的内容整体替换为 new_s（一次性 build，避免 .replace 二次定位的歧义）。"""
    pieces: List[str] = []
    last = 0
    for s, e in sorted(ranges):
        if s < last:
            raise ValueError(f"overlapping ranges: prev_end={last}, next_start={s}")
        pieces.append(haystack[last:s])
        pieces.append(new_s)
        last = e
    pieces.append(haystack[last:])
    return "".join(pieces)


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


async def doc_read_handler(
    doc_id: str,
    *,
    base_url: str,
    auth_header: str,
    timeout_ms: int = 30000,
    headless: bool = True,
) -> Dict[str, Any]:
    """通过爬取前端 export 页面获取文档的 Markdown 内容。"""
    # 安全网：多维表格(flowbase) 节点没有 Yjs 正文（数据在独立的 flowbase.db），
    # 爬 export 页只会得到空内容让 agent 空转。命中就直接指路到 flowbase 工具，
    # 而不是返回一篇空文档。best-effort：取节点类型失败就照常走爬取，不影响普通文档。
    try:
        item = await get_item(base_url, auth_header, doc_id)
    except Exception:
        item = None
    if item and str(item.get("type") or "") == "flowbase":
        return {
            "ok": False,
            "type": "flowbase",
            "message": (
                "这是一个多维表格（FlowBase），不是普通文档，没有可读的 Markdown 正文。"
                f"请改用 flowbase_content_list（base_id 直接传本节点 id：{doc_id}）列出它的表/仪表盘，"
                "再用 flowbase_table_rows_query 读行数据。"
            ),
        }
    access_token = _extract_access_token(auth_header)
    result = await crawl_export_doc(base_url, doc_id, access_token, timeout_ms=timeout_ms, headless=headless)
    if result.get("success") and isinstance(result.get("markdown"), str):
        # 独立 JSON 字段、置于 markdown 之后（dict 保序）：让指纹与提醒成为模型
        # 拼下一个编辑参数前最后读到的内容，不污染正文本身。
        result["content_hash"] = _markdown_content_hash(result["markdown"])
        result["reminder"] = _DOC_READ_EDIT_REMINDER
    return result


# doc_read 成功返回里紧跟 markdown 的编辑提醒：静态 description/包 system_prompt 里的同款
# 告诫已被实测证明压不过上下文里旧正文的多次重复（stale anchor 事故），提示必须出现在
# 「拼下一个编辑参数前最后读到的位置」= 工具返回本身。独立 JSON 字段，绝不混入 markdown。
_DOC_READ_EDIT_REMINDER = "请基于本次读取的完整内容来编辑，不要凭借印象或历史记忆"

# 文档被他端改写后（read → 外部修改 → edit）的预警文案；成功路径也要报。
_DOC_STALE_WARNING = "文档自你最近一次读取后已被外部修改"


def _markdown_content_hash(markdown: str) -> str:
    """文档正文指纹（sha256 前 16 hex）。doc_read 返回给模型，read-gate 里记
    「最近一次读到的版本」，编辑时对比即可发现 read→edit 窗口内的外部改写。"""
    return hashlib.sha256((markdown or "").encode("utf-8")).hexdigest()[:16]


_CLOSEST_MATCH_MAX_DOC_CHARS = 500_000  # 超大文档跳过相似度扫描，避免把事件循环钉死在失败路径上
_CLOSEST_MATCH_MAX_NEEDLE_CHARS = 2000  # 比较只取 old_string 前段，够定位锚点即可
_CLOSEST_MATCH_MAX_WINDOWS = 4000  # 滑窗数量上限：行数多时按步长抽样
_CLOSEST_MATCH_MIN_RATIO = 0.5


def _closest_match_in_document(haystack: str, needle: str) -> Optional[Tuple[str, float]]:
    """在 haystack 中找与 needle 最相似的连续片段（按行滑窗 + SequenceMatcher）。

    返回 (片段, 相似度) 或 None（文档过大 / 完全不相似）。片段是 haystack 的连续
    切片，逐字符原文，绝不做任何归一化或转义——供模型直接用作新的 old_string 锚。
    """
    if not haystack or not needle:
        return None
    if len(haystack) > _CLOSEST_MATCH_MAX_DOC_CHARS:
        return None
    needle_cmp = needle[:_CLOSEST_MATCH_MAX_NEEDLE_CHARS]
    target_len = max(len(needle_cmp), 1)
    starts = [0]
    for i, ch in enumerate(haystack):
        if ch == "\n":
            starts.append(i + 1)
    step = max(1, len(starts) // _CLOSEST_MATCH_MAX_WINDOWS)
    sm = difflib.SequenceMatcher(autojunk=False)
    sm.set_seq2(needle_cmp)
    best_ratio = 0.0
    best_span: Optional[Tuple[int, int]] = None
    for si in range(0, len(starts), step):
        start = starts[si]
        end = min(len(haystack), start + target_len)
        nl = haystack.find("\n", end)
        end = len(haystack) if nl < 0 else nl  # 窗口延伸到行末，保持片段行完整
        window = haystack[start:end]
        if not window:
            continue
        sm.set_seq1(window)
        if sm.real_quick_ratio() <= best_ratio or sm.quick_ratio() <= best_ratio:
            continue
        r = sm.ratio()
        if r > best_ratio:
            best_ratio = r
            best_span = (start, end)
    if best_span is None or best_ratio < _CLOSEST_MATCH_MIN_RATIO:
        return None
    return haystack[best_span[0] : best_span[1]], best_ratio


def _augment_exact_not_found_error(out: Dict[str, Any], haystack: str, old_string: str) -> Dict[str, Any]:
    """exact 模式 old_string 定位失败时，把「当前正文里最相似的片段 + 行动指引」并进
    错误结果——失败此刻 handler 手里就是最新全文，直接喂回省掉一轮 doc_read。"""
    if haystack.count(old_string) > 1:
        # 定位失败的真实原因是多处匹配而非内容消失，closest_match 只会误导
        out["hint"] = (
            "old_string 在当前正文中出现多于一次。请加长片段使其全文唯一，"
            "或改用 replace_all=true / 锚点模式（prefix + suffix）。"
        )
        return out
    m = _closest_match_in_document(haystack, old_string)
    if m is not None:
        out["closest_match"] = m[0]
        out["similarity"] = round(m[1], 3)
        out["hint"] = (
            "文档可能已被他端修改，closest_match 是当前最新正文中与你的 old_string "
            "最相似的片段（逐字符原文）。请以它为锚重试；若需更大范围上下文再 doc_read。"
        )
    else:
        out["hint"] = (
            "old_string 在当前正文中找不到相近内容——对应段落可能已被删除或整段改写。"
            "请重新 doc_read 获取最新全文后换锚重试。"
        )
    return out


def _reject_nested_flowdoc_arguments(  # pyright: ignore[reportUnusedFunction] —— server.py 的工具 adapter 入口共用
    payload: Dict[str, Any], *, tool_name: str,
) -> Optional[Dict[str, Any]]:
    """按工具识别多套 arguments 的形状；不解包执行、不回显字段值。"""
    if set(payload) != {"arguments"}:
        return None
    inner = payload["arguments"]
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except (ValueError, RecursionError):
            return None
    if not isinstance(inner, dict):
        return None
    rules = {
        "doc_edit_as_md": (
            {"doc_id", "new_string", "old_string", "prefix", "suffix", "oldText", "newText"},
            "这是顶层参数缺失，不是正文锚点没找到；",
            "请把 doc_id / new_string / old_string 或 prefix+suffix 放在顶层，不要套 arguments。",
        ),
        "doc_write_as_md": (
            {"doc_id", "markdown"},
            "这是顶层参数缺失，不是正文锚点没找到；",
            "请把 doc_id / markdown 放在顶层，不要套 arguments。",
        ),
        "show_visual": (
            {"mode", "code", "title", "visual_id"},
            "这是顶层参数缺失，不是参数值不对；",
            '请把 mode / code / title 放在顶层，不要套 arguments。正确形态：'
            '{"mode":"svg","code":"<svg/>","title":"示意图"}；更新已有图时 visual_id 也放在顶层。',
        ),
    }
    rule = rules.get(tool_name)
    if rule is None:
        return None
    fields, explanation, instruction = rule
    if not fields.intersection(cast(Dict[str, Any], inner)):
        return None
    return {
        "success": False,
        "error_code": "invalid_tool_arguments",
        "stage": "argument_validation",
        "received_top_level_keys": sorted(payload),
        "error": explanation + instruction + "修正参数后重试。",
    }


def _parse_edit_spec_from_payload(
    payload: Dict[str, Any], field_prefix: str = ""
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    从工具参数解析编辑规格。两种互斥模式：
      - exact：必填 old_string（兼容 oldText），整段精确替换。
      - anchor：必填 prefix + suffix，服务端在 doc_read 正文里唯一锁定 [prefix..suffix]（含两端）。
    new_string（兼容 newText）可为空表示删除。返回 (spec, error)。
    spec 形如 {"mode": "exact"|"anchor", "new_string": str, ...mode-specific...}。
    """
    pp = f"{field_prefix}: " if field_prefix else ""

    raw_old = payload.get("old_string")
    if raw_old is None:
        raw_old = payload.get("oldText")
    raw_prefix = payload.get("prefix")
    raw_suffix = payload.get("suffix")

    has_old = raw_old is not None and str(raw_old) != ""
    has_pref = raw_prefix is not None and str(raw_prefix) != ""
    has_suff = raw_suffix is not None and str(raw_suffix) != ""
    has_anchor = has_pref or has_suff

    if has_old and has_anchor:
        return None, f"{pp}provide either old_string OR (prefix + suffix), not both"
    if not has_old and not has_anchor:
        return None, f"{pp}missing old_string (exact mode) or prefix+suffix (anchor mode)"
    if has_anchor and not (has_pref and has_suff):
        return None, f"{pp}anchor mode requires BOTH prefix and suffix (non-empty)"

    if "new_string" in payload:
        raw_new = payload["new_string"]
    elif "newText" in payload:
        raw_new = payload["newText"]
    else:
        return None, f"{pp}missing new_string"
    if raw_new is None:
        raw_new = ""
    new_s = str(raw_new)

    if has_old:
        return {"mode": "exact", "old_string": str(raw_old), "new_string": new_s}, None
    return {
        "mode": "anchor",
        "prefix": str(raw_prefix),
        "suffix": str(raw_suffix),
        "new_string": new_s,
    }, None


def _resolve_edit_spec_in_document(
    haystack: str, spec: Dict[str, Any], *, replace_all: bool
) -> Tuple[Optional[List[Tuple[int, int]]], Optional[str], Optional[str]]:
    """
    根据 spec.mode 返回 haystack 中要被替换的 (start, end) 范围列表（与 _splice_replacements 配套使用）。
    返回 (ranges, error, advisory)：advisory 仅在 anchor 模式触发兜底/降级时出现，调用方应把它
    作为 warning 回传给 agent。
    """
    mode = spec.get("mode")
    if mode == "exact":
        actual = _resolve_old_string_in_document(haystack, spec["old_string"], replace_all=replace_all)
        if actual is None:
            return None, (
                "old_string not found, or matched more than once while replace_all is false. "
                "Server tries bounded fixes: curly vs straight quotes, trailing newlines, NBSP vs space, "
                "stripping zero-width chars, common full/half-width punctuation (e.g. ！ vs !), "
                "and stripping JSON-leak backslash escapes (e.g. `\\\"` → `\"`). "
                "Prefer copying the exact substring from the latest doc_read markdown — "
                "remember doc_read returns the markdown as a JSON-encoded string, so a literal `\"` in the doc "
                "appears as `\\\"` in the JSON; don't carry that protocol-layer escape into old_string. "
                "Use a longer unique anchor / replace_all=true, "
                "or switch to anchor mode (prefix + suffix) to skip the verbatim middle."
            ), None
        # 收集 actual 在 haystack 中的所有出现位置
        ranges: List[Tuple[int, int]] = []
        start = 0
        L = len(actual)
        while True:
            i = haystack.find(actual, start)
            if i < 0:
                break
            ranges.append((i, i + L))
            start = i + L
            if not replace_all:
                break
        return ranges, None, None
    if mode == "anchor":
        return _resolve_anchor_range_in_document(
            haystack, spec["prefix"], spec["suffix"], replace_all=replace_all
        )
    return None, f"unknown edit spec mode: {mode!r}", None


async def doc_write_as_md_handler(
    doc_id: str,
    markdown: str,
    *,
    base_url: str,
    auth_header: str,
    owner_id: str = "",
) -> Dict[str, Any]:
    """通过爬取前端 import 页面将 Markdown 整篇写入文档。"""
    item = await get_item(base_url, auth_header, doc_id)
    if str(item.get("type") or "").lower() == "transcription":
        return {
            "success": False,
            "error_code": "structured_transcription_required",
            "error": "transcription 节点禁止用 doc_write_as_md；请打开 /tools/flowdoc/transcription，使用 doc_transcription_write 写入 speaker/time/content 结构化条目。",
        }
    access_token = _extract_access_token(auth_header)
    return await crawl_import_to_doc(base_url, doc_id, markdown, access_token, owner_id=owner_id)


async def doc_edit_as_md_handler(
    doc_id: str,
    new_string: str,
    *,
    base_url: str,
    auth_header: str,
    owner_id: str = "",
    old_string: Optional[str] = None,
    prefix: Optional[str] = None,
    suffix: Optional[str] = None,
    replace_all: bool = False,
    export_timeout_ms: int = 30000,
    import_timeout_ms: int = 45000,
    expected_content_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """
    导出 Markdown → 按 spec（old_string 精确 / prefix+suffix 锚点）唯一定位 → 整篇写回。
    两种模式互斥；anchor 模式下匹配区间含两端。默认要求唯一匹配。

    expected_content_hash：调用方（adapter）从 read-gate 取的「最近一次 doc_read 的正文指纹」；
    与本次导出的实际指纹不一致说明 read→edit 窗口内文档被他端改写，结果里附 warnings 预警
    （成功路径也附——旧锚碰巧还在时编辑会静默写在过时认知上，这正是要暴露的病）。
    """
    spec, spec_err = _parse_edit_spec_from_payload(
        {
            "old_string": old_string,
            "prefix": prefix,
            "suffix": suffix,
            "new_string": new_string,
        }
    )
    if spec_err:
        return {"success": False, "error": spec_err}
    assert spec is not None

    access_token = _extract_access_token(auth_header)
    exported = await crawl_export_doc(
        base_url, doc_id, access_token, timeout_ms=export_timeout_ms, headless=True
    )
    if not exported.get("success"):
        return exported
    content = exported.get("markdown")
    if not isinstance(content, str):
        return {"success": False, "error": "导出结果缺少 markdown 字段"}
    stale = bool(expected_content_hash) and expected_content_hash != _markdown_content_hash(content)

    ranges, resolve_err, advisory = _resolve_edit_spec_in_document(content, spec, replace_all=replace_all)
    if ranges is None:
        out: Dict[str, Any] = {"success": False, "error": resolve_err}
        if spec["mode"] == "exact":
            _augment_exact_not_found_error(out, content, spec["old_string"])
        if stale:
            out["warnings"] = [_DOC_STALE_WARNING]
        return out

    matched_olds = [content[s:e] for s, e in ranges]
    if all(m == spec["new_string"] for m in matched_olds):
        return {"success": False, "error": "No changes: new_string equals the matched text."}

    new_content = _splice_replacements(content, ranges, spec["new_string"])
    # Materialize in the final document context: a reference-looking insertion
    # inside an existing code example must stay literal, not query the store.
    actual_old = matched_olds[0]
    imp = await crawl_import_to_doc(
        base_url, doc_id, new_content, access_token, timeout_ms=import_timeout_ms,
        owner_id=owner_id, edit_base_markdown=content, edit_ranges=ranges,
        edit_focus=(actual_old, spec["new_string"]),
    )
    if not imp.get("success"):
        return imp

    replaced_n = len(ranges)
    out = {
        "success": True,
        "message": (
            f"Edit applied ({replaced_n} occurrence(s) replaced)."
            if replaced_n > 1
            else "Edit applied (single occurrence replaced)."
        ),
        "edit_mode": spec["mode"],
        "replace_all": replace_all,
        "occurrences_replaced": replaced_n,
        "matched_old_string": actual_old,
    }
    ab = imp.get("affected_block_ids")
    out["affected_block_ids"] = ab if isinstance(ab, list) else []
    abx = imp.get("affected_blocks")
    out["affected_blocks"] = abx if isinstance(abx, list) else []
    sid = imp.get("snapshot_id")
    if isinstance(sid, str) and sid:
        out["snapshot_id"] = sid
    out["change_digest"] = _markdown_change_digest(content, actual_old, spec["new_string"])
    _warns = [w for w in ([_DOC_STALE_WARNING] if stale else []) + ([advisory] if advisory else []) if w]
    if _warns:
        out["warnings"] = _warns
    return out


async def doc_patch_as_md_handler(
    doc_id: str,
    edits: List[object],
    *,
    base_url: str,
    auth_header: str,
    owner_id: str = "",
    export_timeout_ms: int = 30000,
    import_timeout_ms: int = 45000,
    expected_content_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """导出一次，在内存中按顺序应用多处 replace(..., 1)，再整篇写回；任一步失败则不写回。
    expected_content_hash 语义同 doc_edit_as_md_handler（read→edit 窗口外部改写预警）。"""
    if not isinstance(edits, list) or len(edits) == 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— edits 来自 LLM 工具调用参数，运行时类型不受静态声明保证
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
    stale = bool(expected_content_hash) and expected_content_hash != _markdown_content_hash(content)
    current = content
    applied_new_strings: List[str] = []
    change_digests: List[Dict[str, Any]] = []
    warnings: List[str] = [_DOC_STALE_WARNING] if stale else []
    for i, ed in enumerate(edits):
        if not isinstance(ed, dict):
            return {"success": False, "error": f"edits[{i}] must be an object"}
        ed = cast(Dict[str, Any], ed)
        spec, err = _parse_edit_spec_from_payload(ed, field_prefix=f"edits[{i}]")
        if err:
            return {"success": False, "error": err}
        assert spec is not None
        new_s = spec["new_string"]
        replace_all_i = _parse_replace_all_flag(ed.get("replace_all"))
        ranges, r_err, advisory_i = _resolve_edit_spec_in_document(current, spec, replace_all=replace_all_i)
        if ranges is None:
            out_err: Dict[str, Any] = {"success": False, "error": f"edits[{i}]: {r_err}"}
            if spec["mode"] == "exact":
                _augment_exact_not_found_error(out_err, current, spec["old_string"])
            if stale:
                out_err["warnings"] = [_DOC_STALE_WARNING]
            return out_err
        if advisory_i:
            warnings.append(f"edits[{i}]: {advisory_i}")
        matched_olds = [current[s:e] for s, e in ranges]
        if all(m == new_s for m in matched_olds):
            return {"success": False, "error": f"edits[{i}]: new_string equals matched text (no change)."}
        # 每个匹配段都不得落在此前某次 new 插入的文本里
        for m in matched_olds:
            conflict = _patch_old_conflicts_with_previous_new_strings(m, applied_new_strings, i)
            if conflict:
                return {"success": False, "error": conflict}
        actual_old = matched_olds[0]
        d = _markdown_change_digest(current, actual_old, new_s)
        d["edit_index"] = i
        d["edit_mode"] = spec["mode"]
        d["matched_old_string"] = actual_old
        change_digests.append(d)
        current = _splice_replacements(current, ranges, new_s)
        applied_new_strings.append(new_s)
    imp = await crawl_import_to_doc(
        base_url, doc_id, current, access_token, timeout_ms=import_timeout_ms,
        owner_id=owner_id, edit_base_markdown=content,
    )
    if not imp.get("success"):
        return imp
    out: Dict[str, Any] = {
        "success": True,
        "message": f"Applied {len(edits)} edit(s).",
        "applied_count": len(edits),
    }
    ab = imp.get("affected_block_ids")
    out["affected_block_ids"] = ab if isinstance(ab, list) else []
    abx = imp.get("affected_blocks")
    out["affected_blocks"] = abx if isinstance(abx, list) else []
    sid = imp.get("snapshot_id")
    if isinstance(sid, str) and sid:
        out["snapshot_id"] = sid
    out["change_digests"] = change_digests
    if warnings:
        out["warnings"] = warnings
    return out


_SUBDOC_ANCHOR_TYPES = frozenset({"document", "transcription", "webpage", "paper"})

_DEFAULT_SUBDOC_DISPLAY_NAMES = {
    "document": "新文档",
    "webpage": "新网页",
    "transcription": "新录音转写",
    "paper": "新 PDF 论文",
}


def _item_is_embedded_subdoc(item: Dict[str, Any]) -> bool:
    _meta_raw = item.get("meta")
    m = cast(Dict[str, Any], _meta_raw) if isinstance(_meta_raw, dict) else {}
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
            "subdoc_id 为内嵌文档自己的节点 id（doc_read / doc_get_tree 可见；subdoc 亦可能有独立 id）。"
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
) -> Dict[str, Any]:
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
) -> Dict[str, Any]:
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
    _sub_meta_raw = sub.get("meta")
    sm = cast(Dict[str, Any], _sub_meta_raw) if isinstance(_sub_meta_raw, dict) else {}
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
    pm: Dict[str, Any] = dict(parent.get("meta") or {})
    raw_subs_v = pm.get("subdocs")
    raw_subs: List[Any] = cast(List[Any], raw_subs_v) if isinstance(raw_subs_v, list) else []
    new_subs: List[Any] = [
        x
        for x in raw_subs
        if not (isinstance(x, dict) and str(cast(Dict[str, Any], x).get("id") or "").strip() == sid)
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
    if not url.strip():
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


def _flowdoc_image_title(
    width: Optional[int],
    caption: Optional[str],
    crop: Optional[Tuple[float, float, float, float]] = None,
) -> str:
    """构造 image 节点的 markdown title 槽（与 FlowDoc markdown.js imageToMarkdown 对齐）。

    形态：`flowdoc-image:w=300|caption=<url-encoded>|crop=x,y,w,h`；只 emit 有值的 KV；都没有则返回空串。
    crop：传 (x, y, w, h) 4 元组，4 个 [0,1] 浮点，分数 of 自然尺寸；任一分量越界或矩形等价于全图则丢弃。
    """
    def _fmt_frac(v: float) -> str:
        s = f"{v:.3f}".rstrip("0").rstrip(".")
        return s if s else "0"

    kvs: List[str] = []
    if isinstance(width, int) and width > 0:
        kvs.append(f"w={width}")
    cap = (caption or "").strip("﻿").strip()
    if cap:
        kvs.append("caption=" + quote(cap, safe=""))
    if crop is not None:
        try:
            cx, cy, cw, ch = (float(crop[0]), float(crop[1]), float(crop[2]), float(crop[3]))
            valid = (
                cw > 0 and ch > 0 and cx >= 0 and cy >= 0
                and cx + cw <= 1.0001 and cy + ch <= 1.0001
            )
            is_full = (
                valid and abs(cx) < 0.001 and abs(cy) < 0.001
                and abs(cw - 1) < 0.001 and abs(ch - 1) < 0.001
            )
            if valid and not is_full:
                kvs.append(
                    f"crop={_fmt_frac(cx)},{_fmt_frac(cy)},{_fmt_frac(cw)},{_fmt_frac(ch)}"
                )
        except (TypeError, ValueError, IndexError):
            pass
    if not kvs:
        return ""
    return "flowdoc-image:" + "|".join(kvs)


def _md_image(alt: str, url: str, title: str) -> str:
    safe_alt = (alt or "").replace("]", r"\]")
    if title:
        return f"![{safe_alt}]({url} \"{title}\")"
    return f"![{safe_alt}]({url})"


async def _copy_url_to_doc_attachments(
    *,
    doc_id: str,
    source_url: str,
    base_url: str,
    auth_header: str,
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """共享底层：把 *.myqcloud.com 对象转存到 DOC_ATTACHMENTS/<doc_id>/ 下。

    校验 doc_id 可访问 + 源 URL 合法 → 计算文件名 → COS copy。成功返回
    `{success: True, url, filename, mime_type, size_bytes}`；失败返回 `{success: False, error}`。
    上层（attach_file / 内嵌图片）按 mime 自行决定后续 markdown 形态。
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
    if not fn_input:
        uploaded = get_upload_metadata(src)
        if uploaded.get("mime_type", "").startswith("image/"):
            fn_input = uploaded.get("filename", "")
    base_name = _safe_attachment_basename(fn_input or src_key.rsplit("/", 1)[-1])
    # This is an opaque collision-avoidance suffix, so UTC is both stable and
    # independent of the web worker's host timezone.
    ts = datetime.now(timezone.utc).strftime("%y%m%d%H%M")
    prefix = uuid.uuid4().hex[:8]
    object_name = f"{prefix}_{ts}_{base_name}"
    folder_name = f"DOC_ATTACHMENTS/{did}"

    try:
        cp = cast(Dict[str, Any], copy_object_to_cos_url(
            src_key,
            folder_name=folder_name,
            object_name=object_name,
            bucket=DEFAULT_BUCKET,
            source_bucket=src_bucket,
            source_region=src_region,
        ))
    except Exception as e:
        logger.exception("_copy_url_to_doc_attachments: copy failed")
        return {"success": False, "error": f"COS copy 失败: {e}"}

    new_url = str(cp.get("url") or "")
    if not new_url:
        return {"success": False, "error": "COS copy 未返回新 URL"}
    size_bytes = cp.get("size_bytes") if isinstance(cp.get("size_bytes"), int) else None
    mime_type = cp.get("mime_type") if isinstance(cp.get("mime_type"), str) else None

    # 视频附件被搬进 doc 时，preview 镜像不能丢：源端已有 ready 镜像 → COS-copy 那份
    # 到 doc 路径；没有 → 走正常 worker enqueue。这样 FlowDoc 里点开视频也能直接预览。
    if isinstance(mime_type, str) and mime_type.lower().startswith("video/"):
        try:
            from subsystems.video_preview_system import inherit_or_enqueue_preview_for_copied_video
            inherit_or_enqueue_preview_for_copied_video(
                source_url=src,
                new_url=new_url,
                new_filename=base_name,
                mime_type=mime_type,
            )
        except Exception:
            logger.exception("inherit_or_enqueue_preview_for_copied_video failed: %s -> %s", src, new_url)

    return {
        "success": True,
        "url": new_url,
        "filename": base_name,
        "mime_type": mime_type,
        "size_bytes": size_bytes,
    }


async def doc_attach_file_from_url_handler(
    doc_id: str,
    source_url: str,
    *,
    base_url: str,
    auth_header: str,
    filename: Optional[str] = None,
    as_image: bool = False,
    alt: Optional[str] = None,
    width: Optional[int] = None,
    caption: Optional[str] = None,
    crop: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """
    把一个 *.myqcloud.com 上的对象复制到 DOC_ATTACHMENTS/<doc_id>/ 下。

    两种返回形态（按 `as_image` 分支）：
    - **默认（as_image=False）**：作为文件附件，返回 `markdown_card` / `markdown_inline`
      两种 `flopsfile:` 形态，渲染为文件胶囊（icon + 文件名 + 点开预览）。
    - **as_image=True**：作为内嵌图片，返回单个 `markdown` 字段（`![alt](url ...)`），
      渲染为真正的 `<img>`。要求源 MIME 为 `image/*`；不是时硬拒绝。可选传
      `alt` / `width`（像素）/ `caption` / `crop`（4 个 [0,1] 浮点 [x,y,w,h]，
      非破坏裁剪 of 自然尺寸）以走 `flowdoc-image:` title 槽。
    要求调用者对该 doc 有访问权（通过 FlowDoc API 校验）。
    """
    copied = await _copy_url_to_doc_attachments(
        doc_id=doc_id,
        source_url=source_url,
        base_url=base_url,
        auth_header=auth_header,
        filename=filename,
    )
    if not copied.get("success"):
        return copied

    new_url = copied["url"]
    base_name = copied["filename"]
    mime_type = copied.get("mime_type")
    size_bytes = copied.get("size_bytes")

    if as_image:
        mt = (mime_type or "").strip().lower()
        if not mt.startswith("image/"):
            return {
                "success": False,
                "error": (
                    f"as_image=True 要求源为图片 MIME（image/*），当前为 {mime_type!r}。"
                    "非图片请改用 as_image=False 走文件附件路径。"
                ),
            }
        # alt 默认为文件名 stem，便于失败回退时仍可读
        alt_text = (alt if isinstance(alt, str) else "").strip()
        if not alt_text:
            stem = base_name.rsplit(".", 1)[0] if "." in base_name else base_name
            alt_text = stem
        w = width if isinstance(width, int) and width > 0 else None
        crop_tuple = None
        if crop is not None:
            try:
                vs = [float(v) for v in crop]
                if len(vs) == 4:
                    crop_tuple = (vs[0], vs[1], vs[2], vs[3])
            except (TypeError, ValueError):
                crop_tuple = None
        title = _flowdoc_image_title(w, caption, crop_tuple)
        return {
            "success": True,
            "url": new_url,
            "filename": base_name,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "markdown": _md_image(alt_text, new_url, title),
            "message": (
                "已作为内嵌图片转存到文档命名空间（DOC_ATTACHMENTS/）。"
                "把 markdown 整段塞进 doc_edit_as_md 的 new_string 即可，渲染为行内 <img>。"
            ),
        }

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
            "把 markdown_card 或 markdown_inline 整段塞进 doc_edit_as_md 的 new_string 即可。"
        ),
    }


# ── 飞书同步工具（并入 FlowDoc 工具包）──────────────────────────────────────────
# 三个飞书同步工具原属独立的 /tools/feishu_sync 包，现并入本包，Agent 打开 flowdoc
# 即可同时用文档操作与同步操作。HTTP 客户端仍复用 tools/feishu_sync/client.py（不重写）。
# 推送时正文与 doc_read 同源（crawl_export_doc 爬前端 export 页导 Markdown），因为
# flowdoc-server 不解码 Yjs，正文须由前端序列化后带上。
from agent.tools.feishu_sync.client import (
    list_targets as _feishu_list_targets,
    push_all as _feishu_push_all,
    get_overview as _feishu_get_overview,
)

_FEISHU_STATUS_CN = {"ok": "已同步", "syncing": "同步中", "error": "失败", "never": "未同步"}

TOOL_FEISHU_SYNC_LIST_TARGETS = {
    "type": "function",
    "function": {
        "name": "sync_list_targets",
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
        "name": "sync_push",
        "description": (
            "把某篇 FlowDoc 文档的**最新正文推送到它配置的全部飞书同步目标**（单向 FlowDoc → 飞书，"
            "增量优先、必要时全量覆盖）。正文由服务端从该文档导出为 Markdown 后推送，无需手动提供内容。"
            "该文档若尚未配置任何同步目标，会返回提示（先在 FlowDoc 前端「同步管理」里添加目标）。"
            "若某目标在飞书端于上次同步后被改过，会返回 feishu_drift 并拒绝覆盖以防丢失飞书侧改动；"
            "用户确认要覆盖时传 force=true 强制推送。返回每个目标的成功/失败情况。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_id": {
                    "type": "string",
                    "description": "要推送的 FlowDoc 文档 id。",
                },
                "force": {
                    "type": "boolean",
                    "description": "强制覆盖飞书端改动。默认 false：遇到 feishu_drift（飞书端被改过）会拒绝以防丢失。"
                    "仅在用户明确确认要用 FlowDoc 正文覆盖飞书端改动时置 true。",
                    "default": False,
                },
            },
            "required": ["doc_id"],
        },
    },
}

TOOL_FEISHU_SYNC_OVERVIEW: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "sync_overview",
        "description": (
            "查看**同步概览**：列出所有配置了飞书同步目标的 FlowDoc 文档，每篇含标题、同步目标数量、"
            "聚合状态、最近同步时间。用于全局盘点哪些文档设了同步、整体状态如何。无参数。"
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


async def sync_list_targets_handler(
    *, args: Dict[str, Any], base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    doc_id = str((args or {}).get("doc_id") or "").strip()
    if not doc_id:
        return {"success": False, "error": "doc_id 不能为空"}
    targets = await _feishu_list_targets(base_url, auth_header, doc_id)
    simplified: List[Dict[str, Any]] = [
        {
            "target_id": t.get("target_id"),
            "feishu_url": t.get("external_url"),
            "account": t.get("credential_label") or t.get("credential_feishu_name"),
            "status": _FEISHU_STATUS_CN.get(str(t.get("last_status") or ""), t.get("last_status")),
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


async def sync_push_handler(
    *, args: Dict[str, Any], base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    doc_id = str((args or {}).get("doc_id") or "").strip()
    if not doc_id:
        return {"success": False, "error": "doc_id 不能为空"}

    # 先确认有目标，避免白爬一次正文
    targets = await _feishu_list_targets(base_url, auth_header, doc_id)
    if not targets:
        return {
            "success": False,
            "error": "该文档还没有配置任何飞书同步目标，请先在 FlowDoc「同步管理」里添加。",
        }

    # 正文：与 doc_read 同源，爬前端 export 页导出 Markdown（flowdoc-server 不解码 Yjs）
    exported = await crawl_export_doc(base_url or "", doc_id, _extract_access_token(auth_header or ""))
    if not exported.get("success"):
        return {
            "success": False,
            "error": "导出文档正文失败：" + str(exported.get("error") or "unknown"),
        }
    markdown = exported.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return {"success": False, "error": "文档正文为空，已跳过（避免用空内容覆盖飞书文档）。"}

    force = bool((args or {}).get("force") or False)
    result = await _feishu_push_all(base_url, auth_header, doc_id, content=markdown, title="", force=force)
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


async def sync_overview_handler(
    *, args: Dict[str, Any], base_url: Optional[str] = None, auth_header: Optional[str] = None, **_ignored: Any
) -> Dict[str, Any]:
    docs = await _feishu_get_overview(base_url, auth_header)
    simplified: List[Dict[str, Any]] = [
        {
            "doc_id": d.get("flowdoc_doc_id"),
            "title": d.get("title"),
            "target_count": d.get("target_count"),
            "status": _FEISHU_STATUS_CN.get(str(d.get("status") or ""), d.get("status")),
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


_FEISHU_HANDLERS = {
    "sync_list_targets": sync_list_targets_handler,
    "sync_push": sync_push_handler,
    "sync_overview": sync_overview_handler,
}


async def execute_sync_tool(function_name: str, args: Dict[str, Any], *, base_url: Optional[str] = None, auth_header: Optional[str] = None) -> Dict[str, Any]:
    """分发一次 ``sync_*`` 工具调用（工具函数名不变，故分发仍按 function_name）。
    client 抛出的 ValueError（含 ApiError）转成 {"success": False, "error": ...}。"""
    handler = _FEISHU_HANDLERS.get(function_name)
    if handler is None:
        return {"success": False, "error": f"unknown feishu_sync tool: {function_name}"}
    if not isinstance(args, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 公开导出的工具分发入口，运行时类型不受静态声明保证
        args = {}
    try:
        return await handler(args=args, base_url=base_url, auth_header=auth_header)
    except (ValueError, LookupError) as e:
        return {"success": False, "error": str(e)}
