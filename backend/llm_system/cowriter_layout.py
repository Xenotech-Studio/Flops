"""
会话 CoWriter 布局：FlowDoc 读/写类工具成功后写入会话 meta（Redis），
并通过 chat SSE 推送 cowriter_layout 事件（事件本身不入库）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

FLOWDOC_COWRITER_TOOLS = frozenset(
    {
        "doc_create_from_md",
        "doc_read",
        "doc_transcription_read",
        "doc_write_as_md",
        "doc_edit_as_md",
        "doc_patch_as_md",
        "doc_paper_get_sections",
        "doc_paper_read",
        "doc_paper_bake_html",
        "doc_paper_import_from_pdf_url",
        "doc_create_subdoc",
        "doc_paper_create_note_subdoc",
        "doc_paper_create_exp_subdoc",
    }
)

# FlowTask 任务读写工具 → 驱动 CoPlanner 打开对应项目（对标 FLOWDOC_COWRITER_TOOLS 之于 cowriter）。
FLOWTASK_COPLANNER_TOOLS = frozenset(
    {
        "create_task",
        "update_task",
        "delete_task",
    }
)


def _tool_result_ok(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("error"):
        return False
    if result.get("success") is True:
        return True
    if result.get("ok") is True:
        return True
    return False


def _doc_id_from_args(parsed_args: Dict[str, Any]) -> str:
    return str(parsed_args.get("doc_id") or parsed_args.get("docId") or "").strip()


def _indices_from_affected_blocks(blocks: Any) -> List[int]:
    if not isinstance(blocks, list):
        return []
    out: List[int] = []
    for b in blocks:
        if not isinstance(b, dict) or "top_level_index" not in b:
            continue
        try:
            n = int(b["top_level_index"])
            if n >= 0:
                out.append(n)
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def _merge_doc_ids(prev_ids: List[str], doc_id: str) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for x in prev_ids:
        s = str(x).strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    if doc_id and doc_id not in seen:
        out.append(doc_id)
    return out


def _focus_from_edit(parsed_args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    old_s = parsed_args.get("old_string")
    if old_s is None:
        old_s = parsed_args.get("oldText")
    # 锚点模式下 parsed_args 没有 old_string；handler 会在 result.matched_old_string 里回带解析后的整段
    if old_s is None or str(old_s) == "":
        old_s = result.get("matched_old_string")
    new_s = parsed_args.get("new_string")
    if new_s is None:
        new_s = parsed_args.get("newText")
    old_s = "" if old_s is None else str(old_s)
    new_s = "" if new_s is None else str(new_s)
    ab = result.get("affected_block_ids")
    ids: List[str] = []
    if isinstance(ab, list):
        ids = [str(x).strip() for x in ab if str(x).strip()]
    idxs = _indices_from_affected_blocks(result.get("affected_blocks"))
    if not old_s and not new_s and not ids and not idxs:
        return None
    foc: Dict[str, Any] = {}
    if old_s:
        foc["anchor_old_string"] = old_s
    if new_s:
        foc["anchor_new_string"] = new_s
    if ids:
        foc["affected_block_ids"] = ids
    if idxs:
        foc["affected_top_level_indices"] = idxs
    return foc if foc else None


def _focus_from_patch(parsed_args: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    edits = parsed_args.get("edits")
    old_s, new_s = "", ""
    if isinstance(edits, list) and edits:
        e0 = edits[0]
        if isinstance(e0, dict):
            o = e0.get("old_string")
            if o is None:
                o = e0.get("oldText")
            ns = e0.get("new_string")
            if ns is None:
                ns = e0.get("newText")
            old_s = "" if o is None else str(o)
            new_s = "" if ns is None else str(ns)
    # 锚点模式第一项的 args.old_string 为空，从 change_digests[0] 回带的整段补上
    if not old_s:
        digests = result.get("change_digests")
        if isinstance(digests, list) and digests and isinstance(digests[0], dict):
            mo = digests[0].get("matched_old_string")
            if mo:
                old_s = str(mo)
    ab = result.get("affected_block_ids")
    ids: List[str] = []
    if isinstance(ab, list):
        ids = [str(x).strip() for x in ab if str(x).strip()]
    idxs = _indices_from_affected_blocks(result.get("affected_blocks"))
    if not old_s and not new_s and not ids and not idxs:
        return None
    foc: Dict[str, Any] = {}
    if old_s:
        foc["anchor_old_string"] = old_s
    if new_s:
        foc["anchor_new_string"] = new_s
    if ids:
        foc["affected_block_ids"] = ids
    if idxs:
        foc["affected_top_level_indices"] = idxs
    return foc if foc else None


_LAYOUT_MODES = ("cowriter", "coplanner", "cocoder")


def bucketize_cowriter_layout(prev: Any) -> Dict[str, Any]:
    """把 cowriter_layout 归一成 per-mode 分桶结构（幂等）。

    - 旧单槽格式（带 ``layout_mode`` 字段）：按 layout_mode 迁到对应 mode key；
      layout_mode=default/未知则整槽视作已退出（空分桶）。
    - 已是分桶（或缺省）：仅保留已知 mode 子桶 + active_mode，浅拷贝。

    结构：``{"active_mode": "cowriter"|"coplanner"|"cocoder"|"default",
             "cowriter": {...}, "coplanner": {...}, "cocoder": {...}}``（各 mode 子桶可缺省）。
    """
    if not isinstance(prev, dict):
        return {"active_mode": "default"}
    # 旧单槽：带 layout_mode
    if "layout_mode" in prev:
        mode = str(prev.get("layout_mode") or "").strip().lower()
        if mode in _LAYOUT_MODES:
            slot = {k: v for k, v in prev.items() if k != "layout_mode"}
            return {"active_mode": mode, mode: slot}
        return {"active_mode": "default"}
    # 已分桶
    out: Dict[str, Any] = {}
    am = str(prev.get("active_mode") or "").strip().lower()
    out["active_mode"] = am if am in _LAYOUT_MODES else "default"
    for m in _LAYOUT_MODES:
        v = prev.get(m)
        if isinstance(v, dict):
            out[m] = v
    return out


def apply_cowriter_layout_after_flowdoc_tool(
    conversation: Dict[str, Any],
    conversation_id: str,
    tool_name: str,
    parsed_args: Dict[str, Any],
    result: Any,
) -> Optional[Dict[str, Any]]:
    """
    若本次工具应驱动 CoWriter，则更新 conversation 的 cowriter_layout / cowriter_layout_seq，
    并返回可经 SSE 下发的 dict（含 type=cowriter_layout）；否则返回 None。
    """
    if tool_name not in FLOWDOC_COWRITER_TOOLS:
        return None
    if not _tool_result_ok(result):
        return None
    if not isinstance(parsed_args, dict):
        parsed_args = {}
    if not isinstance(result, dict):
        result = {}
    if tool_name in (
        "doc_paper_import_from_pdf_url",
        "doc_create_from_md",
        "doc_create_subdoc",
        "doc_paper_create_note_subdoc",
        "doc_paper_create_exp_subdoc",
    ):
        doc_id = str(result.get("doc_id") or result.get("subdoc_id") or result.get("item_id") or "").strip()
    else:
        doc_id = _doc_id_from_args(parsed_args)
    if not doc_id:
        return None

    # 分桶结构：工具驱动只写 cowriter 子桶，保留 coplanner/cocoder 等其它 mode 的数据。
    bucket = bucketize_cowriter_layout(conversation.get("cowriter_layout"))
    prev_ids: List[str] = []
    prev_cw = bucket.get("cowriter")
    if isinstance(prev_cw, dict):
        raw = prev_cw.get("doc_ids")
        if isinstance(raw, list):
            prev_ids = [str(x).strip() for x in raw if str(x).strip()]

    new_ids = _merge_doc_ids(prev_ids, doc_id)
    focus: Optional[Dict[str, Any]] = None
    if tool_name == "doc_edit_as_md":
        focus = _focus_from_edit(parsed_args, result)
    elif tool_name == "doc_patch_as_md":
        focus = _focus_from_patch(parsed_args, result)

    seq = int(conversation.get("cowriter_layout_seq") or 0) + 1
    conversation["cowriter_layout_seq"] = seq
    slot: Dict[str, Any] = {
        "doc_ids": new_ids,
        "active_doc_id": doc_id,
    }
    if focus:
        slot["focus"] = focus
    bucket["cowriter"] = slot
    bucket["active_mode"] = "cowriter"
    conversation["cowriter_layout"] = bucket

    # SSE 事件仍走单模式 delta 形态（带 layout_mode）：前端 SSE 分支不变，只处理 cowriter 一档。
    return {
        "type": "cowriter_layout",
        "conversation_id": conversation_id,
        "seq": seq,
        "layout": {"layout_mode": "cowriter", **slot},
    }


def apply_coplanner_layout_after_flowtask_tool(
    conversation: Dict[str, Any],
    conversation_id: str,
    tool_name: str,
    parsed_args: Dict[str, Any],
    result: Any,
) -> Optional[Dict[str, Any]]:
    """
    若本次工具应驱动 CoPlanner，则更新 conversation 的 cowriter_layout / cowriter_layout_seq
    的 coplanner 子桶，并返回可经 SSE 下发的 dict（含 type=cowriter_layout, layout_mode=coplanner）；
    否则返回 None。与 apply_cowriter_layout_after_flowdoc_tool 共用同一套会话 meta（分桶结构），
    只写 coplanner 子桶、保留 cowriter/cocoder 等其它 mode 的数据。
    """
    if tool_name not in FLOWTASK_COPLANNER_TOOLS:
        return None
    if not _tool_result_ok(result):
        return None
    if not isinstance(parsed_args, dict):
        parsed_args = {}
    if not isinstance(result, dict):
        result = {}
    # project_id：create_task 的 args 带 project_id；update/delete 的 args 只带 task_id，
    # 但三种工具的成功 result 都回带了 project_id → 统一优先取 result，回退 args。
    project_id = str(result.get("project_id") or parsed_args.get("project_id") or "").strip()
    if not project_id:
        return None

    # 分桶结构：工具驱动只写 coplanner 子桶。coplanner 是多项目布局（project_ids 数组 +
    # active_project_id），对标 cowriter 的 doc_ids / active_doc_id。
    bucket = bucketize_cowriter_layout(conversation.get("cowriter_layout"))
    prev_ids: List[str] = []
    prev_cp = bucket.get("coplanner")
    if isinstance(prev_cp, dict):
        raw = prev_cp.get("project_ids")
        if isinstance(raw, list):
            prev_ids = [str(x).strip() for x in raw if str(x).strip()]

    new_ids = _merge_doc_ids(prev_ids, project_id)  # 通用「去重列表 + 追加 id」，对 project_id 同样适用

    seq = int(conversation.get("cowriter_layout_seq") or 0) + 1
    conversation["cowriter_layout_seq"] = seq
    slot: Dict[str, Any] = {
        "project_ids": new_ids,
        "active_project_id": project_id,
    }
    bucket["coplanner"] = slot
    bucket["active_mode"] = "coplanner"
    conversation["cowriter_layout"] = bucket

    # SSE 单模式 delta（带 layout_mode=coplanner）：前端 applyCowriterLayoutFromServerPayload
    # 的 coplanner 分支读 project_ids / active_project_id，无需改前端。
    return {
        "type": "cowriter_layout",
        "conversation_id": conversation_id,
        "seq": seq,
        "layout": {"layout_mode": "coplanner", **slot},
    }
