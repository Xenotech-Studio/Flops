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
        # 写类：改动任务本身 → 开 CoPlanner 展示所在项目
        "create_task",
        "update_task",
        "delete_task",
        # 跨项目移动：改动树结构 → 聚焦目标项目
        "move_task_to_project",
        # 读类：查看任务树/列表本就是规划动作 → 顺势打开 CoPlanner
        "show_task_tree_in_project",
        "get_tasks",
        # 注：list_flowtask_projects 只是导航取 project_id，不开 CoPlanner。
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


def _coplanner_projects_from_tool(
    tool_name: str,
    parsed_args: Dict[str, Any],
    result: Dict[str, Any],
) -> tuple:
    """
    从一次 flowtask 工具调用推断 CoPlanner 应涉及的项目。
    返回 ``(add_ids, active_project_id)``：
      - ``add_ids``：本次要并入 project_ids 的项目 id 列表（去重由上层负责）。
      - ``active_project_id``：明确要聚焦的项目；``""`` 表示不强扭焦点（由上层沿用旧值）。

    各工具口径：
      - get_tasks：跨项目平铺列表，无单一 project_id；从 result.tasks 收集去重项目，
        active 留空（读操作不抢占用户当前焦点，除非此前从未聚焦过）。
      - move_task_to_project：聚焦目标项目（result/args 的 target_project_id）。
      - create/update/delete_task、show_task_tree_in_project：单项目；成功 result 均回带
        project_id，create_task 的 args 也带 → 优先 result 回退 args。
    """
    if tool_name == "get_tasks":
        ids: List[str] = []
        seen: Set[str] = set()
        tasks = result.get("tasks")
        if isinstance(tasks, list):
            for t in tasks:
                if not isinstance(t, dict):
                    continue
                pid = str(t.get("project_id") or "").strip()
                if pid and pid not in seen:
                    seen.add(pid)
                    ids.append(pid)
        return ids, ""

    if tool_name == "move_task_to_project":
        pid = str(
            result.get("target_project_id")
            or parsed_args.get("target_project_id")
            or ""
        ).strip()
        return ([pid] if pid else []), pid

    pid = str(result.get("project_id") or parsed_args.get("project_id") or "").strip()
    return ([pid] if pid else []), pid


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

    # 每个工具口径不同地给出「涉及哪些项目」+「聚焦哪个」：
    add_ids, active_project_id = _coplanner_projects_from_tool(
        tool_name, parsed_args, result
    )

    # 分桶结构：工具驱动只写 coplanner 子桶。coplanner 是多项目布局（project_ids 数组 +
    # active_project_id），对标 cowriter 的 doc_ids / active_doc_id。
    bucket = bucketize_cowriter_layout(conversation.get("cowriter_layout"))
    prev_ids: List[str] = []
    prev_active = ""
    prev_cp = bucket.get("coplanner")
    if isinstance(prev_cp, dict):
        raw = prev_cp.get("project_ids")
        if isinstance(raw, list):
            prev_ids = [str(x).strip() for x in raw if str(x).strip()]
        prev_active = str(prev_cp.get("active_project_id") or "").strip()

    # 「去重列表 + 追加 id」，对 project_id 同样适用；逐个并入本次涉及的项目。
    new_ids = list(prev_ids)
    for pid in add_ids:
        new_ids = _merge_doc_ids(new_ids, pid)

    # active 解析：读类 get_tasks 不强扭焦点——沿用旧 active（若仍在列表内），否则取首个；
    # 写/移动/看树类给了明确 active，则并入列表并聚焦它。
    if not active_project_id:
        active_project_id = prev_active if prev_active in new_ids else ""
        if not active_project_id and new_ids:
            active_project_id = new_ids[0]
    elif active_project_id not in new_ids:
        new_ids = _merge_doc_ids(new_ids, active_project_id)

    # 无任何可展示项目（如 get_tasks 空结果且此前也没开过）→ 不开。
    if not new_ids and not active_project_id:
        return None

    seq = int(conversation.get("cowriter_layout_seq") or 0) + 1
    conversation["cowriter_layout_seq"] = seq
    slot: Dict[str, Any] = {
        "project_ids": new_ids,
        "active_project_id": active_project_id,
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
