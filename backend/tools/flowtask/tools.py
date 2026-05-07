"""
FlowTask 工具实现
"""
import json
import unicodedata
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Optional, List, Dict, Set, Tuple
import logging

from tools.flowtask.client import get_tasks_from_flowtask, get_projects_from_flowtask
from common.output_truncate import truncate_tool_output

logger = logging.getLogger(__name__)


def _sanitize_one_line(text: str, max_len: int = 100) -> str:
    if not text:
        return ""
    s = " ".join(str(text).split())
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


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
        seq = raw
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
    """ISO 时间缩成一行可读形式；空则 —。"""
    if raw is None:
        return "—"
    s = str(raw).strip()
    if not s:
        return "—"
    s = s.replace("Z", "").replace("z", "")
    s = s.replace("T", " ", 1)
    if "." in s:
        s = s.split(".", 1)[0]
    return s[:19] if len(s) > 19 else s


def _format_one_task_tree_field(task: dict, field: str) -> str:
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
        if isinstance(v, list) and len(v) > 0:
            return ",".join(str(x) for x in v[:8])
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


def _task_tree_optional_segment(task: dict, field: str) -> Optional[str]:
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


def _task_tree_extra_suffix(task: dict, include_fields: List[str]) -> str:
    if not include_fields:
        return ""
    parts: List[str] = []
    for f in include_fields:
        seg = _task_tree_optional_segment(task, f)
        if seg:
            parts.append(seg)
    return " | " + " | ".join(parts) if parts else ""


