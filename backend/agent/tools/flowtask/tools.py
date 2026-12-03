"""
FlowTask 工具实现
"""
import re
import unicodedata
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Optional, List, Dict, Set, Tuple, cast
from urllib.parse import urlparse, unquote
import logging

from agent.tools.flowtask.placement import plan_task_placement
from agent.tools.flowtask.client import (
    get_tasks_from_flowtask,
    get_projects_from_flowtask,
    get_task_by_id_from_flowtask,
    add_task_in_flowtask,
    update_task_in_flowtask,
    delete_task_in_flowtask,
    move_task_to_project_in_flowtask,
    allocate_task_ids_from_flowtask,
)
from agent.tools.flowtask.helpers import _fetch_user_flowtask_project_id_set  # pyright: ignore[reportPrivateUsage] —— 跨模块共用的内部 helper，签名维护在 helpers/flowtask_helpers.py（本次改动范围外）
from agent.tools.output_truncate import truncate_tool_output
from infra import redis_clients
from infra.flow_upload import copy_object_to_cos_url, DEFAULT_BUCKET  # pyright: ignore[reportUnknownVariableType] —— copy_object_to_cos_url 返回裸 dict（外部子模块签名，调用处已 cast）
from infra.time_policy import (
    DEFAULT_USER_TIME_ZONE,
    LEGACY_NAIVE_TIME_ZONE,
    get_user_time_zone,
    parse_instant,
    utc_iso,
    user_local_date,
    zone_for,
)

logger = logging.getLogger(__name__)


def _sanitize_one_line(text: str, max_len: int = 100) -> str:
    if not text:
        return ""
    s = " ".join(str(text).split())
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


# get_tasks 批量返回时对 note/description 的宽松兜底上限（字符）：防止单条任务的超长归档式
# note（实测最长 5550 字符）独占 truncate_tool_output 的 12000 字符预览、把同批其它任务全挤出去。
# 500 字符足够看出任务大概内容；比这更精细的「简介/详情分层」展示改造本轮不做。
_TASK_TEXT_FIELD_SOFT_CAP = 500


def _cap_task_text_field(task: Dict[str, Any], field: str) -> None:
    """原地截断 task[field]（note/description）；超限则截断并附「完整内容用 get_task_detail 查」提示。"""
    v = task.get(field)
    if not isinstance(v, str) or len(v) <= _TASK_TEXT_FIELD_SOFT_CAP:
        return
    task[field] = v[:_TASK_TEXT_FIELD_SOFT_CAP] + f"…（完整 {field} {len(v)} 字，用 get_task_detail 查该任务）"


def _display_task_id_for_tree(tid: object, *, full: bool) -> str:
    """树状输出中的任务 id：默认 8 位十六进制缩写（与 UUID 首段一致），full 时输出完整 UUID。"""
    if tid is None or tid == "":
        return "?"
    s = str(tid).strip()
    if full:
        return s
    try:
        return uuid.UUID(s).hex[:8]
    except ValueError:
        return s[:8] if len(s) > 8 else s


# show_task_tree_in_project：可选附加字段（多选）。
# 多数键与 FlowTask 任务 JSON 一致；doing / acceptance_status 为展示规则字段（见 _task_tree_optional_segment）。
TASK_TREE_EXTRA_FIELD_LABELS: Dict[str, str] = {
    "startdatetime": "开始",
    "enddatetime": "截止",
    "lastediteddatetime": "编辑于",
    "createddatetime": "创建于",
    "completed_time": "完成于",
    "priority": "优先级",
    "note": "备注",
    "type": "类型",
    "doing": "进行中",
    "acceptance_status": "验收",
    "creator": "创建者",
    "users": "负责人",
}

TASK_TREE_EXTRA_FIELD_KEYS = frozenset(TASK_TREE_EXTRA_FIELD_LABELS.keys())

# 旧参数 done_quality 映射为 acceptance_status（不再输出原始枚举）
_INCLUDE_TASK_FIELD_ALIASES: Dict[str, str] = {"done_quality": "acceptance_status"}


def normalize_include_task_fields(raw: object) -> List[str]:
    """将模型传入的 include_task_fields 规范为去重后的合法字段列表（保持首次出现顺序）。"""
    if raw is None:
        return []
    seq: List[object]
    if isinstance(raw, list):
        seq = cast(List[object], raw)
    else:
        seq = [raw]
    out: List[str] = []
    for x in seq:
        k = str(x).strip()
        k = _INCLUDE_TASK_FIELD_ALIASES.get(k, k)
        if k in TASK_TREE_EXTRA_FIELD_KEYS and k not in out:
            out.append(k)
    return out


def _compact_datetime_display(raw: object) -> str:
    """Render the server-provided viewer-local ISO value without retiming it.

    FlowTask's read API already resolves a task for the requesting identity.
    Re-applying a fixed Beijing offset here used to make a Los Angeles user's
    tool output disagree with their calendar.  Keep any explicit offset so the
    displayed wall time remains auditable; legacy offset-less strings are only
    a compatibility fallback and are not interpreted through host TZ.
    """
    if raw is None:
        return "—"
    s = str(raw).strip()
    if not s:
        return "—"
    try:
        norm = s[:-1] + "+00:00" if s and s[-1] in ("Z", "z") else s
        parsed = datetime.fromisoformat(norm)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=zone_for(LEGACY_NAIVE_TIME_ZONE))
        s = parsed.isoformat(timespec="seconds")
    except (ValueError, IndexError):
        # Keep unparseable historic text visible rather than inventing a zone.
        pass
    s = s.replace("T", " ", 1)
    return s


def _format_one_task_tree_field(task: Dict[str, Any], field: str) -> str:
    v = task.get(field)
    if field in (
        "startdatetime",
        "enddatetime",
        "lastediteddatetime",
        "createddatetime",
        "completed_time",
    ):
        return _compact_datetime_display(v)
    if field == "note":
        t = _sanitize_one_line(str(v or ""), max_len=56)
        return t if t else "—"
    if field == "users":
        if isinstance(v, list):
            v_list = cast(List[Any], v)
            if len(v_list) > 0:
                return ",".join(str(x) for x in v_list[:8])
        return "—"
    if field == "type":
        t = str(v or "").strip()
        return t if t else "—"
    if field == "priority":
        t = str(v or "").strip()
        return t if t else "—"
    if field == "creator":
        t = str(v or "").strip()
        return t if t else "—"
    return "—"


def _task_tree_optional_segment(task: Dict[str, Any], field: str) -> Optional[str]:
    """
    生成「标签:值」；若该列不应出现则返回 None（不占位）。
    """
    if field == "doing":
        if not bool(task.get("doing")):
            return None
        lb = TASK_TREE_EXTRA_FIELD_LABELS["doing"]
        return f"{lb}:是"

    if field == "acceptance_status":
        # 与侧栏 done_quality 一致：reviewing=待验收、done=完全完成、wasted=浪费。
        # 树前缀已有「已完成」，故仅在有额外信息时展示（待验收、浪费或未知值）。
        if not bool(task.get("done")):
            return None
        q = str(task.get("done_quality") or "reviewing").strip()
        lb = TASK_TREE_EXTRA_FIELD_LABELS["acceptance_status"]
        if q == "done":
            return None
        if q == "reviewing":
            return f"{lb}:待验收"
        if q == "wasted":
            return f"{lb}:浪费"
        return f"{lb}:{q}"

    label = TASK_TREE_EXTRA_FIELD_LABELS.get(field, field)
    val = _format_one_task_tree_field(task, field)
    return f"{label}:{val}"


def _task_tree_extra_suffix(task: Dict[str, Any], include_fields: List[str]) -> str:
    if not include_fields:
        return ""
    parts: List[str] = []
    for f in include_fields:
        seg = _task_tree_optional_segment(task, f)
        if seg:
            parts.append(seg)
    return " | " + " | ".join(parts) if parts else ""


def _task_tree_label(
    task: Dict[str, Any],
    *,
    short_task_ids: bool = True,
    include_fields: Optional[List[str]] = None,
) -> str:
    tid_disp = _display_task_id_for_tree(task.get("id"), full=not short_task_ids)
    title = _sanitize_one_line(task.get("title") or "(无标题)")
    badges: List[str] = []
    if task.get("type") == "milestone":
        badges.append("里程碑")
    if task.get("done"):
        badges.append("已完成")
    badge_s = f"[{' '.join(badges)}] " if badges else ""
    extra = _task_tree_extra_suffix(task, include_fields or [])
    return f"{badge_s}{title} ({tid_disp}){extra}"


def _normalize_task_id(value: object) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _min_str_unicode(ids: List[str]) -> str:
    """
    与 FlowTask taskUtils.minStr 一致：NFC 后按不区分大小写的码点序取最小。
    """
    if not ids:
        raise ValueError("ids must be non-empty")

    def sort_key(s: str) -> Tuple[int, ...]:
        t = unicodedata.normalize("NFC", s).casefold()
        return tuple(ord(ch) for ch in t)

    return min(ids, key=sort_key)


