"""记忆工具的准入判定 —— 「这一步允许动哪一层」。

管家分四步走，每步只该动自己那一层：第 2 步（day）不能去改长期主干，第 1 步（对话
印象）连文件都不该碰。约束不靠提示词自觉 —— 提示词说服不了一个决心跑偏的模型，
每次工具调用都在这里过一遍。

为什么必须是白名单
------------------

写错层的后果不是报错，是**信息进错了地方并长期留在那里**：今天的琐事写进 MEMORY.md
主干，此后每一轮对话都带着它；反过来，一条重要的长期偏好写进当天的 day 文件，
过几天就随日文件淡出了。两种都不会有人当场发现。

所以判据是「这一步明确允许什么」，不是「这一步禁止什么」—— 新增一层记忆时，
白名单里没提到它就自动是禁止的，而黑名单会默认放行。

加密 agent 的额外一道
--------------------

见 :func:`encryption_refusal`：这道守卫防的是一次已经发生过的事故，且必须 fail-closed。
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, FrozenSet, Optional, Set

LoadAgentRecordFn = Callable[[Any, str, str], Optional[Dict[str, Any]]]
ActiveKAgentFn = Callable[[], Optional[bytes]]

PHASE_ALLOWED_TARGETS: Dict[str, Set[str]] = {
    "conversation": set(),      # 对话印象步不碰文件层
    "day": {"day"},
    "recent": {"recent"},
    "long": {"long"},
}
"""每一步允许读写的记忆层。白名单 —— 没列出的一律拒绝。"""

CONVERSATION_PHASE_TOOLS = frozenset({"update_conversation_impression", "memory_steward_done"})
FILE_PHASE_TOOLS = frozenset({"memory_read_file", "memory_apply_edit", "memory_steward_done"})


def tools_for_phase(phase: str) -> FrozenSet[str]:
    """该步暴露给模型的工具名。

    不该用的工具**不出现在工具表里**，而不是出现了再拒绝 —— 后者等于邀请模型去试，
    每次试都是一轮白花的调用。这里的拒绝只是第二道：模型可能沿用上一步的工具名。
    """
    return CONVERSATION_PHASE_TOOLS if phase == "conversation" else FILE_PHASE_TOOLS


def allowed_targets(phase: str) -> Set[str]:
    return set(PHASE_ALLOWED_TARGETS.get((phase or "").strip().lower(), ()))


def target_allowed(phase: str, target: str) -> bool:
    return (target or "").strip().lower() in allowed_targets(phase)


# ── 拒绝 ─────────────────────────────────────────────────────────────────────

def _refusal(error: str, **extra: Any) -> str:
    return json.dumps({"ok": False, "error": error, **extra}, ensure_ascii=False)


def conversation_phase_file_refusal(tool_name: str) -> str:
    """第 1 步用了文件类工具。"""
    if tool_name == "memory_apply_edit":
        return _refusal("本步（对话印象）不允许 memory_apply_edit")
    return _refusal(
        "本步（对话印象）不允许读取文件类记忆，"
        "请用 update_conversation_impression 或 memory_steward_done"
    )


def wrong_target_refusal(phase: str, target: Any) -> str:
    """动了不属于本步的记忆层。把允许集合报出来，模型下一轮就能自己纠正。"""
    return _refusal(f"本步仅允许 target∈{sorted(allowed_targets(phase))}，当前为 {target!r}")


def encryption_block_reason(
    r: Any, uid: str, aid: str, *, load_agent_record: LoadAgentRecordFn, active_kagent: ActiveKAgentFn
) -> Optional[str]:
    """加密 agent 缺 K_agent 时不许动记忆；返回拒绝理由，可以动则返回 ``None``。

    **这道守卫防的是一次真实发生过的事故**（2026-05-21，一个 28KB 的长期记忆被抹掉）。
    机制是这样的：解不了密时读取返回空字符串 → 模型看到空文件 → 用
    ``old_string=""`` 走「首次写入」语义 → 真实密文被一段新写的短文本顶掉。
    整个过程每一步都返回成功，而原文已经没了。

    **必须 fail-closed。** 判定不出加密状态时（Redis 抖动、record 读失败、延迟导入
    异常）一律拒绝，而不是放行：

    - 拒绝的代价：这一轮不写记忆，下一轮照写；
    - 放行的代价：可能重演上述事故，且不可恢复。

    steward 与 dream 各自有一份写法相同的守卫，此前**两处都是** ``except Exception:
    pass`` —— 判定失败即放行，恰好是反的。现在两处共用本函数，方向只需在这里保证一次。
    """
    try:
        rec = load_agent_record(r, uid, aid)
        encrypted = bool(rec.get("encrypted")) if rec else False
        has_key = active_kagent() is not None
    except Exception as e:
        return (
            f"无法确认 agent {aid!r} 的加密状态（{e}），出于谨慎拒绝本次记忆读写。"
            "判定不出来时放行可能用「首次写入」顶掉真实加密 memory，代价不可恢复；"
            "本轮跳过记忆写入即可，下一轮会重试。"
        )
    if encrypted and not has_key:
        return (
            f"encrypted agent {aid!r} 的 memory 读写拒绝：本请求 K_agent 不在 "
            "contextvar（client 没传 k_agent_wire 或派生失败），强写会用首次写入"
            "模式顶掉真实加密 memory。请确认 chat_v2 body 带 k_agent_wire 后重试。"
        )
    return None


def encryption_refusal(
    r: Any, uid: str, aid: str, *, load_agent_record: LoadAgentRecordFn, active_kagent: ActiveKAgentFn
) -> Optional[str]:
    """:func:`encryption_block_reason` 的 tool 通道形态（JSON 字符串）。"""
    reason = encryption_block_reason(
        r, uid, aid, load_agent_record=load_agent_record, active_kagent=active_kagent
    )
    return None if reason is None else _refusal(reason)


__all__ = [
    "PHASE_ALLOWED_TARGETS",
    "CONVERSATION_PHASE_TOOLS",
    "FILE_PHASE_TOOLS",
    "tools_for_phase",
    "allowed_targets",
    "target_allowed",
    "conversation_phase_file_refusal",
    "wrong_target_refusal",
    "encryption_block_reason",
    "encryption_refusal",
]