def _task_tree_label(
    task: dict,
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

    def sort_key(s: str) -> Tuple:
        t = unicodedata.normalize("NFC", s).casefold()
        return tuple(ord(ch) for ch in t)

    return min(ids, key=sort_key)


def _child_to_parents_map(by_id: Dict[str, dict]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = defaultdict(list)
    for t in by_id.values():
        pid = str(t.get("id"))
        for cid in t.get("childrenId") or []:
            cs = str(cid)
            if cs in by_id:
                out[cs].append(pid)
    return out


def _resolve_primary_parent(
    task_id: str,
    task: dict,
    child_to_parents: Dict[str, List[str]],
    by_id: Dict[str, dict],
) -> Optional[str]:
    """
    与 FlowTask convertTasksToGraph 中主父选择一致：
    - 若 primaryParentId 在「从 childrenId 反推的 parents」中，用 primaryParentId；
    - 否则若有多父，用 minStr(parents)；
    - 若无父边但 primaryParentId 指向本项目内节点，宽松视为该父（修复仅一端维护的数据）。
    """
    raw_parents = child_to_parents.get(task_id, [])
    parents_in_project = list(dict.fromkeys(p for p in raw_parents if p in by_id))
    explicit = _normalize_task_id(task.get("primaryParentId"))

    if explicit and explicit in parents_in_project:
        return explicit
    if parents_in_project:
        return _min_str_unicode(parents_in_project)
    if explicit and explicit in by_id:
        return explicit
    return None


def _break_primary_parent_cycles(primary: Dict[str, Optional[str]], all_ids: Set[str]) -> None:
    """主父链成环时，将环上节点的主父清空，避免无法定根。"""
    for start in all_ids:
        path: List[str] = []
        cur: Optional[str] = start
        while cur is not None and cur in all_ids:
            if cur in path:
                i = path.index(cur)
                for nid in path[i:]:
                    primary[nid] = None
                break
            path.append(cur)
            cur = primary.get(cur)


def _task_type_milestone_like(task: dict) -> bool:
    """与 FlowTask edgeStateUtils.taskTypeMilestoneLike 一致（可折叠节点类型）。"""
    t = str(task.get("type") or "").strip()
    return t in (
        "milestone",
        "chore_area",
        "periodic_group",
        "periodic_area",
    )


def _descendants_set_via_children_id(root_id: str, by_id: Dict[str, dict]) -> Set[str]:
    """
    从 root 沿各任务 childrenId 向下遍历，收集可达子节点 id（不含 root）。
    与 FlowChart getDescendantIds（按节点 children 边）一致。
    """
    root = by_id.get(root_id)
    if not root:
        return set()
    result: Set[str] = set()
    stack: List[str] = [
        str(c) for c in (root.get("childrenId") or []) if str(c) in by_id
    ]
    while stack:
        cid = stack.pop()
        if cid in result:
            continue
        result.add(cid)
        child = by_id.get(cid)
        if not child:
            continue
        for c2 in child.get("childrenId") or []:
            s2 = str(c2)
            if s2 in by_id and s2 not in result:
                stack.append(s2)
    return result


def _hidden_ids_for_collapsed_milestones(by_id: Dict[str, dict]) -> Set[str]:
    """所有「可折叠且已折叠」的里程碑类节点，其 childrenId 子图内节点均不在树中展开（与 Web 一致）。"""
    hidden: Set[str] = set()
    for t in by_id.values():
        if not _milestone_collapsed_fold(t):
            continue
        tid = str(t.get("id"))
        hidden.update(_descendants_set_via_children_id(tid, by_id))
    return hidden


def _milestone_collapsed_fold(task: dict) -> bool:
    return (
        _task_type_milestone_like(task)
        and bool(task.get("collapsible"))
        and bool(task.get("collapsed"))
    )


def _sort_children_like_flowchart(
    parent_id: str,
    children: List[dict],
    by_id: Dict[str, dict],
) -> List[dict]:
    """子节点顺序优先沿用父任务 childrenId 中的出现顺序。"""
    parent = by_id.get(parent_id)
    order: Dict[str, int] = {}
    if parent:
        for i, cid in enumerate(parent.get("childrenId") or []):
            cs = str(cid)
            if cs not in order:
                order[cs] = i

    def key_fn(t: dict) -> Tuple:
        tid = str(t.get("id"))
        return (order.get(tid, 10**9), _sanitize_one_line(t.get("title") or ""), tid)

    return sorted(children, key=key_fn)


def build_task_tree_lines(
    tasks: List[dict],
    root_caption: str,
    *,
    short_task_ids: bool = True,
    include_task_fields: Optional[List[str]] = None,
) -> Tuple[List[str], Dict[str, object]]:
    """
    按 FlowTask 主父（primaryParentId + childrenId 反推的 parents，与 minStr 规则）
    生成类似 Unix `tree` 的文本行；多父时只展开主父链，与画布层级一致。
    可折叠且已折叠的里程碑类节点：不展开子树，仅输出一行「共 N 条子内容已折叠」（与 Web 画布折叠一致）。
    include_task_fields：每项任务行末尾追加的额外字段（顺序与列表一致），见 TASK_TREE_EXTRA_FIELD_LABELS。
    """
    fields = list(include_task_fields or [])
    by_id: Dict[str, dict] = {}
    for t in tasks:
        tid = t.get("id")
        if tid is not None:
            by_id[str(tid)] = t

    child_to_parents = _child_to_parents_map(by_id)

    primary: Dict[str, Optional[str]] = {}
    for tid, t in by_id.items():
        primary[tid] = _resolve_primary_parent(tid, t, child_to_parents, by_id)

    _break_primary_parent_cycles(primary, set(by_id.keys()))

    children_of: Dict[str, List[dict]] = defaultdict(list)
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

    roots.sort(key=lambda x: (_sanitize_one_line(x.get("title") or ""), str(x.get("id"))))

    lines: List[str] = [root_caption]
    placed: Set[str] = set()

    def walk_children(parent_tasks: List[dict], prefix: str) -> None:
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
        rows = []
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
        result = {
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
):
    """
    获取某项目下全部任务，并格式化为 tree 风格文本。
    full_task_ids 为 True 时在树中输出完整任务 UUID，否则默认仅 8 位十六进制缩写。
    include_task_fields：要在每行任务后附加展示的字段名列表（多选），合法键见 TASK_TREE_EXTRA_FIELD_LABELS。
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
        if not isinstance(tasks, list):
            tasks = []

        # 旧版 FlowTaskServer 在同时传 project_id + user_id 时会错误并集用户所有项目；此处再筛一层保证树只属于本项目
        tasks = [
            t
            for t in tasks
            if isinstance(t, dict)
            and str(t.get("project_id") or "").strip() == project_id
        ]

        inc_fields = normalize_include_task_fields(include_task_fields)
        tree_lines, meta = build_task_tree_lines(
            tasks,
            project_title,
            short_task_ids=not full_task_ids,
            include_task_fields=inc_fields,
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

def parse_datetime(dt_str: str) -> Optional[datetime]:
    """解析日期时间字符串"""
    if not dt_str:
        return None
    
    # 处理 None 或非字符串类型
    if not isinstance(dt_str, str):
        dt_str = str(dt_str)
    
    # 去除首尾空格
    dt_str = dt_str.strip()
    if not dt_str:
        return None
    
    try:
        # 处理 Z 后缀（UTC 时区标识）
        # 先移除 Z 后缀，因为 strptime 不支持 Z
        if dt_str.endswith('Z'):
            dt_str = dt_str[:-1]
        
        # 尝试多种格式（按常见程度排序）
        formats = [
            "%Y-%m-%dT%H:%M:%S.%f",      # ISO 格式带微秒: 2025-12-01T10:30:45.123456
            "%Y-%m-%dT%H:%M:%S",         # ISO 格式: 2025-12-01T10:30:45
            "%Y-%m-%d %H:%M:%S",         # 空格分隔: 2025-12-01 10:30:45
            "%Y-%m-%d",                  # 仅日期: 2025-12-01
            "%Y-%m-%dT%H:%M:%S.%f+00:00", # ISO 格式带时区: 2025-12-01T10:30:45.123456+00:00
            "%Y-%m-%dT%H:%M:%S+00:00",    # ISO 格式带时区: 2025-12-01T10:30:45+00:00
        ]
        
        for fmt in formats:
            try:
                parsed = datetime.strptime(dt_str, fmt)
                logger.debug(f"成功解析日期: {dt_str} -> {parsed} (格式: {fmt})")
                return parsed
            except ValueError:
                continue
        
        logger.warning(f"无法解析日期格式: {dt_str}")
        return None
    except Exception as e:
        logger.warning(f"解析日期时间失败: {dt_str}, 错误: {e}")
        return None

def filter_tasks_by_date(tasks: List[dict], year: Optional[int] = None, month: Optional[int] = None, day: Optional[int] = None, date_field: str = "createddatetime") -> List[dict]:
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
    
    filtered = []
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
        dt = parse_datetime(dt_str)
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

def filter_tasks_by_done_status(tasks: List[dict], done: Optional[bool] = None) -> List[dict]:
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
        
        # 智能选择 date_field：如果查询今天或未来日期且使用默认值，自动使用 enddatetime
        original_date_field = date_field
        if year is not None and date_field == "createddatetime":
            from datetime import datetime as dt
            today = dt.now()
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
            tasks = filter_tasks_by_date(tasks, year, month, day, date_field)
        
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
                alt_tasks = filter_tasks_by_date(all_tasks, year, month, day, alt_field)
                if done is not None:
                    alt_tasks = filter_tasks_by_done_status(alt_tasks, done)
                if alt_tasks:
                    logger.info(f"使用 {date_field} 未找到任务，但使用 {alt_field} 找到 {len(alt_tasks)} 个任务，切换到 {alt_field}")
                    tasks = alt_tasks
                    date_field = alt_field
                    break
        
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

