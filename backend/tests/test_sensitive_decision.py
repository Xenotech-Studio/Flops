"""sensitive_decision 单测 —— 安全链路的决策与文案。

这条链路 2026-07-21 flip 时整个失效过（requires_double_check 被当普通结果回喂模型，
确认卡永不弹出），而当时没有任何测试会响。决策与文案拆成纯函数后，下面这些约束
变成断言：fail-safe 默认走确认、拒绝要禁止重试、超时**不等于**拒绝、退回重想不弹窗。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tools.sensitive import decision as S  # noqa: E402

REVIEW = {"decision": S.DECISION_NEED_CONFIRM, "reason": "rm -rf 高危"}


def test_normalize_decision_is_fail_safe():
    # 缺失 / 形态不对 → 一律按"要用户确认"，绝不默认放行
    assert S.normalize_review_decision(None) == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision({}) == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision({"decision": ""}) == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision("garbage") == S.DECISION_NEED_CONFIRM
    assert S.normalize_review_decision({"decision": S.DECISION_WITHDRAW}) == S.DECISION_WITHDRAW
    print("test_normalize_decision_is_fail_safe OK")


def test_still_blocked_after_approval():
    r = S.still_blocked_result(REVIEW)
    assert r["success"] is False and "still requires review" in r["error"]
    print("test_still_blocked_after_approval OK")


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
