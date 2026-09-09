"""框架安全审查单测 —— 失败方向必须是保守的。

这是框架里唯一「错了会造成事故」的模块，所以测试重点不是功能覆盖，而是
**每条失败路径都落在安全的一侧**：认不出的结论、坏掉的正则、挂掉的审核员，
一律要求确认，绝不静默放行。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.safety import (  # noqa: E402
    Review,
    Rule,
    Verdict,
    fallback_decision,
    scan,
)

RULES = [
    {"id": "rm", "pattern": r"\brm\b", "label": "删除文件", "risk": "high"},
    {"id": "chmod", "pattern": r"\bchmod\b", "label": "改权限", "risk": "medium"},
]


# ── 失败方向：一律偏保守 ─────────────────────────────────────────────────────

def test_unknown_verdict_becomes_need_confirm():
    """审核员吐了个认不出的词 —— 绝不能当成放行。"""
    for raw in ["", None, "yes", "approve", "OK", "allow_it", 42, {}]:
        assert Verdict.parse(raw) is Verdict.NEED_CONFIRM, raw
    print("test_unknown_verdict_becomes_need_confirm OK")


def test_known_verdicts_parse_exactly():
    assert Verdict.parse("allow") is Verdict.ALLOW
    assert Verdict.parse(" allow ") is Verdict.ALLOW              # 容忍空白
    assert Verdict.parse("withdraw_and_rethink") is Verdict.WITHDRAW
    assert Verdict.parse("dangerous_without_confirm") is Verdict.DANGEROUS
    print("test_known_verdicts_parse_exactly OK")


def test_fallback_never_allows():
    """审核员不可用（超时/报错/无 key）时的结论。"""
    r = fallback_decision("rm -rf /", [{"id": "rm"}], "审核员超时")
    assert r.verdict is Verdict.NEED_CONFIRM
    assert not r.allowed and r.needs_user
    assert r.reason and r.advice                                  # 有话对用户与 agent 说
    print("test_fallback_never_allows OK")


def test_broken_regex_does_not_disable_the_rest():
    """一条规则写坏，其余必须照常工作 —— 否则安全层会静默失守。"""
    rules = [{"id": "bad", "pattern": "[unclosed", "label": "x"}] + RULES
    assert {m["id"] for m in scan("rm -rf /", rules)} == {"rm"}
    print("test_broken_regex_does_not_disable_the_rest OK")


# ── 扫描 ─────────────────────────────────────────────────────────────────────

def test_scan_matches_case_insensitively():
    assert scan("RM -rf /", RULES) and scan("rm -rf /", RULES)
    print("test_scan_matches_case_insensitively OK")


def test_scan_empty_and_harmless():
    assert scan("", RULES) == [] and scan("   ", RULES) == []
    assert scan("ls -la", RULES) == []
    print("test_scan_empty_and_harmless OK")


def test_scan_reports_all_matches_with_metadata():
    matched = scan("rm -rf /a && chmod 777 /b", RULES)
    assert {m["id"] for m in matched} == {"rm", "chmod"}
    assert all(m["label"] and m["risk"] and m["pattern"] for m in matched)
    print("test_scan_reports_all_matches_with_metadata OK")


def test_scan_accepts_rule_objects_too():
    matched = scan("rm x", [Rule(id="rm", pattern=r"\brm\b", label="删除", risk="high")])
    assert matched[0]["id"] == "rm" and matched[0]["risk"] == "high"
    print("test_scan_accepts_rule_objects_too OK")


def test_scan_skips_rules_without_pattern():
    assert scan("rm x", [{"id": "empty", "pattern": "", "label": "x"}]) == []
    print("test_scan_skips_rules_without_pattern OK")


# ── Review 的语义 ────────────────────────────────────────────────────────────

def test_withdraw_does_not_bother_the_user():
    """退回重想是让 agent 换做法，不是用户拒绝 —— 不该弹窗。"""
    r = Review(verdict=Verdict.WITHDRAW, advice="先 ls 确认范围")
    assert not r.needs_user and not r.allowed
    print("test_withdraw_does_not_bother_the_user OK")


def test_allow_and_need_confirm_flags():
    assert Review(verdict=Verdict.ALLOW).allowed
    assert Review(verdict=Verdict.NEED_CONFIRM).needs_user
    assert not Review(verdict=Verdict.DANGEROUS).needs_user   # 直接拒，不问
    print("test_allow_and_need_confirm_flags OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SAFETY TESTS PASSED")
