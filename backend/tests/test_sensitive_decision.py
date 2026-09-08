"""sensitive_decision 单测 —— 安全链路的决策与文案。

这条链路 2026-07-21 flip 时整个失效过（requires_double_check 被当普通结果回喂模型，
确认卡永不弹出），而当时没有任何测试会响。决策与文案拆成纯函数后，下面这些约束
变成断言：fail-safe 默认走确认、拒绝要禁止重试、超时**不等于**拒绝、退回重想不弹窗。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.sensitive import decision as S  # noqa: E402

REVIEW = {"decision": S.DECISION_NEED_CONFIRM, "reason": "rm -rf 高危"}


def test_command_prefers_tool_result_over_args():
    # 执行端会把相对路径解析成绝对路径，审核必须审真正要跑的东西
    cmd, cwd = S.extract_command_and_cwd(
        {"command": "rm -rf /abs/x", "cwd": "/abs"}, {"command": "rm -rf x", "cwd": "."}
    )
    assert cmd == "rm -rf /abs/x" and cwd == "/abs"
    print("test_command_prefers_tool_result_over_args OK")


def test_command_falls_back_to_args():
    cmd, cwd = S.extract_command_and_cwd({}, {"command": " ls ", "cwd": " /tmp "})
    assert cmd == "ls" and cwd == "/tmp"          # 顺带 strip
    assert S.extract_command_and_cwd({}, {}) == ("", "")
    print("test_command_falls_back_to_args OK")


def test_delete_context_only_for_local_delete():
    assert S.build_delete_review_context("local_exec_command", {"path": "/x"}) is None
    ctx = S.build_delete_review_context(
        "local_delete", {"delete_target": "/data", "preflight_stats": {"files": 12}}
    )
    assert ctx["operation"] == "local_delete"
    assert ctx["delete_target"] == "/data"
    assert ctx["preflight_stats"] == {"files": 12}
    print("test_delete_context_only_for_local_delete OK")


def test_delete_context_drops_empty_fields():
    ctx = S.build_delete_review_context(
        "local_delete", {"path": "/p", "description": "", "preflight_stats": "not-a-dict"}
    )
    assert ctx == {"operation": "local_delete", "delete_target": "/p"}
    print("test_delete_context_drops_empty_fields OK")


def test_normalize_decision_is_fail_safe():
    # 缺失 / 形态不对 → 一律按"要用户确认"，绝不默认放行
    assert S.normalize_review_decision(None) == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision({}) == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision({"decision": ""}) == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision("garbage") == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision({"decision": S.DECISION_WITHDRAW}) == S.DECISION_WITHDRAW
    print("test_normalize_decision_is_fail_safe OK")


def test_rejected_forbids_retry():
    r = S.rejected_result(REVIEW)
    assert r["success"] is False and r["review_status"] == "rejected"
    assert "禁止重试" in r["agent_hint"]
    assert "tmp/" in r["agent_hint"]              # 给出绕过路径，避免 agent 干耗
    print("test_rejected_forbids_retry OK")


def test_timeout_is_not_rejection():
    r = S.timeout_result(REVIEW)
    assert r["review_status"] == "timeout"
    assert "不代表用户主动拒绝" in r["agent_hint"]   # 这条语义弄反会让 agent 误判放弃
    assert "禁止重试" not in r["agent_hint"]
    print("test_timeout_is_not_rejection OK")


def test_withdraw_carries_next_actions_and_no_popup():
    r = S.withdraw_and_rethink_result({"decision": S.DECISION_WITHDRAW, "rethink_suggestion": "先 ls 确认范围"})
    assert r["withdraw_and_rethink"] is True
    assert r["next_actions"] == "先 ls 确认范围"
    assert "无需弹窗" in r["agent_hint"]
    print("test_withdraw_carries_next_actions_and_no_popup OK")


def test_withdraw_falls_back_to_advice():
    r = S.withdraw_and_rethink_result({"advice": "换用 trash 命令"})
    assert r["next_actions"] == "换用 trash 命令"
    assert S.withdraw_and_rethink_result({})["next_actions"] == ""
    print("test_withdraw_falls_back_to_advice OK")


def test_still_blocked_after_approval():
    r = S.still_blocked_result(REVIEW)
    assert r["success"] is False and "still requires review" in r["error"]
    print("test_still_blocked_after_approval OK")


def test_resolve_decision_payload_routing():
    assert S.resolve_decision_payload("approved", REVIEW) is None   # None = 去重跑工具
    assert S.resolve_decision_payload("rejected", REVIEW)["review_status"] == "rejected"
    assert S.resolve_decision_payload("expired", REVIEW)["review_status"] == "expired"
    assert S.resolve_decision_payload(None, REVIEW)["review_status"] == "timeout"
    assert S.resolve_decision_payload("", REVIEW)["review_status"] == "timeout"
    print("test_resolve_decision_payload_routing OK")


def test_only_approved_can_execute():
    """任何非 approved 状态都必须产出终态结果（= 不执行命令）。"""
    for status in ["rejected", "timeout", "expired", "cancelled", "", None, "APPROVED"]:
        payload = S.resolve_decision_payload(status, REVIEW)
        assert payload is not None, f"{status!r} 不应放行执行"
    assert S.resolve_decision_payload("approved", REVIEW) is None
    print("test_only_approved_can_execute OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SENSITIVE-DECISION TESTS PASSED")
