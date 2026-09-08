"""敏感命令二次确认：决策与结果文案（纯逻辑部分）。

从 chat_stream 驱动闭包里 145 行的 ``_k_safety_prepare`` 拆出。原先"判断走哪条路"
与"执行副作用（重跑工具 / 写 Redis / 起轮询）"糅在一起，导致这条安全链路没法单测 ——
而它恰恰是 2026-07-21 flip 时整个失效过的那条（requires_double_check 被当普通结果
回喂模型，确认卡永不弹出）。

这里只放纯函数：抽取命令上下文、归一化审核结论、生成四种终态结果（含给 agent 的
行为指引文案）。副作用留在调用方。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple, cast

# 审核结论（来自 review_sensitive_local_command）
DECISION_NEED_CONFIRM = "need_confirm_after_warning"   # 要用户点确认卡
DECISION_WITHDRAW = "withdraw_and_rethink"             # 审核退回：换做法，不弹窗
DECISION_DANGEROUS = "dangerous_without_confirm"       # 直接拒绝

# 「若目标在工作区 tmp/ 下可改 cwd 绕过审核」—— 拒绝/超时都给这条出路，避免 agent 干等
_TMP_ESCAPE_HINT = "若操作目标位于工作区 tmp/ 子目录下，可将 cwd 改为 tmp/... 以绕过安全审核。"


def extract_command_and_cwd(
    result: Dict[str, Any], parsed_args: Dict[str, Any]
) -> Tuple[str, str]:
    """取待审核的命令与工作目录：优先用工具返回的实测值，回退到调用参数。

    工具返回值优先是有原因的：执行端会把相对路径解析成绝对路径、把 shell 别名展开，
    拿参数里的原始串去审核可能审的不是真正要跑的东西。
    """
    command = str(result.get("command") or parsed_args.get("command") or "").strip()
    cwd = str(result.get("cwd") or parsed_args.get("cwd") or "").strip()
    return command, cwd


def build_delete_review_context(
    tool_name: str, result: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """local_delete 专属的审核上下文（删除目标 + 预检统计）。

    审核员看到"要删什么、涉及多少文件"才能判断严重性；其它工具无此上下文，返 None。
    空值字段一律剔除，避免给审核员喂一堆 null。
    """
    if tool_name != "local_delete":
        return None
    stats = result.get("preflight_stats")
    ctx: Dict[str, Any] = {
        "operation": "local_delete",
        "delete_target": result.get("delete_target") or result.get("path"),
        "description": result.get("description"),
        "preflight_stats": stats if isinstance(stats, dict) else None,
    }
    ctx = {k: v for k, v in ctx.items() if v is not None and v != ""}
    return ctx or None


def normalize_review_decision(review: Any) -> str:
    """审核结论归一化；缺失 / 形态不对一律按"要用户确认"处理（fail-safe）。"""
    if isinstance(review, dict):
        review = cast(Dict[str, Any], review)
        decision = str(review.get("decision") or "").strip()
        if decision:
            return decision
    return DECISION_NEED_CONFIRM


def rejected_result(review: Any) -> Dict[str, Any]:
    """用户点了「禁止」—— 明确拒绝，agent 不得重试。"""
    return {
        "success": False,
        "error": "用户拒绝执行敏感命令",
        "safety_review": review,
        "review_status": "rejected",
        "agent_hint": (
            "用户已主动点击「禁止」，这是明确的拒绝指令。"
            "**禁止重试此操作**，请告知用户操作已取消，可询问是否有替代方案。"
            + _TMP_ESCAPE_HINT
        ),
    }


def timeout_result(review: Any, status: str = "timeout") -> Dict[str, Any]:
    """确认超时 / 失效 —— 关键是告诉 agent：这不等于用户拒绝。"""
    return {
        "success": False,
        "error": "敏感命令确认超时，已阻止执行",
        "safety_review": review,
        "review_status": status,
        "agent_hint": (
            "确认超时：用户未在规定时间内点击确认卡，**不代表用户主动拒绝**。"
            "请向用户说明情况，询问是否需要继续；必要时可重新发起。"
            + _TMP_ESCAPE_HINT
        ),
    }


def withdraw_and_rethink_result(review: Dict[str, Any]) -> Dict[str, Any]:
    """审核判定应换个做法 —— 不弹窗、不是用户拒绝，agent 要按 next_actions 调整。"""
    suggestion = (
        str(review.get("rethink_suggestion") or "").strip()
        or str(review.get("advice") or "").strip()
    )
    return {
        "success": False,
        "withdraw_and_rethink": True,
        "error": "安全审核退回了这次操作：当前做法有更稳妥的替代，请按 next_actions 调整后再继续。",
        "safety_review": review,
        "agent_hint": (
            "安全审核判定本次操作应退回重想（withdraw_and_rethink），**这不是用户拒绝、无需弹窗**。"
            "请按 next_actions 的纠正方向调整——可换更稳妥的做法，或先核实范围再重试原动作；"
            "不要原样重试。若该操作确属灾难性且无任何安全替代，则放弃执行并直接向用户说明。"
        ),
        "next_actions": suggestion,
    }


def still_blocked_result(review: Any) -> Dict[str, Any]:
    """已带 __double_check_approved 重跑，执行端仍要求审核 —— 按拒绝处理，防死循环。"""
    return {
        "success": False,
        "error": "Double-check approved but local executor still requires review; command blocked.",
        "safety_review": review,
    }


def resolve_decision_payload(status: str, review: Any) -> Optional[Dict[str, Any]]:
    """用户在确认卡上的选择 → 终态结果；``approved`` 返 None（调用方负责重跑工具）。"""
    if status == "approved":
        return None
    if status == "rejected":
        return rejected_result(review)
    return timeout_result(review, status=status or "timeout")
