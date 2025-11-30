"""
FlowTask 工具实现
"""
import json
from datetime import datetime
from typing import Optional, List
import logging

from tools.flowtask.client import get_tasks_from_flowtask, get_projects_from_flowtask
from tools.utils import truncate_tool_output

logger = logging.getLogger(__name__)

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