def _child_to_parents_map(by_id: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = defaultdict(list)
    for t in by_id.values():
        pid = str(t.get("id"))
        for cid in cast(List[Any], t.get("childrenId") or []):
            cs = str(cid)
            if cs in by_id:
                out[cs].append(pid)
    return out


def _resolve_primary_parent(
    task_id: str,
    task: Dict[str, Any],
    child_to_parents: Dict[str, List[str]],
    by_id: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    """
    与 FlowTask convertTasksToGraph 中主父选择一致：
    - 若 primaryParentId 在「从 childrenId 反推的 parents」中，用 primaryParentId；
    - 否则若有多父，用 minStr(parents)；
    - 若无父边但 primaryParentId 指向本项目内节点，宽松视为该父（修复仅一端维护的数据）。
    """
    raw_parents = child_to_parents.get(task_id, [])
    if len(raw_parents) == 1 and raw_parents[0] in by_id:
        return raw_parents[0]
    parents_in_project = list(dict.fromkeys(p for p in raw_parents if p in by_id))
    if len(parents_in_project) == 1:
        return parents_in_project[0]
    explicit = _normalize_task_id(task.get("primaryParentId"))

    if explicit and explicit in parents_in_project:
        return explicit
    if parents_in_project:
        return _min_str_unicode(parents_in_project)
    if explicit and explicit in by_id:
        return explicit
    return None


def _break_primary_parent_cycles(primary: Dict[str, Optional[str]], all_ids: Set[str]) -> None:
    """主父链成环时，将环上节点的主父清空，避免无法定根（O(N) 线性遍历，与逐节点回溯等价）。"""
    done: Set[str] = set()
    for start in all_ids:
        if start in done:
            continue
        path: List[str] = []
        pos: Dict[str, int] = {}
        cur: Optional[str] = start
        while cur is not None and cur in all_ids and cur not in done:
            idx = pos.get(cur)
            if idx is not None:
                for nid in path[idx:]:
                    primary[nid] = None
                break
            pos[cur] = len(path)
            path.append(cur)
            cur = primary.get(cur)
        done.update(path)


def _task_type_milestone_like(task: Dict[str, Any]) -> bool:
    """与 FlowTask edgeStateUtils.taskTypeMilestoneLike 一致（可折叠节点类型）。"""
    t = str(task.get("type") or "").strip()
    return t in (
        "milestone",
        "chore_area",
        "periodic_group",
        "periodic_area",
    )


# Chore 区 / 周期性任务组子边的默认几何锚点，与 flowtask-core
# edgeStateUtils.DEFAULT_CHORE_OFFSET 保持一致。
_DEFAULT_CHORE_OFFSET = {"x": 75, "y": 108}


def _task_type_is_chore_like_region(task: Dict[str, Any]) -> bool:
    """与 flowtask-core edgeStateUtils.taskTypeIsChoreLikeRegion 一致：
    chore_area / periodic_group（含 legacy periodic_area）。这些父节点的子边**必须**为
    chore，否则前端 sanitizeChoreRelationsInTasks 会判定非法并断开、连带清空子任务的
    primaryParentId——即写工具挂父后网页仍显示为游离节点的根因。"""
    t = str(task.get("type") or "").strip()
    return t in ("chore_area", "periodic_group", "periodic_area")


def _chore_children_edge_state_with(parent: Dict[str, Any], child_id: str, replaced_child_id: Optional[str] = None) -> Dict[str, Any]:
    """为「新挂到 chore 区 / 周期组父下的子任务」构造父任务完整的 childrenEdgeState：
    在保留既有条目的基础上补上 child_id 的 chore 标记，形状与 flowtask-core
    edgeStateUtils.buildChoreEdgeStatePayload 对齐（type=chore + order + offset）。
    追加时 order 取现有 chore 子边最大值 +1；中插继承被替换成员的 order/offset 并移除旧条目。
    上游 update_tasks 会按 childrenId 对 childrenEdgeState 做一次裁剪，故须与 childrenId 同次提交。"""
    es: Dict[str, Any] = dict(parent.get("childrenEdgeState") or {})
    orders: List[float] = []
    sample_offset: Optional[Dict[str, Any]] = None
    for v in es.values():
        if not isinstance(v, dict):
            continue
        v_dict = cast(Dict[str, Any], v)
        if v_dict.get("type") != "chore":
            continue
        o = v_dict.get("order")
        if isinstance(o, (int, float)):
            orders.append(o)
        off = v_dict.get("offset")
        if sample_offset is None and isinstance(off, dict):
            off_dict = cast(Dict[str, Any], off)
            if isinstance(off_dict.get("x"), (int, float)) and isinstance(off_dict.get("y"), (int, float)):
                sample_offset = {"x": off_dict["x"], "y": off_dict["y"]}
    # Read the replaced payload before removing it; append keeps max+1.
    inherited = es.pop(replaced_child_id, None) if replaced_child_id else None
    inherited_payload = cast(Dict[str, Any], inherited) if isinstance(inherited, dict) else {}
    next_order = (max(orders) + 1) if orders else 0
    if replaced_child_id:
        inherited_order = inherited_payload.get("order")
        next_order = inherited_order if isinstance(inherited_order, (int, float)) else 1e9
        inherited_offset = inherited_payload.get("offset")
        if isinstance(inherited_offset, dict):
            sample_offset = cast(Dict[str, Any], inherited_offset)
    es[child_id] = {
        "type": "chore",
        "order": next_order,
        "offset": sample_offset or dict(_DEFAULT_CHORE_OFFSET),
    }
    return es


def _descendants_set_via_children_id(root_id: str, by_id: Dict[str, Dict[str, Any]]) -> Set[str]:
    """
    从 root 沿各任务 childrenId 向下遍历，收集可达子节点 id（不含 root）。
    与 FlowChart getDescendantIds（按节点 children 边）一致。
    """
    root = by_id.get(root_id)
    if not root:
        return set()
    result: Set[str] = set()
    stack: List[str] = []
    for c in cast(List[Any], root.get("childrenId") or []):
        sc = str(c)
        if sc in by_id:
            stack.append(sc)
    while stack:
        cid = stack.pop()
        if cid in result:
            continue
        result.add(cid)
        child = by_id.get(cid)
        if not child:
            continue
        for c2 in cast(List[Any], child.get("childrenId") or []):
            s2 = str(c2)
            if s2 in by_id and s2 not in result:
                stack.append(s2)
    return result


def _hidden_ids_for_collapsed_milestones(by_id: Dict[str, Dict[str, Any]]) -> Set[str]:
    """所有「可折叠且已折叠」的里程碑类节点，其 childrenId 子图内节点均不在树中展开（与 Web 一致）。
    多源共享 DFS（O(N + E)），与逐个折叠里程碑求 _descendants_set_via_children_id 并集完全等价。"""
    hidden: Set[str] = set()
    stack: List[str] = []
    for t in by_id.values():
        if not _milestone_collapsed_fold(t):
            continue
        for c in cast(List[Any], t.get("childrenId") or []):
            sc = str(c)
            if sc in by_id and sc not in hidden:
                hidden.add(sc)
                stack.append(sc)
    while stack:
        cid = stack.pop()
        child = by_id.get(cid)
        if not child:
            continue
        for c2 in cast(List[Any], child.get("childrenId") or []):
            s2 = str(c2)
            if s2 in by_id and s2 not in hidden:
                hidden.add(s2)
                stack.append(s2)
    return hidden


def _milestone_collapsed_fold(task: Dict[str, Any]) -> bool:
    return (
        _task_type_milestone_like(task)
        and bool(task.get("collapsible"))
        and bool(task.get("collapsed"))
    )


def _sort_children_like_flowchart(
    parent_id: str,
    children: List[Dict[str, Any]],
    by_id: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """子节点顺序优先沿用父任务 childrenId 中的出现顺序。"""
    parent = by_id.get(parent_id)
    order: Dict[str, int] = {}
    if parent:
        for i, cid in enumerate(cast(List[Any], parent.get("childrenId") or [])):
            cs = str(cid)
            if cs not in order:
                order[cs] = i

    def key_fn(t: Dict[str, Any]) -> Tuple[int, str, str]:
        tid = str(t.get("id"))
        return (order.get(tid, 10**9), _sanitize_one_line(t.get("title") or ""), tid)

    return sorted(children, key=key_fn)


def _compute_prunable_finished_subtree_ids(
    by_id: Dict[str, Dict[str, Any]],
    children_of: Dict[str, List[Dict[str, Any]]],
) -> Set[str]:
    """
    自下而上判定「整棵子树都已结束、可整枝剪掉」的节点集合（后序遍历）：
    - 普通节点：自身 done 且全部子节点都可剪，才可剪；子树里只要有一个节点不满足，
      通往它的路径全部保留。
    - 容器类节点（chore_area / periodic_group / periodic_area，见
      _task_type_is_chore_like_region）：这类节点本身永远不会被标 done（没有「完成」语义），
      判定时不看自身 done，只看子节点是否都可剪——否则会因为 done 恒为 false 而永远保留，
      即便内容已全部完成。
    「结束」只看 done 字段，不看 acceptance_status（待验收也算已结束）——保守、可预测。
    """
    memo: Dict[str, bool] = {}

    def has_undone(tid: str) -> bool:
        if tid in memo:
            return memo[tid]
        memo[tid] = True  # 环路保护占位（正常不会命中：children_of 建自已去环的主父树）
        t = by_id[tid]
        self_undone = False if _task_type_is_chore_like_region(t) else not bool(t.get("done"))
        result = self_undone or any(
            has_undone(str(c.get("id"))) for c in children_of.get(tid, [])
        )
        memo[tid] = result
        return result

    for tid in by_id:
        has_undone(tid)
    return {tid for tid in by_id if not memo.get(tid, True)}


def build_task_tree_lines(
    tasks: List[Dict[str, Any]],
    root_caption: str,
    *,
    short_task_ids: bool = True,
    include_task_fields: Optional[List[str]] = None,
    hide_finished_subtrees: bool = False,
) -> Tuple[List[str], Dict[str, object]]:
    """
    按 FlowTask 主父（primaryParentId + childrenId 反推的 parents，与 minStr 规则）
    生成类似 Unix `tree` 的文本行；多父时只展开主父链，与画布层级一致。
    可折叠且已折叠的里程碑类节点：不展开子树，仅输出一行「共 N 条子内容已折叠」（与 Web 画布折叠一致）。
    include_task_fields：每项任务行末尾追加的额外字段（顺序与列表一致），见 TASK_TREE_EXTRA_FIELD_LABELS。
    hide_finished_subtrees：为 True 时剪掉「整棵子树都已结束」的分支（见
    _compute_prunable_finished_subtree_ids）；只要子树里还有未完成任务就保留该节点及通往它的路径，
    不是全局过滤已完成任务。剪掉的分支不留痕迹（不追加提示行）。
    """
    fields = list(include_task_fields or [])
    by_id: Dict[str, Dict[str, Any]] = {}
    for t in tasks:
        tid = t.get("id")
        if tid is not None:
            by_id[str(tid)] = t

    child_to_parents = _child_to_parents_map(by_id)

    primary: Dict[str, Optional[str]] = {}
    for tid, t in by_id.items():
        primary[tid] = _resolve_primary_parent(tid, t, child_to_parents, by_id)

    _break_primary_parent_cycles(primary, set(by_id.keys()))

    children_of: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for tid, t in by_id.items():
        p = primary.get(tid)
        if p is not None and p in by_id:
            children_of[p].append(t)

    for pid in list(children_of.keys()):
        children_of[pid] = _sort_children_like_flowchart(pid, children_of[pid], by_id)

    hidden_ids = _hidden_ids_for_collapsed_milestones(by_id)

    roots = [
        by_id[tid]
        for tid in by_id
        if primary.get(tid) is None and tid not in hidden_ids
    ]
    meta: Dict[str, object] = {
        "task_count": len(by_id),
        "root_count": len(roots),
        "cycle_or_multi_parent_fallback": False,
        "hidden_by_fold_count": len(hidden_ids),
        "id_display": "short_8_hex" if short_task_ids else "full_uuid",
        "include_task_fields": fields,
    }

    if not roots and by_id:
        meta["cycle_or_multi_parent_fallback"] = True
        roots = [t for t in by_id.values() if str(t.get("id")) not in hidden_ids]
        meta["root_count"] = len(roots)

    if hide_finished_subtrees:
        prunable_ids = _compute_prunable_finished_subtree_ids(by_id, children_of)
        if prunable_ids:
            for pid in list(children_of.keys()):
                children_of[pid] = [c for c in children_of[pid] if str(c.get("id")) not in prunable_ids]
            roots = [r for r in roots if str(r.get("id")) not in prunable_ids]
            meta["root_count"] = len(roots)
        meta["hide_finished_subtrees"] = True
        meta["pruned_finished_subtree_count"] = len(prunable_ids)
    else:
        meta["hide_finished_subtrees"] = False
        meta["pruned_finished_subtree_count"] = 0

    roots.sort(key=lambda x: (_sanitize_one_line(x.get("title") or ""), str(x.get("id"))))

    lines: List[str] = [root_caption]
    placed: Set[str] = set()

    def walk_children(parent_tasks: List[Dict[str, Any]], prefix: str) -> None:
        visible_parents = [t for t in parent_tasks if str(t.get("id")) not in hidden_ids]
        for i, task in enumerate(visible_parents):
            tid = str(task.get("id"))
            is_last = i == len(visible_parents) - 1
            branch = "└── " if is_last else "├── "
            next_prefix = prefix + ("    " if is_last else "│   ")

            if tid in placed:
                lines.append(
                    f"{prefix}{branch}↪ 已在树中: {_task_tree_label(task, short_task_ids=short_task_ids, include_fields=fields)}"
                )
                continue

            placed.add(tid)
            lines.append(
                f"{prefix}{branch}{_task_tree_label(task, short_task_ids=short_task_ids, include_fields=fields)}"
            )

            next_children = [
                c
                for c in children_of.get(tid, [])
                if str(c.get("id")) not in hidden_ids
            ]
            if not next_children:
                continue
            if _milestone_collapsed_fold(task):
                n_sub = len(_descendants_set_via_children_id(tid, by_id))
                fold_branch = "└── "
                lines.append(
                    f"{next_prefix}{fold_branch}… 共 {n_sub} 条子内容已折叠（与 FlowTask 画布折叠一致）"
                )
                continue
            walk_children(next_children, next_prefix)

    walk_children(roots, "")
    return lines, meta


async def list_flowtask_projects_handler(
    user_id: str,
    access_token: str,
    include_archived: bool = False,
):
    """列出当前用户在 FlowTask 中的项目。"""
    try:
        projects = await get_projects_from_flowtask(
            user_id, access_token, include_archived=include_archived
        )
        rows: List[Dict[str, Any]] = []
        for p in projects:
            pid = p.get("id", "")
            name = p.get("name") or p.get("title") or "(未命名)"
            archived = bool(p.get("archived"))
            rows.append(
                {
                    "id": pid,
                    "name": name,
                    "archived": archived,
                }
            )
        result: Dict[str, Any] = {
            "success": True,
            "count": len(rows),
            "projects": rows,
            "message": f"共 {len(rows)} 个项目",
        }
        return truncate_tool_output(result)
    except Exception as e:
        logger.error(f"列出项目失败: {e}")
        return {"success": False, "error": f"列出项目失败: {str(e)}"}


async def show_task_tree_in_project_handler(
    user_id: str,
    access_token: str,
    project_id: str,
    full_task_ids: bool = False,
    include_task_fields: Optional[List[str]] = None,
    hide_finished_subtrees: bool = False,
):
    """
    获取某项目下全部任务，并格式化为 tree 风格文本。
    full_task_ids 为 True 时在树中输出完整任务 UUID，否则默认仅 8 位十六进制缩写。
    include_task_fields：要在每行任务后附加展示的字段名列表（多选），合法键见 TASK_TREE_EXTRA_FIELD_LABELS。
    hide_finished_subtrees：为 True 时剪掉整棵已结束的子树（见 build_task_tree_lines），项目任务数
    大、输出被截断时可开启；默认 False 保持既有全量行为不变。
    """
    if not project_id or not str(project_id).strip():
        return {"success": False, "error": "project_id 不能为空"}

    project_id = str(project_id).strip()

    try:
        projects = await get_projects_from_flowtask(user_id, access_token)
        proj = next((p for p in projects if str(p.get("id")) == project_id), None)
        if not proj:
            projects = await get_projects_from_flowtask(
                user_id, access_token, include_archived=True
            )
            proj = next((p for p in projects if str(p.get("id")) == project_id), None)

        project_title = _sanitize_one_line(
            (proj.get("name") or proj.get("title") or project_id) if proj else project_id,
            max_len=120,
        )
        tasks = await get_tasks_from_flowtask(
            user_id, access_token, project_id=project_id
        )
        if not isinstance(tasks, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注保证返回 List[Dict[str, Any]]，但数据来自上游 FlowTaskServer HTTP JSON，防御性保留
            tasks = []

        # 旧版 FlowTaskServer 在同时传 project_id + user_id 时会错误并集用户所有项目；此处再筛一层保证树只属于本项目
        tasks = [
            t
            for t in tasks
            if isinstance(t, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上，上游 JSON 形状非静态可证
            and str(t.get("project_id") or "").strip() == project_id
        ]

        inc_fields = normalize_include_task_fields(include_task_fields)
        tree_lines, meta = build_task_tree_lines(
            tasks,
            project_title,
            short_task_ids=not full_task_ids,
            include_task_fields=inc_fields,
            hide_finished_subtrees=bool(hide_finished_subtrees),
        )
        tree_text = "\n".join(tree_lines)

        result = {
            "success": True,
            "project_id": project_id,
            "project_name": project_title,
            "tree": tree_text,
            "meta": meta,
            "message": f"项目「{project_title}」共 {meta['task_count']} 个任务，{meta['root_count']} 个根节点"
            + (
                "（检测到环或多父结构，已退化为扁平根列表展示）"
                if meta.get("cycle_or_multi_parent_fallback")
                else ""
            ),
        }
        return truncate_tool_output(result)
    except Exception as e:
        logger.error(f"生成任务树失败: {e}")
        return {"success": False, "error": f"生成任务树失败: {str(e)}"}


# ─────────────────────────────────────────────────────────────────────────────
# FlowTask 写工具（create / update / move / delete）
#
# 上游 FlowTaskServer 写接口零鉴权；这些 handler 直接调 client.py（不经 HTTP 路由），
# 所以路由层的安全闸门必须在此原样重做：
#   - owner 校验（_assert_user_owns_project，复用 _fetch_user_flowtask_project_id_set）
#   - add 强制 users=[user_id]、creator=user_id
#   - update 不带 project_id、不开放 users、creator 锁回原值
#   - delete / move 先反查 task 归属再放行
# ─────────────────────────────────────────────────────────────────────────────

# 区分「未传 → 不改」与「传 null → 清空」用的哨兵；update 工具的可空字段靠它判定。
_UNSET = object()

# create_task 仅向 AI 开放这两种 type，屏蔽 chore_area / periodic_group / delegation 等带特殊
# zone 配置的高级类型（AI 误建成本高）。
_CREATE_ALLOWED_TYPES = ("task", "milestone")



def _coerce_xy(rx: Any, ry: Any, default_x: float = 0.0, default_y: float = 0.0) -> Dict[str, float]:
    try:
        x = float(rx) if rx is not None else float(default_x)
    except (TypeError, ValueError):
        x = float(default_x)
    try:
        y = float(ry) if ry is not None else float(default_y)
    except (TypeError, ValueError):
        y = float(default_y)
    return {"x": x, "y": y}


async def _default_new_task_relpos(
    parent: Optional[Dict[str, Any]],
    insert_child: Optional[Dict[str, Any]],
    relpos_x: Optional[float],
    relpos_y: Optional[float],
    *,
    tasks: List[Dict[str, Any]],
    task: Dict[str, Any],
) -> Dict[str, Any]:
    """Only choose the new/moved node's position; all geometry lives in core."""
    if relpos_x is not None or relpos_y is not None:
        return {"relPos": _coerce_xy(relpos_x, relpos_y), "policy": "explicit"}
    if parent is None:
        # Root creation has no relative parent. Preserve existing explicit-root semantics.
        rel: Dict[str, Any] = (insert_child or {}).get("relPos") or {}
        return {"relPos": _coerce_xy(rel.get("x"), rel.get("y")), "policy": "root"}
    if _task_type_is_chore_like_region(parent) and insert_child is None:
        return {"relPos": {"x": 0.0, "y": 0.0}, "policy": "region-managed",
                "warning": "区域成员沿用区域排序及 recentLimit；持久 relPos 不是最终槽位。"}
    return await plan_task_placement(tasks, str(parent["id"]), task,
                                     preserve_child_id=str(insert_child["id"]) if insert_child else None)


class _FlowTaskWriteError(Exception):
    """工具层可直接回显给 AI 的业务错误（owner 校验失败、任务不存在、参数非法等）。"""


def _now_iso_utc() -> str:
    """A canonical absolute instant for agent-created metadata."""
    return utc_iso(timespec="milliseconds")


def _user_time_zone(user_id: str) -> str:
    """Read the identity setting without using the product process timezone."""
    return get_user_time_zone(redis_clients.redis_client_user, user_id)


def _normalize_user_datetime_input(value: Any, user_id: str) -> Any:
    """Turn new agent wall-clock input into an explicit absolute instant.

    Existing persisted offset-less data is handled by FlowTaskServer as
    Shanghai history.  This function is only for a newly supplied agent-tool
    value: an offset-less wall clock belongs to the authenticated user's IANA
    preference.  Numeric epochs already identify an instant and retain their
    numeric representation.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        parse_instant(value)  # validate without converting epoch units/form
        return value
    return utc_iso(
        parse_instant(value, naive_time_zone=_user_time_zone(user_id)),
        timespec="milliseconds",
    )


async def _assert_user_owns_project(user_id: str, project_id: str) -> str:
    """校验当前用户拥有该项目；通过则返回规整后的 project_id，否则抛 _FlowTaskWriteError。
    与 routers.flowtask._assert_user_owns_flowtask_project_async 同口径（含归档项目）。"""
    pid = str(project_id or "").strip()
    if not pid:
        raise _FlowTaskWriteError("project_id 不能为空")
    owned = await _fetch_user_flowtask_project_id_set(user_id)
    if owned is None:
        raise _FlowTaskWriteError("FlowTask 服务暂不可用，无法校验项目归属")
    if pid not in owned:
        raise _FlowTaskWriteError("项目不存在或无权访问")
    return pid


async def _resolve_project_name(user_id: str, access_token: str, project_id: str) -> str:
    """按 project_id 反查项目显示名（name/title）；best-effort——查不到 / 上游异常一律回退
    project_id（与 get_task_tree 的 project_title 同口径）。用于写工具 result 回带 project_name，
    供前端卡片展示 @项目名（create/update/delete 三处复用）。"""
    pid = str(project_id or "").strip()
    if not pid:
        return ""
    try:
        projects = await get_projects_from_flowtask(user_id, access_token)
        proj = next((p for p in projects if str(p.get("id")) == pid), None)
        if not proj:
            projects = await get_projects_from_flowtask(
                user_id, access_token, include_archived=True
            )
            proj = next((p for p in projects if str(p.get("id")) == pid), None)
        if proj:
            return _sanitize_one_line(
                proj.get("name") or proj.get("title") or pid, max_len=120
            )
    except Exception as e:
        logger.warning(f"解析项目名失败 (project_id={pid}): {e}")
    return pid


async def _safe_get_task_by_id(task_id: str, access_token: str) -> Optional[Dict[str, Any]]:
    """按 id（或十六进制前缀）反查任务；任务不存在（含上游 404）时返回 None，
    其余（连接失败等）照常抛出，避免把真正的故障误报成「任务不存在」。"""
    try:
        return await get_task_by_id_from_flowtask(task_id, access_token=access_token)
    except Exception as e:
        msg = str(e)
        if "404" in msg or "Not Found" in msg:
            return None
        raise


def _norm_task_id(s: object) -> str:
    """规整任务 id 用于比对：小写 + 去连字符。"""
    return str(s or "").strip().lower().replace("-", "")


async def _resolve_task(user_id: str, access_token: str, task_id: str) -> Optional[Dict[str, Any]]:
    """解析任务：先走便宜的 `task_id` 直查；查不到再退回用户全量任务列表做**大小写不敏感**本地匹配。
    上游 `/api/tasks?task_id=` 对某些任务（如 **大写 UUID**）会 404/返空——其 id 索引按小写键，
    大写存储的任务在该端点不可达，但项目/用户列表里有它。故失败时拉全量，按规整 id（小写、去连字符）
    精确匹配；无精确命中再按**唯一**十六进制前缀匹配（与树里 8 位缩写一致，多个命中视为歧义不返回）。"""
    norm = _norm_task_id(task_id)
    if not norm:
        return None
    direct = await _safe_get_task_by_id(str(task_id).strip(), access_token)
    if isinstance(direct, dict):
        return direct
    try:
        tasks = await get_tasks_from_flowtask(user_id, access_token)
    except Exception:
        return None
    if not isinstance(tasks, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注保证返回 List[Dict[str, Any]]，但数据来自上游 FlowTaskServer HTTP JSON，防御性保留
        return None
    exact = [t for t in tasks if isinstance(t, dict) and _norm_task_id(t.get("id")) == norm]  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上，上游 JSON 形状非静态可证
    if exact:
        return exact[0]
    pref = [t for t in tasks if isinstance(t, dict) and _norm_task_id(t.get("id")).startswith(norm)]  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上
    if len(pref) == 1:
        return pref[0]
    return None


def _user_owns_task(user_id: str, task: Dict[str, Any]) -> bool:
    """任务级归属：当前用户是该任务的负责人之一或创建者。
    这是 FlowTask 里「能否操作此任务」的真实信号；项目归属只是它的代理，对 'default'
    等不在 /api/projects 列表中的桶会漏判（创建路由强制 users=[uid]/creator=uid，
    update 也禁止自我除名，故 users/creator 可作为可信授权依据）。"""
    uid = str(user_id or "").strip()
    if not uid:
        return False
    users = task.get("users")
    if isinstance(users, list):
        users_list = cast(List[Any], users)
        if uid in [str(u).strip() for u in users_list if u is not None]:
            return True
    return str(task.get("creator") or "").strip() == uid


async def _load_owned_task(user_id: str, access_token: str, task_id: str) -> Dict[str, Any]:
    """按 id（或十六进制前缀）反查任务并校验归属，返回上游原始 task dict。
    授权优先用任务级归属（users/creator），否则回退项目归属——覆盖「用户拥有项目但本人
    不在 users 里」的少见协作情形，同时不再因 task 落在 'default' 等非常规项目而误拒。"""
    tid = str(task_id or "").strip()
    if not tid:
        raise _FlowTaskWriteError("task_id 不能为空")
    original = await _resolve_task(user_id, access_token, tid)
    if not isinstance(original, dict):
        raise _FlowTaskWriteError("任务不存在（请检查 task_id 是否正确）")
    if _user_owns_task(user_id, original):
        return original
    # 回退：项目归属
    src_pid = str(original.get("project_id") or "").strip()
    owned = await _fetch_user_flowtask_project_id_set(user_id)
    if owned is None:
        raise _FlowTaskWriteError("FlowTask 服务暂不可用，无法校验任务归属")
    if not src_pid or src_pid not in owned:
        raise _FlowTaskWriteError("无权操作该任务（你既不是其负责人/创建者，也不拥有它所在的项目）")
    return original


# 任务附件文件名安全化：保留中英文数字与少量符号，其余替换为下划线（与 flowdoc 同口径）。
_TASK_FILE_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-一-鿿()\[\]]")


def _parse_cos_direct_url(url: str) -> Optional[Tuple[str, str, str]]:
    """解析 *.cos.<region>.myqcloud.com 直链 → (bucket, region, key)；非 COS 直链返回 None。
    与 tools/flowdoc 的同名解析同口径，用于把对话附件等 COS 直链识别出来好转存。"""
    if not isinstance(url, str) or not url.strip():  # pyright: ignore[reportUnnecessaryIsInstance] —— 标注为 str，但调用方数据源自任意 JSON，防御性保留
        return None
    try:
        u = urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if not host.endswith(".myqcloud.com"):
        return None
    m = re.match(r"^([a-z0-9\-]+)\.cos\.([a-z0-9\-]+)\.myqcloud\.com$", host)
    if not m:
        return None
    key = unquote((u.path or "").lstrip("/"))
    if not key:
        return None
    return m.group(1), m.group(2), key


def _safe_task_file_basename(name: str, fallback: str = "file.bin") -> str:
    base = str(name or "").strip().rsplit("/", 1)[-1]
    base = _TASK_FILE_SAFE_NAME_RE.sub("_", base)
    base = base.strip("._") or fallback
    return base[:120]


def _resolve_task_files(files: object, user_id: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把 AI 传入的附件列表规整为可持久化的 [{url, name}]。

    对话附件等 *.myqcloud.com COS 直链会被**转存**到 USER_FILES/<user_id>/（COS 服务端 copy，
    与 FlowTask 自身上传同桶同路径），脱离对话生命周期，避免链接随对话清理而失效；
    非 COS 直链原样保留。转存失败时回退原始 URL 并记一条 warning（附件至少可见）。
    返回 (resolved_files, warnings)。"""
    if not isinstance(files, list):
        return [], []
    files_list = cast(List[Any], files)
    resolved: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for item in files_list:
        if not isinstance(item, dict):
            continue
        item_dict = cast(Dict[str, Any], item)
        raw_url = str(item_dict.get("url") or "").strip()
        if not raw_url:
            continue
        raw_name = str(item_dict.get("name") or "").strip()
        parsed = _parse_cos_direct_url(raw_url)
        if parsed is None:
            # 非 COS 直链：原样保留（外链/第三方 URL，无从转存）
            resolved.append({"url": raw_url, "name": raw_name} if raw_name else {"url": raw_url})
            continue
        src_bucket, src_region, src_key = parsed
        base_name = _safe_task_file_basename(raw_name or src_key.rsplit("/", 1)[-1])
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M-%S")
        object_name = f"{user_id}-{ts}-{uuid.uuid4().hex[:6]}-{base_name}"
        new_url = ""
        try:
            cp: Dict[str, Any] = cast(Dict[str, Any], copy_object_to_cos_url(
                src_key,
                folder_name=f"USER_FILES/{user_id}",
                object_name=object_name,
                bucket=DEFAULT_BUCKET,
                source_bucket=src_bucket,
                source_region=src_region,
            ))
            new_url = str((cp or {}).get("url") or "").strip()
        except Exception as e:
            logger.warning(f"任务附件转存失败 (url={raw_url}): {e}")
        if new_url:
            resolved.append({"url": new_url, "name": base_name})
        else:
            resolved.append({"url": raw_url, "name": raw_name} if raw_name else {"url": raw_url})
            warnings.append(f"附件「{base_name}」转存为持久链接失败，已暂用原始链接（可能随对话清理而失效）")
    return resolved, warnings


async def create_task_handler(
    user_id: str,
    access_token: str,
    *,
    project_id: str,
    title: str,
    note: str = "",
    files: Optional[List[Dict[str, Any]]] = None,
    parent_task_id: Optional[str] = None,
    existing_child_id: Optional[str] = None,
    start_datetime: Optional[str] = None,
    end_datetime: Optional[str] = None,
    priority: Optional[str] = None,
    task_type: str = "task",
    relpos_x: Optional[float] = None,
    relpos_y: Optional[float] = None,
    unorganized: bool = False,
):
    """在指定项目内新建任务（自动分配 ID）；可选挂到父下，或在父子之间中插（子=父的「前置」）。

    中插（existing_child_id）方向：新节点成为 existing_child 的**父**（插其上方）。建全新顺链别用它，
    直接逐级 parent_task_id 追加（先建最靠根的、再拿返回 id 建下一级）；中插只留给往已有边里塞节点的改造场景。
    """
    try:
        title = str(title or "").strip()
        if not title:
            return {"success": False, "error": "title 不能为空"}
        pid = await _assert_user_owns_project(user_id, project_id)

        ttype = str(task_type or "task").strip().lower()
        if ttype not in _CREATE_ALLOWED_TYPES:
            ttype = "task"
        is_milestone = ttype == "milestone"

        parent_pid = str(parent_task_id or "").strip()
        child_pid = str(existing_child_id or "").strip()

        # 解析父（须存在、同项目；拒绝跨项目挂父）
        parent = None
        if parent_pid:
            parent = await _resolve_task(user_id, access_token, parent_pid)
            if not isinstance(parent, dict):
                return {"success": False, "error": "parent_task_id 指向的父任务不存在"}
            if str(parent.get("project_id") or "").strip() != pid:
                return {"success": False, "error": "父任务必须与新任务在同一项目内"}

        # 解析中插的 existing_child（须存在、同项目）
        insert_child = None
        if child_pid:
            insert_child = await _resolve_task(user_id, access_token, child_pid)
            if not isinstance(insert_child, dict):
                return {"success": False, "error": "existing_child_id 指向的任务不存在"}
            if str(insert_child.get("project_id") or "").strip() != pid:
                return {"success": False, "error": "existing_child_id 必须与新任务在同一项目内"}
            child_full_id = str(insert_child.get("id"))
            if parent is not None:
                # 给了 parent：existing_child 必须当前就是 parent 的直接子，才能在二者间插（大小写不敏感）
                pchildren = {_norm_task_id(c) for c in (cast(List[Any], parent.get("childrenId") or [])) if c is not None}
                if _norm_task_id(child_full_id) not in pchildren:
                    return {
                        "success": False,
                        "error": "existing_child_id 当前不是 parent_task_id 的直接子任务，无法在二者间插入",
                    }
            else:
                # 没给 parent：取 existing_child 现有主父作为插入点（无主父则新任务成根）
                cpp = str(insert_child.get("primaryParentId") or "").strip()
                if cpp:
                    cand = await _resolve_task(user_id, access_token, cpp)
                    if isinstance(cand, dict) and str(cand.get("project_id") or "").strip() == pid:
                        parent = cand

        ids = await allocate_task_ids_from_flowtask(count=1)
        if not ids:
            return {"success": False, "error": "分配任务 ID 失败"}
        new_id = ids[0]

        now_iso = _now_iso_utc()
        note_text = str(note or "")
        parent_full_id = str(parent.get("id")) if parent else None
        child_full_id = str(insert_child.get("id")) if insert_child else None
        resolved_files, file_warnings = _resolve_task_files(files, user_id)

        body: Dict[str, Any] = {
            "id": new_id,
            "type": ttype,
            "project_id": pid,
            "title": title,
            "description": note_text,
            "note": note_text,
            "childrenId": [child_full_id] if child_full_id else [],
            "done": False,
            "doing": False,
            "primaryParentId": parent_full_id,
            "relPos": {"x": 0.0, "y": 0.0},
            "startdatetime": _normalize_user_datetime_input(start_datetime, user_id),
            "enddatetime": _normalize_user_datetime_input(end_datetime, user_id),
            "completed_time": None,
            "createddatetime": now_iso,
            "lastediteddatetime": now_iso,
            # 闸门：强制写死，不接受 AI 覆盖
            "users": [user_id],
            "creator": user_id,
        }
        if priority is not None:
            body["priority"] = priority
        if resolved_files:
            body["files"] = resolved_files
        if unorganized and parent_full_id is None and child_full_id is None:
            body["unorganized"] = True
        if is_milestone:
            body["icon"] = "🎯"
            body["collapsible"] = False
            body["collapsed"] = False

        placement_tasks = await get_tasks_from_flowtask("", "", project_id=pid, include_archived=True) if parent else []
        placement_tasks = [t for t in placement_tasks if str(t.get("project_id") or "") == pid]
        placement = await _default_new_task_relpos(parent, insert_child, relpos_x, relpos_y,
                                                 tasks=placement_tasks, task=body)
        body["relPos"] = placement["relPos"]
        add_resp = await add_task_in_flowtask(body)
        # Create response uses the persisted backend instant rather than a
        # local process clock.  The backend may render it for a reader later.
        stored_created: Any = None
        if isinstance(add_resp, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注保证返回 Dict[str, Any]，但数据来自上游 FlowTaskServer HTTP JSON，防御性保留
            stored_task = add_resp.get("task")
            if isinstance(stored_task, dict):
                stored_created = cast(Dict[str, Any], stored_task).get("createddatetime")
        created_datetime_out: Any = stored_created or now_iso

        warnings: List[str] = list(file_warnings)
        if placement.get("warning"):
            warnings.append(str(placement["warning"]))
        # 父 childrenId 回写（双向）：中插用 new 替换 child 的位置（保序），普通挂子则追加
        if parent is not None:
            try:
                children = [str(c) for c in (cast(List[Any], parent.get("childrenId") or [])) if c is not None]
                if child_full_id is not None:
                    cn = _norm_task_id(child_full_id)
                    if any(_norm_task_id(c) == cn for c in children):
                        children = [new_id if _norm_task_id(c) == cn else c for c in children]
                    else:
                        children.append(new_id)
                elif new_id not in children:
                    children.append(new_id)
                # project_id 必须带上：上游对缺失 project_id 的 update 会把任务重置到 'default'
                parent_update: Dict[str, Any] = {"id": parent_full_id, "childrenId": children, "project_id": pid}
                # chore 区 / 周期性任务组父：子边必须带 chore 标记，否则前端 sanitize 会断开
                # 该边并清空新子的 primaryParentId。须与 childrenId 同次提交（上游按 childrenId 裁剪）。
                if _task_type_is_chore_like_region(parent):
                    parent_update["childrenEdgeState"] = _chore_children_edge_state_with(parent, new_id, child_full_id)
                await update_task_in_flowtask(parent_update)
            except Exception as e:
                em = str(e)
                logger.warning(f"create_task 父 childrenId 回写失败 (parent={parent_full_id}): {e}")
                if "404" in em or "not found" in em.lower():
                    warnings.append(
                        "父任务 id 为非标准格式（疑似大写 UUID），写接口无法寻址，未能把新任务登记进父的子列表；"
                        "新任务已记录 primaryParentId，工具树能正确显示其归属，但网页画布可能暂显示为游离节点"
                    )
                else:
                    warnings.append("回写父任务子列表失败，画布层级可能需手动确认")
        # 中插：普通父下保留 existing_child 的世界坐标，不重排已有子树。
        if insert_child is not None:
            try:
                await update_task_in_flowtask({
                    "id": child_full_id,
                    "primaryParentId": new_id,
                    # Explicit/root/region insertion retains its existing offset;
                    # Ordinary-parent insertion preserves projected world position.
                    "relPos": placement.get("preservedChildRelPos", {"x": 0.0, "y": 70.0}),
                    "project_id": pid,
                })
            except Exception as e:
                logger.warning(f"create_task 中插改挂 existing_child 失败 (child={child_full_id}): {e}")
                warnings.append("被插子任务改挂失败，画布层级可能需手动确认")

        if child_full_id:
            msg = f"已在「{_sanitize_one_line(str((parent or {}).get('title') or parent_full_id or '根'), 40)}」与其子任务之间插入「{title}」"
        elif parent_full_id:
            msg = f"已在父任务下新建前置任务「{title}」"
        else:
            msg = f"已在项目「{pid}」下新建任务「{title}」" + ("（未整理区）" if body.get("unorganized") else "")
            if not body.get("unorganized"):
                warnings.append(
                    "此任务当前无父任务（属无根任务）。建议随后用 show_task_tree_in_project 找到合适的里程碑或下游任务，"
                    "再用 move_task 将其改挂到正确的父任务下。"
                )
        result: Dict[str, Any] = {
            "success": True,
            "task_id": new_id,
            "title": title,
            "project_id": pid,
            "project_name": await _resolve_project_name(user_id, access_token, pid),
            "type": ttype,
            "created_datetime": created_datetime_out,
            "message": msg,
        }
        result["placement"] = placement
        if parent_full_id:
            result["parent_task_id"] = parent_full_id
        if child_full_id:
            result["inserted_before_task_id"] = child_full_id
        if warnings:
            result["warning"] = "；".join(warnings)
        return truncate_tool_output(result)
    except _FlowTaskWriteError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"创建任务失败: {e}")
        return {"success": False, "error": f"创建任务失败: {str(e)}"}


async def update_task_handler(
    user_id: str,
    access_token: str,
    *,
    task_id: str,
    title: Any = _UNSET,
    note: Any = _UNSET,
    done: Any = _UNSET,
    completed_time: Any = _UNSET,
    doing: Any = _UNSET,
    acceptance_status: Any = _UNSET,
    priority: Any = _UNSET,
    start_datetime: Any = _UNSET,
    end_datetime: Any = _UNSET,
    relpos_x: Any = _UNSET,
    relpos_y: Any = _UNSET,
    files: Any = _UNSET,
    users: Any = _UNSET,
):
    """修改一条任务的标题/备注/状态/时间/优先级/画布位置/附件/负责人等（只改传入的字段）。
    不暴露 project_id（跨项目用 move_task_to_project）；creator（创建者）锁死不可改。
    传 users 会**整体替换**负责人列表（user id 数组）；传 files 会**整体替换**附件列表
    （COS 直链自动转存为持久链接）。"""
    try:
        original = await _load_owned_task(user_id, access_token, task_id)
        resolved_id = str(original.get("id") or task_id).strip()

        patch: Dict[str, Any] = {"id": resolved_id}
        updated_fields: List[str] = []
        file_warnings: List[str] = []

        if title is not _UNSET:
            t = str(title or "").strip()
            if not t:
                return {"success": False, "error": "title 不能为空字符串"}
            patch["title"] = t
            updated_fields.append("title")
        if note is not _UNSET:
            patch["note"] = str(note or "")
            updated_fields.append("note")
        if files is not _UNSET:
            # 整体替换附件列表；COS 直链转存为持久链接（None/空 → 清空附件）
            resolved_files, file_warnings = _resolve_task_files(files, user_id)
            patch["files"] = resolved_files
            updated_fields.append("files")
        if doing is not _UNSET:
            patch["doing"] = bool(doing)
            updated_fields.append("doing")
        if priority is not _UNSET:
            patch["priority"] = priority
            updated_fields.append("priority")
        if start_datetime is not _UNSET:
            patch["startdatetime"] = _normalize_user_datetime_input(start_datetime, user_id)
            updated_fields.append("start_datetime")
        if end_datetime is not _UNSET:
            patch["enddatetime"] = _normalize_user_datetime_input(end_datetime, user_id)
            updated_fields.append("end_datetime")
        if acceptance_status is not _UNSET:
            patch["done_quality"] = acceptance_status
            updated_fields.append("acceptance_status")
        if relpos_x is not _UNSET or relpos_y is not _UNSET:
            orig_rel_raw = original.get("relPos")
            orig_rel: Dict[str, Any] = cast(Dict[str, Any], orig_rel_raw) if isinstance(orig_rel_raw, dict) else {}
            nx = relpos_x if relpos_x is not _UNSET else orig_rel.get("x")
            ny = relpos_y if relpos_y is not _UNSET else orig_rel.get("y")
            patch["relPos"] = _coerce_xy(nx, ny)
            updated_fields.append("relPos")
        if done is not _UNSET:
            d = bool(done)
            patch["done"] = d
            # done=true 且未显式指定 completed_time → 用当前时间；done=false → 清空。
            # done=true + completed_time 时，交由下方 completed_time 分支覆盖。
            if d and completed_time is _UNSET:
                patch["completed_time"] = _now_iso_utc()
            elif not d:
                patch["completed_time"] = None
            updated_fields.append("done")
        if completed_time is not _UNSET:
            # 单独或与 done=true 一起指定具体完成时间（可补记/修正）。
            patch["completed_time"] = _normalize_user_datetime_input(completed_time, user_id)
            updated_fields.append("completed_time")
        if users is not _UNSET:
            # 负责人列表整体替换（user id 数组；上游按整覆盖）。None/空 → 清空负责人。
            if users is None:
                new_users: List[str] = []
            elif isinstance(users, (list, tuple, set)):
                users_seq = cast(List[Any], users)
                new_users = [str(u).strip() for u in users_seq if str(u or "").strip()]
            else:
                new_users = [str(users).strip()] if str(users or "").strip() else []
            patch["users"] = new_users
            updated_fields.append("users")

        if not updated_fields:
            return {"success": False, "error": "未提供任何可修改的字段"}

        # 闸门：creator（创建者）锁回原值不可改；users（负责人）已开放，见上方分支。
        # project_id 必须回填原值——上游 update_tasks 对缺失 project_id 会重置为 'default'
        # （与 routers.flowtask 同处理）；这里只保留不改，跨项目仍须走 move_task_to_project。
        patch["creator"] = original.get("creator") or user_id
        opid = str(original.get("project_id") or "").strip()
        if opid:
            patch["project_id"] = opid

        await update_task_in_flowtask(patch)

        title_disp = patch.get("title") or _sanitize_one_line(str(original.get("title") or resolved_id), max_len=60)
        result = {
            "success": True,
            "task_id": resolved_id,
            "updated_fields": updated_fields,
            "project_id": opid,
            "project_name": await _resolve_project_name(user_id, access_token, opid),
            "type": str(original.get("type") or "task").strip() or "task",
            "created_datetime": original.get("createddatetime"),
            "message": f"已更新任务「{title_disp}」的 {len(updated_fields)} 个字段",
        }
        if file_warnings:
            result["warning"] = "；".join(file_warnings)
        return truncate_tool_output(result)
    except _FlowTaskWriteError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"更新任务失败: {e}")
        return {"success": False, "error": f"更新任务失败: {str(e)}"}


async def move_task_to_project_handler(
    user_id: str,
    access_token: str,
    *,
    task_id: str,
    target_project_id: str,
):
    """把一条任务（连同其子树）整体移动到另一个项目。源 + 目标都做 owner 校验。"""
    try:
        tpid = await _assert_user_owns_project(user_id, target_project_id)
        original = await _load_owned_task(user_id, access_token, task_id)
        resolved_id = str(original.get("id") or task_id).strip()
        src_pid = str(original.get("project_id") or "").strip()
        if src_pid == tpid:
            return {
                "success": False,
                "error": "任务已在目标项目中，无需移动",
            }

        await move_task_to_project_in_flowtask(resolved_id, tpid)

        title_disp = _sanitize_one_line(str(original.get("title") or resolved_id), max_len=60)
        result = {
            "success": True,
            "task_id": resolved_id,
            "target_project_id": tpid,
            "message": f"已将任务「{title_disp}」移动到项目「{tpid}」",
        }
        return truncate_tool_output(result)
    except _FlowTaskWriteError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"移动任务失败: {e}")
        return {"success": False, "error": f"移动任务失败: {str(e)}"}


async def move_task_handler(
    user_id: str,
    access_token: str,
    *,
    task_id: str,
    parent_task_id: Optional[str] = None,
):
    """在**同项目内**改挂任务的父节点，或脱父进未整理区。整棵子树随父迁移——FlowTask 的父子关系
    即 primaryParentId/childrenId，子挂在父的 childrenId 下，只改本任务的 primaryParentId 与新旧父的
    childrenId，子孙天然跟随，无需特殊处理。parent_task_id 传空/None = 脱父（清 primaryParentId +
    从旧父摘除 + 进未整理区）。跨项目移动请用 move_task_to_project（目标父在别的项目会报错）。

    实现照抄 create_task 已验证的三步管道 + 护栏：
      ① 本任务发 {id, primaryParentId: 新父/None, project_id: 原}（大写 UUID 寻址 + project_id 防重置）
      ② 旧父发 {id, childrenId: 去掉本任务}（childrenEdgeState 由上游按 childrenId 自动裁剪）
      ③ 新父发 {id, childrenId: 加上本任务}；chore/periodic 区父补 childrenEdgeState
    前置校验：任务存在、（reparent 时）新父存在且同项目、新父 ≠ 自己/自己的子孙（防环）。"""
    try:
        original = await _load_owned_task(user_id, access_token, task_id)
        resolved_id = str(original.get("id") or task_id).strip()
        src_pid = str(original.get("project_id") or "").strip()
        if not src_pid:
            raise _FlowTaskWriteError("任务缺少 project_id，无法移动")

        detach = not str(parent_task_id or "").strip()

        # 拉本项目全量任务建 id 映射（同 show_task_tree：上游 project+user 可能并集，再筛一层保证同项目）
        proj_tasks = await get_tasks_from_flowtask("", "", project_id=src_pid, include_archived=True)
        if not isinstance(proj_tasks, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注保证返回 List[Dict[str, Any]]，但数据来自上游 FlowTaskServer HTTP JSON，防御性保留
            proj_tasks = []
        by_id: Dict[str, Dict[str, Any]] = {
            str(t.get("id")): t
            for t in proj_tasks
            if isinstance(t, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 同上，上游 JSON 形状非静态可证
            and t.get("id") is not None
            and str(t.get("project_id") or "").strip() == src_pid
        }
        # 规整定位待移动任务在 by_id 中的规范 id（直查/列表大小写差异兜底）
        root_key = (
            resolved_id
            if resolved_id in by_id
            else next(
                (k for k in by_id if _norm_task_id(k) == _norm_task_id(resolved_id)),
                resolved_id,
            )
        )

        # 解析新父（reparent 时）+ 前置校验
        new_parent: Optional[Dict[str, Any]] = None
        new_parent_full_id: Optional[str] = None
        if not detach:
            new_parent = await _resolve_task(user_id, access_token, str(parent_task_id).strip())
            if not isinstance(new_parent, dict):
                return {"success": False, "error": "parent_task_id 指向的父任务不存在"}
            new_parent_full_id = str(new_parent.get("id"))
            if str(new_parent.get("project_id") or "").strip() != src_pid:
                return {
                    "success": False,
                    "error": "目标父任务在其它项目内；跨项目移动请用 move_task_to_project",
                }
            if _norm_task_id(new_parent_full_id) == _norm_task_id(root_key):
                return {"success": False, "error": "不能把任务挂到它自己下面"}
            desc_norm = {
                _norm_task_id(d) for d in _descendants_set_via_children_id(root_key, by_id)
            }
            if _norm_task_id(new_parent_full_id) in desc_norm:
                return {"success": False, "error": "不能把任务挂到它自己的子孙下面（会成环）"}
            # 已在目标父下：no-op
            np_children_norm = {
                _norm_task_id(c) for c in (cast(List[Any], new_parent.get("childrenId") or [])) if c is not None
            }
            if (
                _norm_task_id(original.get("primaryParentId")) == _norm_task_id(new_parent_full_id)
                and _norm_task_id(root_key) in np_children_norm
            ):
                return {
                    "success": True,
                    "task_id": resolved_id,
                    "parent_task_id": new_parent_full_id,
                    "project_id": src_pid,
                    "message": "任务已挂在目标父节点下，无需移动",
                }

        warnings: List[str] = []

        # ① 本任务 primaryParentId 改写（reparent → 新父；detach → 清空 + 进未整理区）
        placement: Dict[str, Any] = {"policy": "unorganized"}
        child_patch: Dict[str, Any] = {"id": resolved_id, "project_id": src_pid}
        if detach:
            child_patch["primaryParentId"] = None
            child_patch["unorganized"] = True
        else:
            child_patch["primaryParentId"] = new_parent_full_id
            child_patch["unorganized"] = False
            placement = await _default_new_task_relpos(new_parent, None, None, None,
                                                      tasks=list(by_id.values()), task=original)
            child_patch["relPos"] = placement["relPos"]
        await update_task_in_flowtask(child_patch)

        # ② 从所有旧父的 childrenId 摘除本任务（含仅单端维护的父边；上游按 childrenId 自动裁剪 edgeState）
        for t in by_id.values():
            tid = str(t.get("id"))
            if _norm_task_id(tid) == _norm_task_id(root_key):
                continue
            if new_parent_full_id is not None and _norm_task_id(tid) == _norm_task_id(new_parent_full_id):
                continue  # 新父不算旧父，稍后单独回写
            if not any(
                _norm_task_id(c) == _norm_task_id(root_key)
                for c in (cast(List[Any], t.get("childrenId") or []))
                if c is not None
            ):
                continue
            new_children = [
                c
                for c in (cast(List[Any], t.get("childrenId") or []))
                if c is not None and _norm_task_id(c) != _norm_task_id(root_key)
            ]
            try:
                await update_task_in_flowtask(
                    {"id": tid, "childrenId": new_children, "project_id": src_pid}
                )
            except Exception as e:
                logger.warning(f"move_task 旧父 childrenId 摘除失败 (parent={tid}): {e}")
                warnings.append("从原父任务子列表摘除失败，画布层级可能需手动确认")

        # ③ 加入新父 childrenId（reparent）
        if not detach:
            # detach=False 时上方 ①②步前必已在 "if not detach:" 分支内解析出 new_parent 并校验为 dict，否则已提前 return
            assert new_parent is not None
            children = [str(c) for c in (cast(List[Any], new_parent.get("childrenId") or [])) if c is not None]
            if not any(_norm_task_id(c) == _norm_task_id(root_key) for c in children):
                children.append(resolved_id)
            np_patch: Dict[str, Any] = {"id": new_parent_full_id, "childrenId": children, "project_id": src_pid}
            # chore 区 / 周期性任务组父：子边必须带 chore 标记，否则前端 sanitize 会断开该边并清空子的
            # primaryParentId。须与 childrenId 同次提交（上游按 childrenId 裁剪 childrenEdgeState）。
            if _task_type_is_chore_like_region(new_parent):
                np_patch["childrenEdgeState"] = _chore_children_edge_state_with(new_parent, resolved_id)
            try:
                await update_task_in_flowtask(np_patch)
            except Exception as e:
                em = str(e)
                logger.warning(f"move_task 新父 childrenId 回写失败 (parent={new_parent_full_id}): {e}")
                if "404" in em or "not found" in em.lower():
                    warnings.append(
                        "新父任务 id 为非标准格式（疑似大写 UUID），写接口无法寻址，未能把任务登记进父的子列表；"
                        "任务已记录 primaryParentId，工具树能正确显示其归属，但网页画布可能暂显示为游离节点"
                    )
                else:
                    warnings.append("回写新父任务子列表失败，画布层级可能需手动确认")

        title_disp = _sanitize_one_line(str(original.get("title") or resolved_id), max_len=60)
        if detach:
            msg = f"已将任务「{title_disp}」脱离父节点，移入未整理区（含其子树）"
        else:
            np_title = _sanitize_one_line(
                str((new_parent or {}).get("title") or new_parent_full_id), max_len=40
            )
            msg = f"已将任务「{title_disp}」改挂到「{np_title}」下（含其子树）"

        result: Dict[str, Any] = {
            "success": True,
            "task_id": resolved_id,
            "project_id": src_pid,
            "project_name": await _resolve_project_name(user_id, access_token, src_pid),
            "message": msg,
        }
        result["placement"] = placement
        if placement.get("warning"):
            warnings.append(str(placement["warning"]))
        if detach:
            result["unorganized"] = True
        else:
            result["parent_task_id"] = new_parent_full_id
        if warnings:
            result["warning"] = "；".join(warnings)
        return truncate_tool_output(result)
    except _FlowTaskWriteError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"移动任务失败: {e}")
        return {"success": False, "error": f"移动任务失败: {str(e)}"}


async def delete_task_handler(
    user_id: str,
    access_token: str,
    *,
    task_id: str,
):
    """软删除一条任务（子任务保留）。先反查归属再放行。"""
    try:
        original = await _load_owned_task(user_id, access_token, task_id)
        resolved_id = str(original.get("id") or task_id).strip()
        title_disp = _sanitize_one_line(str(original.get("title") or resolved_id), max_len=60)

        dpid = str(original.get("project_id") or "").strip()

        await delete_task_in_flowtask(resolved_id)

        result = {
            "success": True,
            "task_id": resolved_id,
            "project_id": dpid,
            "project_name": await _resolve_project_name(user_id, access_token, dpid),
            "type": str(original.get("type") or "task").strip() or "task",
            "created_datetime": original.get("createddatetime"),
            "message": f"已删除任务「{title_disp}」（子任务保留，请检查画布位置）",
        }
        return truncate_tool_output(result)
    except _FlowTaskWriteError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"删除任务失败: {e}")
        return {"success": False, "error": f"删除任务失败: {str(e)}"}

def parse_datetime(dt_str: object, time_zone: Optional[str] = None) -> Optional[datetime]:
    """Parse a task instant without inheriting the host process timezone.

    ``time_zone`` is only used for caller-facing calendar comparisons.  A
    historic offset-less value retains the documented Shanghai interpretation
    through ``parse_instant``; API reads normally arrive with an explicit
    offset already rendered for the authenticated user.
    """
    if not dt_str:
        return None
    try:
        parsed = parse_instant(dt_str)
        return parsed.astimezone(zone_for(time_zone or DEFAULT_USER_TIME_ZONE))
    except (TypeError, ValueError, OverflowError) as e:
        logger.warning(f"解析日期时间失败: {dt_str!r}, 错误: {e}")
        return None

def filter_tasks_by_date(
    tasks: List[Dict[str, Any]],
    year: Optional[int] = None,
    month: Optional[int] = None,
    day: Optional[int] = None,
    date_field: str = "createddatetime",
    *,
    time_zone: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    按日期过滤任务
    
    Args:
        tasks: 任务列表
        year: 年份
        month: 月份（1-12）
        day: 日期（1-31）
        date_field: 用于过滤的日期字段名（如 "createddatetime", "startdatetime", "enddatetime"）
    
    Returns:
        过滤后的任务列表
    """
    if year is None:
        return tasks
    
    filtered: List[Dict[str, Any]] = []
    stats = {
        "total": len(tasks),
        "has_field": 0,
        "parsed": 0,
        "matched": 0,
        "skipped_no_field": 0,
        "skipped_parse_failed": 0,
        "skipped_year": 0,
        "skipped_month": 0,
        "skipped_day": 0
    }
    
    for task in tasks:
        dt_str = task.get(date_field)
        if not dt_str:
            stats["skipped_no_field"] += 1
            continue
        
        stats["has_field"] += 1
        dt = parse_datetime(dt_str, time_zone)
        if not dt:
            stats["skipped_parse_failed"] += 1
            logger.debug(f"任务 {task.get('id', 'N/A')} 的 {date_field} 字段解析失败: {dt_str}")
            continue
        
        stats["parsed"] += 1
        
        # 检查年份
        if dt.year != year:
            stats["skipped_year"] += 1
            continue
        
        # 检查月份
        if month is not None:
            if dt.month != month:
                stats["skipped_month"] += 1
                continue
            
            # 检查日期
            if day is not None:
                if dt.day != day:
                    stats["skipped_day"] += 1
                    continue
        
        stats["matched"] += 1
        filtered.append(task)
    
    # 记录过滤统计信息（仅在调试模式下或过滤结果为空时）
    if not filtered or logger.isEnabledFor(logging.DEBUG):
        logger.info(f"日期过滤统计 ({date_field}, year={year}, month={month}, day={day}): "
                   f"总数={stats['total']}, 有字段={stats['has_field']}, 解析成功={stats['parsed']}, "
                   f"匹配={stats['matched']}, 跳过(无字段={stats['skipped_no_field']}, "
                   f"解析失败={stats['skipped_parse_failed']}, 年份不匹配={stats['skipped_year']}, "
                   f"月份不匹配={stats['skipped_month']}, 日期不匹配={stats['skipped_day']})")
    
    return filtered

def filter_tasks_by_done_status(tasks: List[Dict[str, Any]], done: Optional[bool] = None) -> List[Dict[str, Any]]:
    """
    按完成状态过滤任务
    
    Args:
        tasks: 任务列表
        done: 完成状态（True=已完成, False=未完成, None=不过滤）
    
    Returns:
        过滤后的任务列表
    """
    if done is None:
        return tasks
    
    return [task for task in tasks if task.get("done", False) == done]

async def get_tasks_handler(
    user_id: str,
    access_token: str,
    year: Optional[int] = None,
    month: Optional[int] = None,
    day: Optional[int] = None,
    done: Optional[bool] = None,
    date_field: str = "createddatetime"
):
    """
    获取任务列表（支持多种过滤条件）
    
    Args:
        user_id: 用户ID（自动从对话上下文获取）
        access_token: 访问令牌（自动从对话上下文获取）
        year: 年份（可选，用于按日期过滤）
        month: 月份 1-12（可选，必须与 year 一起使用）
        day: 日期 1-31（可选，必须与 month 一起使用）
        done: 完成状态（可选，True=已完成, False=未完成）
        date_field: 用于过滤的日期字段（可选，默认 "createddatetime"）
            - "enddatetime": 任务的截止时间/到期时间（常用于查询今天或未来的任务）
            - "startdatetime": 任务的开始时间
            - "createddatetime": 任务的创建时间（默认）
            - "lastediteddatetime": 任务的最后编辑时间
    
    Returns:
        dict: 包含任务列表和统计信息
    """
    try:
        # 验证日期参数
        if day is not None and month is None:
            return {
                "success": False,
                "error": "如果指定了 day，必须同时指定 month"
            }
        if month is not None and year is None:
            return {
                "success": False,
                "error": "如果指定了 month，必须同时指定 year"
            }
        
        # 从 FlowTaskServer 获取所有任务（按用户过滤）
        tasks = await get_tasks_from_flowtask(user_id, access_token)
        
        user_time_zone = _user_time_zone(user_id)
        # 智能选择 date_field：如果查询今天或未来日期且使用默认值，自动使用 enddatetime
        original_date_field = date_field
        if year is not None and date_field == "createddatetime":
            today = user_local_date(redis_clients.redis_client_user, user_id)
            # 判断是否查询今天或未来日期
            is_today_or_future = (
                year > today.year or
                (year == today.year and (month is None or month > today.month)) or
                (year == today.year and month == today.month and (day is None or day >= today.day))
            )
            if is_today_or_future:
                # 自动切换到 enddatetime（更符合用户查询"今天有什么任务"的意图）
                date_field = "enddatetime"
                logger.info(f"检测到查询今天或未来日期，自动将 date_field 从 'createddatetime' 切换为 'enddatetime'")
        
        # 应用日期过滤
        if year is not None:
            tasks = filter_tasks_by_date(tasks, year, month, day, date_field, time_zone=user_time_zone)
        
        # 应用完成状态过滤
        if done is not None:
            tasks = filter_tasks_by_done_status(tasks, done)
        
        # 如果过滤后没有结果，且自动切换了 date_field，尝试其他字段
        if len(tasks) == 0 and year is not None and original_date_field == "createddatetime" and date_field == "enddatetime":
            # 尝试其他日期字段
            alternative_fields = ["startdatetime", "createddatetime"]
            for alt_field in alternative_fields:
                if alt_field == date_field:
                    continue
                # 重新获取所有任务（因为可能已经被过滤过了）
                all_tasks = await get_tasks_from_flowtask(user_id, access_token)
                alt_tasks = filter_tasks_by_date(
                    all_tasks, year, month, day, alt_field, time_zone=user_time_zone,
                )
                if done is not None:
                    alt_tasks = filter_tasks_by_done_status(alt_tasks, done)
                if alt_tasks:
                    logger.info(f"使用 {date_field} 未找到任务，但使用 {alt_field} 找到 {len(alt_tasks)} 个任务，切换到 {alt_field}")
                    tasks = alt_tasks
                    date_field = alt_field
                    break
        
        for t in tasks:
            if isinstance(t, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 上游 JSON 形状非静态可证
                _cap_task_text_field(t, "note")
                _cap_task_text_field(t, "description")

        # 统计信息
        total_count = len(tasks)
        done_count = sum(1 for t in tasks if t.get("done", False))
        not_done_count = total_count - done_count
        
        result = {
            "success": True,
            "tasks": tasks,
            "count": total_count,
            "done_count": done_count,
            "not_done_count": not_done_count,
            "filters_applied": {
                "year": year,
                "month": month,
                "day": day,
                "done": done,
                "date_field": date_field,
                "date_field_auto_selected": original_date_field != date_field if year is not None else False
            },
            "message": f"找到 {total_count} 个任务（已完成: {done_count}, 未完成: {not_done_count}）"
        }
        
        # 应用输出长度限制
        return truncate_tool_output(result)
    except Exception as e:
        logger.error(f"获取任务失败: {e}")
        return {
            "success": False,
            "error": f"获取任务失败: {str(e)}"
        }


async def get_task_detail_handler(
    user_id: str,
    access_token: str,
    task_id: str,
):
    """按 id（或十六进制前缀）取单条任务的完整字段——note/description 不截断。
    get_tasks / show_task_tree_in_project 里这两个字段超过 500 字符会被截断并提示改用本工具，
    需要看完整备注/描述时精确取这一条，不必把全项目/全量任务再拉一遍。"""
    try:
        tid = str(task_id or "").strip()
        if not tid:
            return {"success": False, "error": "task_id 不能为空"}
        task = await _resolve_task(user_id, access_token, tid)
        if not isinstance(task, dict):
            return {"success": False, "error": "任务不存在（请检查 task_id 是否正确）"}
        result = {
            "success": True,
            "task": task,
            "message": f"已获取任务「{_sanitize_one_line(str(task.get('title') or tid), max_len=60)}」的完整详情",
        }
        return truncate_tool_output(result)
    except Exception as e:
        logger.error(f"获取任务详情失败: {e}")
        return {"success": False, "error": f"获取任务详情失败: {str(e)}"}


# ── 工具 schema 常量（本模块 handler 的 function schema；从 tools/__init__.py 迁入）──
TOOL_GET_TASKS: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_tasks",
        "description": "获取当前用户的任务列表。默认返回当前用户的所有任务（包括所有项目中的任务）。支持按日期和完成状态过滤。返回的每条任务中 id 为完整 UUID；若在 show_task_tree_in_project 树文本中只看到 8 位十六进制，那是同一 id 的缩写（无连字符十六进制前 8 位），FlowTask 服务端对多数「指向已有任务」的接口也接受这种前缀形式（全库唯一时）。",
        "parameters": {
            "type": "object",
            "properties": {
                "year": {
                    "type": "integer",
                    "description": "年份（可选），用于按日期过滤任务。如果指定了 year，可以进一步指定 month 和 day。"
                },
                "month": {
                    "type": "integer",
                    "description": "月份 1-12（可选），必须与 year 一起使用。如果指定了 month，可以进一步指定 day。"
                },
                "day": {
                    "type": "integer",
                    "description": "日期 1-31（可选），必须与 month 和 year 一起使用。"
                },
                "done": {
                    "type": "boolean",
                    "description": "完成状态（可选）。True 表示只返回已完成的任务，False 表示只返回未完成的任务，不指定则返回所有任务。"
                },
                "date_field": {
                    "type": "string",
                    "description": "用于过滤的日期字段（可选，默认 'createddatetime'）。FlowTask 中 startdatetime=时段开始，enddatetime=截止/DDL（二者不可混用；查 DDL 必须用 enddatetime，勿用 startdatetime 代替）。创建时间用 createddatetime；最后编辑用 lastediteddatetime。可选值：createddatetime、startdatetime、enddatetime、lastediteddatetime。",
                    "enum": ["createddatetime", "startdatetime", "enddatetime", "lastediteddatetime"]
                }
            },
            "required": []
        }
    }
}

TOOL_GET_TASK_DETAIL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_task_detail",
        "description": "按 task_id 查看单条任务的完整字段，note/description 全文不截断。get_tasks 和 show_task_tree_in_project 里的 note/description 超过 500 字符会被截断并提示「完整内容用 get_task_detail 查」——需要看完整备注/描述时用本工具精确取那一条，不必把全量任务或整棵树再拉一遍。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "要查看的任务 ID（必填）。完整 UUID 或前 8 位十六进制前缀均可（全库唯一时）。",
                }
            },
            "required": ["task_id"],
        },
    },
}

TOOL_LIST_FLOWTASK_PROJECTS: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_flowtask_projects",
        "description": "列出当前用户在 FlowTask 中的全部项目（id、名称、是否已归档）。列表中始终含默认个人项目：project_id 为「登录用户 id + _personal」（例 steven → steven_personal）；无需创建、不可删除，适合个人规划与杂务。查看任务树时先取 project_id 再调用 show_task_tree_in_project。",
        "parameters": {
            "type": "object",
            "properties": {
                "include_archived": {
                    "type": "boolean",
                    "description": "是否包含已归档项目，默认 false。",
                }
            },
            "required": [],
        },
    },
}

TOOL_SHOW_TASK_TREE_IN_PROJECT = {
    "type": "function",
    "function": {
        "name": "show_task_tree_in_project",
        "description": "展示指定 FlowTask 项目内的任务层次结构，文本格式类似 Linux tree（├── / └── / │）。层级与画布主父（primaryParentId / childrenId）一致。FlowTask 中子相对父的语义是「前置」：子任务应先推进，再收束到父所代表的阶段/目标；读树时可理解为从具体事项逐步走向最终要达成的结果（详见 Planning 包系统说明）。可折叠且已折叠的里程碑类节点（milestone、chore_area、periodic 等）不展开子树，仅一行提示「共 N 条子内容已折叠」；其 childrenId 子图内的节点也不会在树中其它位置重复列出。默认括号里的任务 id **不是完整 id**：仅为完整 UUID 去掉连字符后的**前 8 位十六进制**（省上下文）；完整 id 为 36 字符 UUID。多数 FlowTask「指向已有任务」的接口支持用**任意长度的十六进制前缀**代替完整 id（全库唯一即可）；若前缀冲突服务端会报歧义，此时设 full_task_ids=true 查看完整 UUID 或加长前缀。详见已打开的 Planning 工具包系统说明。",
        "parameters": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "项目 ID。可先调用 list_flowtask_projects 获取。",
                },
                "full_task_ids": {
                    "type": "boolean",
                    "description": "为 true 时在树中显示完整任务 UUID（前缀冲突或必须复制整 id 时用）；默认 false 为 8 位缩写（非完整 id，含义见工具说明与 Planning 包系统提示）。",
                },
                "include_task_fields": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": sorted(TASK_TREE_EXTRA_FIELD_KEYS),
                    },
                    "description": "可选。每项任务行末尾追加展示的字段（多选，顺序即输出顺序）。startdatetime 仅=时段/区间开始（非 DDL）；enddatetime=截止/DDL（与 start 不可混用，见 Planning 包系统说明）。还可选：lastediteddatetime、createddatetime、completed_time、priority、note、type、doing（仅进行中显示）、acceptance_status、creator、users。done_quality 已弃用，映射为 acceptance_status。",
                },
                "hide_finished_subtrees": {
                    "type": "boolean",
                    "description": "可选，默认 false。为 true 时剪掉「整棵子树都已结束」的分支——只要子树里还有一个未完成任务，就保留该节点及通往它的路径；不是全局过滤已完成任务，不会打断链路。项目任务数大、输出被截断或返回异常时优先开启此参数重试，而不是拆分成多次查询。",
                },
            },
            "required": ["project_id"],
        },
    },
}

TOOL_CREATE_TASK = {
    "type": "function",
    "function": {
        "name": "create_task",
        "description": "在指定 FlowTask 项目下新建一个任务。新任务必须有归属，绝不裸建根节点——优先挂到对应目标/里程碑下；杂物挂到「杂项」「其他琐事」等兜底节点；归属不明时列出候选父节点请用户拍板。支持在父子之间中插（existing_child_id）。颗粒度铁律：单任务 1–4 小时可做完，更大的拆成子任务，更小的琐碎步骤写进 note。",
        "parameters": {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "目标项目 ID（必填）。可先调用 list_flowtask_projects 获取。",
                },
                "title": {
                    "type": "string",
                    "description": "任务标题（必填）。简洁、可执行——一眼就知道该干什么。",
                },
                "parent_task_id": {
                    "type": "string",
                    "description": "此任务所支撑的父任务 ID（必填——任务应有归属）。查 show_task_tree_in_project 找合适的里程碑或下游任务作为父节点。若确实没有合适的父任务，才可省略并接受 warning。",
                },
                "existing_child_id": {
                    "type": "string",
                    "description": "已有的子任务 ID（可选）。传了则把新任务插在 parent_task_id 和 existing_child_id 之间（父→新→原子）：新节点成为 existing_child 的父（插其上方），existing_child 改挂到新节点下。仅用于往已有边里塞节点的改造场景；建全新顺链请勿用它，直接逐级 parent_task_id 追加即可，否则创建顺序需从叶到根倒着来、极易建反。须与 parent_task_id 同项目。",
                },
                "note": {
                    "type": "string",
                    "description": "任务描述/备注（可选）。适合记录小步骤、参考信息、注意事项等，避免为琐碎细节单独建任务节点。",
                },
                "priority": {
                    "type": "string",
                    "description": "优先级（可选）。high / medium / low。",
                    "enum": ["high", "medium", "low"],
                },
                "type": {
                    "type": "string",
                    "description": "任务类型（可选）。默认 task；milestone 为周~月级阶段目标。",
                    "enum": ["task", "milestone"],
                },
                "end_datetime": {
                    "type": "string",
                    "description": "截止/DDL（可选）。优先传带 Z 或 ±hh:mm 的 ISO 绝对时刻，如 2026-07-01T10:00:00Z；若用户明确给出无 offset 的墙钟，工具按该用户已保存的 IANA 时区转换。对应 FlowTask 的 enddatetime（勿与 startdatetime 混淆）。",
                },
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string", "description": "文件 URL（支持对话附件 COS 直链）"},
                            "name": {"type": "string", "description": "文件名"},
                        },
                        "required": ["url", "name"],
                    },
                    "description": "附件列表（可选）。handler 会将 URL 转存为持久链接再写入。",
                },
                "unorganized": {
                    "type": "boolean",
                    "description": "是否放入未整理区（可选）。仅当画布内确实无合适父节点且用户确认后才设 true。",
                },
            },
            "required": ["project_id", "title"],
        },
    },
}

TOOL_UPDATE_TASK = {
    "type": "function",
    "function": {
        "name": "update_task",
        "description": "更新一条已有任务的多字段。只改传入的，未传不变。done=true 时自动补 completed_time，done=false 清空；也可用 completed_time 指定/补记具体完成时间（可单独传，不必同时传 done）。可改 users（负责人，整体替换）；不可改 project_id（跨项目用 move_task_to_project）、不可改 creator（创建者锁死）。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "要更新的任务 ID（必填）。完整 UUID 或前 8 位十六进制前缀均可（全库唯一时）。",
                },
                "title": {
                    "type": "string",
                    "description": "新标题（可选）。",
                },
                "note": {
                    "type": "string",
                    "description": "新备注（可选）。",
                },
                "done": {
                    "type": "boolean",
                    "description": "完成状态（可选）。true 标记完成并自动记完成时间，false 重开（清空完成时间）。",
                },
                "completed_time": {
                    "type": "string",
                    "description": "完成时间（可选）。优先传带 Z 或 ±hh:mm 的 ISO 绝对时刻；若用户明确给出无 offset 的墙钟，工具按该用户已保存的 IANA 时区转换。用于补记/修正实际完成日期；可单独传（不必同时传 done），与 done=true 同传时以此为准（覆盖当前时间）。",
                },
                "acceptance_status": {
                    "type": "string",
                    "description": "验收状态（可选）。仅对已完成任务有意义：reviewing=待验收、done=完全完成、wasted=浪费/白干。标记任务完成时若已确认成果，可一并传 acceptance_status=done，否则默认停留在待验收。",
                    "enum": ["reviewing", "done", "wasted"],
                },
                "priority": {
                    "type": "string",
                    "description": "优先级（可选）。high / medium / low。",
                    "enum": ["high", "medium", "low"],
                },
                "end_datetime": {
                    "type": "string",
                    "description": "截止/DDL（可选）。优先传带 Z 或 ±hh:mm 的 ISO 绝对时刻；若用户明确给出无 offset 的墙钟，工具按该用户已保存的 IANA 时区转换。",
                },
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["url", "name"],
                    },
                    "description": "附件列表（可选）。传 files 整体替换附件列表。",
                },
                "users": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "负责人列表（可选）。user id 数组，传入即**整体替换**当前负责人（传空数组则清空）。用于改派任务给他人；不影响创建者（creator 锁死）。",
                },
            },
            "required": ["task_id"],
        },
    },
}

TOOL_MOVE_TASK_TO_PROJECT = {
    "type": "function",
    "function": {
        "name": "move_task_to_project",
        "description": "把任务（含子树）整体移到另一个项目下。源和目标都需是当前用户有权操作的项目。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "要移动的任务 ID（必填）。",
                },
                "target_project_id": {
                    "type": "string",
                    "description": "目标项目 ID（必填）。",
                },
            },
            "required": ["task_id", "target_project_id"],
        },
    },
}

TOOL_MOVE_TASK = {
    "type": "function",
    "function": {
        "name": "move_task",
        "description": "在**同一项目内**改挂任务的父节点，或让任务脱离父节点进入未整理区。整棵子树随之迁移——子任务挂在父的 childrenId 下，本工具只改本任务的 primaryParentId 与新旧父的 childrenId，子孙天然跟随，无需逐个搬。用法：parent_task_id 传新父任务 id → 把任务改挂到该父下（成为其新的直接子/前置）；留空或不传 → 脱父（解除父子关系，任务进入未整理区）。**跨项目移动请用 move_task_to_project**——本工具只在同项目内改父，目标父在别的项目会报错。防环：新父不能是任务自己或其子孙。移动前建议先 show_task_tree_in_project 看清结构。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "要移动的任务 ID（必填）。完整 UUID 或 8 位十六进制前缀均可（全库唯一时）。",
                },
                "parent_task_id": {
                    "type": "string",
                    "description": "新父任务 ID（可选）。传了则把任务改挂到该父下（须与任务同项目，且不能是任务自己或其子孙）；留空或不传表示脱父——解除父子关系、任务进入未整理区。",
                },
            },
            "required": ["task_id"],
        },
    },
}

TOOL_DELETE_TASK = {
    "type": "function",
    "function": {
        "name": "delete_task",
        "description": "删除指定任务，子任务保留；清理父引用后后代位置可能变化——破坏性操作，务必先确认影响范围并检查layoutImpact。默认软删（可恢复至 Last-deleted area）。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "要删除的任务 ID（必填）。",
                },
            },
            "required": ["task_id"],
        },
    },
}


# Public access boundary shared by read-only geometry tools.
assert_project_access = _assert_user_owns_project
load_owned_task = _load_owned_task


# Consumed by the registered geometry wrapper, before calling these handlers.
for _write_schema in (TOOL_CREATE_TASK, TOOL_UPDATE_TASK, TOOL_DELETE_TASK, TOOL_MOVE_TASK, TOOL_MOVE_TASK_TO_PROJECT):
    _layout_schema = cast(Dict[str, Any], _write_schema)
    _layout_schema['function']['parameters']['properties']['expected_layout_hashes'] = {
        'type': 'object', 'additionalProperties': {'type': 'string'},
        'description': '预览后的 project_id → baseHash；有变化拒绝写入。跨项目提供源与目标两项。'}
