"""工具参数里的**服务端内部键**（``__`` 前缀）—— 剥离逻辑只此一份。

这些键（``__double_check_approved`` = 用户已放行敏感命令、``__resume_no_new_request``
= 挂起续起）只该由服务端在用户批准后注入。它们有两个入口，两个都得堵：

1. **模型生成的 tool_call 参数** —— 聊天路径，``flops_runner._stage_tool_slot`` 在
   staging 入口剥（模型能自带就等于自批准）；
2. **直连 HTTP 端点调用方自带的参数** —— 工具测试页 / Cocoder，``server.py`` 的
   ``_sanitize_direct_exec_arguments`` 在入口剥。

安全相关的不变量只留一份实现：两处各写一遍迟早漂移，而漂移掉的那个方向就是绕过。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

#: 以此前缀开头的参数键一律视为服务端内部标志。
INTERNAL_TOOL_ARG_PREFIX = "__"


def strip_internal_tool_args(arguments: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """剥掉 ``__`` 前缀键，返回 ``(清洗后的参数, 被剥的 key 列表)``。

    无命中时原样返回**同一个对象**（调用方可据此判断要不要回写落库）。
    日志留给调用方打 —— 两侧上下文不同（聊天侧记 ``tool_name``，HTTP 侧记
    ``context`` / ``user_id``），而且**一律只记 key 名不记 value**：这里的 value 可能
    很长，也可能本身就是敏感内容。
    """
    stripped = [k for k in arguments if k.startswith(INTERNAL_TOOL_ARG_PREFIX)]
    if not stripped:
        return arguments, []
    return (
        {k: v for k, v in arguments.items() if not k.startswith(INTERNAL_TOOL_ARG_PREFIX)},
        stripped,
    )


__all__ = ["INTERNAL_TOOL_ARG_PREFIX", "strip_internal_tool_args"]
