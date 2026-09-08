"""
工具输出处理工具
用于限制工具输出的长度，避免 prompt token 爆炸
"""
import json
from typing import Any, Dict, List, cast

# 最大输出长度（字符数）。任务树（show_task_tree_in_project）等单项目即可达 1.3 万+ 字符，5000 会截断正文。
MAX_TOOL_OUTPUT_LENGTH = 20000

# 超限时保留的开头预览长度（字符）。保证 LLM 与工具卡片总能拿到真实数据，而不是空壳。
PREVIEW_HEAD_LENGTH = 12000

# 通用截断提示（跨 flowdoc/flowtask/cocoder/navigation/general/github 各域，不含任何域专有措辞）。
_TRUNCATE_HINT = "输出过长已截断（保留开头预览）；可通过分页参数 per_page/page、缩小查询范围等减少返回量。"


def _head_preview(result_str: str) -> str:
    """取原始 JSON 串的开头做预览，并附清晰的截断标记（原样文本，不重新解析）。"""
    head = result_str[:PREVIEW_HEAD_LENGTH]
    return f"{head}\n...[TRUNCATED: showing first {PREVIEW_HEAD_LENGTH} of {len(result_str)} chars]"


def truncate_tool_output(result: Any) -> Dict[str, Any]:
    """
    截断工具输出，如果超过限制则只返回统计信息
    
    Args:
        result: 工具返回的原始结果
    
    Returns:
        dict: 处理后的结果，包含 success, truncated, summary 等字段
    """
    # 如果 result 已经是字典格式
    if isinstance(result, dict):
        result_d = cast(Dict[str, Any], result)
        # 检查是否已经有 success 字段（说明是工具返回的标准格式）
        if "success" in result_d:
            # 如果是错误结果，直接返回（不截断错误信息）
            if not result_d.get("success", True):
                return result_d

            # 计算整个结果的 JSON 长度
            result_str = json.dumps(result_d, ensure_ascii=False)

            if len(result_str) <= MAX_TOOL_OUTPUT_LENGTH:
                return result_d

            # 超过限制，需要截断：保留开头预览（真实数据），而不是丢掉整个 payload
            truncated_result: Dict[str, Any] = {
                "success": result_d.get("success", True),
                "truncated": True,
                "message": result_d.get("message", ""),
                "summary": _generate_summary(result_d),
                "preview": _head_preview(result_str),
                "original_length": len(result_str),
                "max_length": MAX_TOOL_OUTPUT_LENGTH,
                "hint": _TRUNCATE_HINT,
            }

            # 保留一些关键字段
            if "count" in result_d:
                truncated_result["count"] = result_d["count"]
            if "done_count" in result_d:
                truncated_result["done_count"] = result_d["done_count"]
            if "not_done_count" in result_d:
                truncated_result["not_done_count"] = result_d["not_done_count"]
            if "filters_applied" in result_d:
                truncated_result["filters_applied"] = result_d["filters_applied"]

            return truncated_result
        else:
            # 不是标准格式，检查长度
            result_str = json.dumps(result_d, ensure_ascii=False)
            if len(result_str) <= MAX_TOOL_OUTPUT_LENGTH:
                return result_d
            else:
                return {
                    "success": True,
                    "truncated": True,
                    "summary": f"返回了字典类型的数据，内容过长（{len(result_str)} 字符）",
                    "preview": _head_preview(result_str),
                    "original_length": len(result_str),
                    "max_length": MAX_TOOL_OUTPUT_LENGTH,
                    "hint": _TRUNCATE_HINT,
                }
    else:
        # 不是字典，转换为字典格式
        result_str = json.dumps(result, ensure_ascii=False)
        if len(result_str) <= MAX_TOOL_OUTPUT_LENGTH:
            return {
                "success": True,
                "result": result
            }
        else:
            return {
                "success": True,
                "truncated": True,
                "summary": f"返回了 {type(result).__name__} 类型的数据，内容过长（{len(result_str)} 字符）",
                "preview": _head_preview(result_str),
                "original_length": len(result_str),
                "max_length": MAX_TOOL_OUTPUT_LENGTH,
                "hint": _TRUNCATE_HINT,
            }

def _generate_summary(result: Dict[str, Any]) -> str:
    """
    生成结果摘要
    
    Args:
        result: 工具返回的结果字典
    
    Returns:
        str: 摘要信息
    """
    summary_parts: List[str] = []

    # 处理任务列表
    if "tasks" in result and isinstance(result["tasks"], list):
        tasks = cast(List[Any], result["tasks"])
        summary_parts.append(f"共找到 {len(tasks)} 个任务")
        
        # 统计信息
        if "done_count" in result and "not_done_count" in result:
            summary_parts.append(f"已完成: {result['done_count']}, 未完成: {result['not_done_count']}")
        
        # 显示前几个任务的简要信息
        if tasks:
            summary_parts.append("\n前几个任务示例:")
            for i, task in enumerate(tasks[:5], 1):
                task_id: Any = task.get("id", "N/A")
                title: Any = task.get("title", "无标题")[:50]
                done = "✓" if task.get("done", False) else "○"
                summary_parts.append(f"  {i}. [{done}] {task_id}: {title}")
            
            if len(tasks) > 5:
                summary_parts.append(f"  ... 还有 {len(tasks) - 5} 个任务未显示")
    
    # 处理项目列表
    elif "projects" in result and isinstance(result["projects"], list):
        projects = cast(List[Any], result["projects"])
        summary_parts.append(f"共找到 {len(projects)} 个项目")
        if projects:
            summary_parts.append("\n项目列表:")
            for i, project in enumerate(projects[:10], 1):
                project_id: Any = project.get("id", "N/A")
                name: Any = project.get("name", "无名称")[:50]
                summary_parts.append(f"  {i}. {project_id}: {name}")
            if len(projects) > 10:
                summary_parts.append(f"  ... 还有 {len(projects) - 10} 个项目未显示")
    
    # 处理其他列表
    elif isinstance(result.get("result"), list):
        items = cast(List[Any], result["result"])
        summary_parts.append(f"共返回 {len(items)} 条数据")
        if items:
            summary_parts.append("\n前几条数据示例:")
            for i, item in enumerate(items[:5], 1):
                item_str = str(item)[:100]
                summary_parts.append(f"  {i}. {item_str}")
            if len(items) > 5:
                summary_parts.append(f"  ... 还有 {len(items) - 5} 条数据未显示")
    
    # 处理消息
    if "message" in result:
        summary_parts.insert(0, result["message"])
    
    # 如果没有生成任何摘要，使用默认摘要
    if not summary_parts:
        summary_parts.append("数据内容过长，已自动截断")
    
    return "\n".join(summary_parts)

