"""记忆管家的阶段策略 —— 「这一轮要检查哪几层记忆，按什么顺序」。

四层记忆按**时间尺度**排列，不是四个平行的桶：

    conversation → day → recent → long
    这次对话      今天    近几天    可复用很久

顺序是语义的一部分
------------------

每层的提示词都引用前后文（「第 1 步」「与后两步分工」「今天偏『今天内』，近期偏
『跨日仍在窗口内』」），并且靠前的层先落盘、靠后的层能看见前面写了什么。乱序执行
会让这些话全部对不上 —— 模型收到一份自相矛盾的指令，而没有任何报错。

所以阶段序列**总是按管线顺序规范化**，不采纳调用方给的顺序。今天唯一的调用者
（阶段路由）本来就只产出前缀，规范化对它是恒等变换；但这个不变量此前只存在于调用者
的实现里，函数签名上是一个任意的 ``List[str]``。放在这里就变成了强制的。
"""
from __future__ import annotations

from typing import Any, Iterable, List, Optional, Tuple

PHASE_ORDER: Tuple[str, ...] = ("conversation", "day", "recent", "long")
"""按时间尺度从近到远。索引即「第几步」，提示词里的步骤号与此一致。"""


def canonical_phase_sequence(requested: Optional[Iterable[Any]]) -> Tuple[str, ...]:
    """把调用方要的阶段整理成合法序列。

    - ``None`` —— 没指定，跑全套；
    - 认不出的名字丢弃（模型可能编出 ``memory`` / ``long_term`` 这类）；
    - 去重；
    - **按管线顺序重排**，不采纳调用方的顺序；
    - 全都不认识 → 空序列，即本轮不跑（而不是回退到跑全套 —— 那会把一次解析失败
      变成一次完整的、可能多花几次 LLM 调用的写入流程）。
    """
    if requested is None:
        return PHASE_ORDER
    wanted = {
        s for s in (str(p or "").strip().lower() for p in requested) if s in PHASE_ORDER
    }
    return tuple(p for p in PHASE_ORDER if p in wanted)


def phase_index(phase: str) -> int:
    """阶段在管线中的位置；不认识返回 -1。"""
    try:
        return PHASE_ORDER.index((phase or "").strip().lower())
    except ValueError:
        return -1


def capacity_note(*, used: int, cap: int) -> str:
    """注入 phase 提示的容量说明。

    在**写入前**就让管家看见余量，而不是等写入被拒了再学 —— 一次被拒就是一次白花的
    LLM 调用，而且模型往往会换个措辞重试同样超限的内容。
    """
    return (
        f"\n\n【本层容量（务必遵守）】上限 {cap} 字符，当前已用约 {used}，"
        f"剩余约 {max(0, cap - used)}。本层**不再自动截断**：写入后总长超过上限会被直接拒绝。"
        "若已接近或超过上限，必须**先删除已过时/重复条目、合并同类项**腾出空间，"
        "再写新内容；宁可让本层稳定收敛，也不要靠无限追加堆到撑满。"
    )


# ── 一轮之后该做什么 ────────────────────────────────────────────────────────

EXECUTE = "execute"
"""模型给了工具调用 —— 执行它们。"""

NUDGE = "nudge"
"""模型只回了文字 —— 提醒它本步必须以工具收尾，再给一次机会。"""

STOP = "stop"
"""收不到有效动作了 —— 结束本阶段，不再耗调用。"""


def turn_action(*, has_tool_calls: bool, already_nudged: bool) -> str:
    """一轮 LLM 回复之后该做什么。

    只提醒**一次**：模型第二次仍然只回文字，说明它理解不了这个要求，再问一遍只是
    多花一次调用。记忆管家跑在用户看不见的后台，多余的重试没人会喊停。
    """
    if has_tool_calls:
        return EXECUTE
    return NUDGE if not already_nudged else STOP


NO_TOOLS_NUDGE = (
    "【系统提示】本步尚未调用任何工具。"
    "若无须写入本层记忆，请调用 memory_steward_done 结束本步；"
    "若要改文件须先 memory_read_file 再 memory_apply_edit。"
    "不要仅回复纯文字。"
)


__all__ = [
    "PHASE_ORDER",
    "canonical_phase_sequence",
    "phase_index",
    "capacity_note",
    "EXECUTE",
    "NUDGE",
    "STOP",
    "turn_action",
    "NO_TOOLS_NUDGE",
]
