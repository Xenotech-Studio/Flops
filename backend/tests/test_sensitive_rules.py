"""危险命令规则表单测 —— 策略与机制分开之后才写得出来的那种。

这张表是**安全边界**：漏一条就是一个绕过口子。它最容易出问题的地方不是「有没有
写 rm」，而是**同一件危险事在别的 shell 里的写法有没有覆盖到** —— agent 完全
可能在 Windows 执行端上跑 `Remove-Item`，如果表里只有 `rm`，审核直接失效。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.sensitive.review import _scan_sensitive_local_exec_command as scan  # noqa: E402
from agent.tool_system.sensitive.rules import SENSITIVE_COMMAND_RULES as RULES  # noqa: E402


def ids(command):
    return {m["id"] for m in scan(command)}


def test_rules_are_wellformed():
    seen = set()
    for rule in RULES:
        assert rule["id"] and rule["id"] not in seen, f"id 缺失或重复: {rule}"
        seen.add(rule["id"])
        assert rule["pattern"], f"{rule['id']} 缺 pattern"
        assert rule["label"], f"{rule['id']} 缺 label（要给用户看）"
        assert rule["risk"] in ("high", "medium"), f"{rule['id']} risk 取值意外"
    print("test_rules_are_wellformed OK")


def test_deletion_covered_across_shells():
    """删除类在三种 shell 下都要命中 —— 少一个就是绕过口子。"""
    assert ids("rm -rf /data")                      # POSIX
    assert ids("del C:\\data")                      # Windows CMD
    assert ids("Remove-Item -Recurse C:\\data")     # PowerShell
    assert ids("rmdir /s /q C:\\data")
    print("test_deletion_covered_across_shells OK")


def test_matching_is_case_insensitive():
    assert ids("RM -RF /x") == ids("rm -rf /x")
    assert ids("REMOVE-ITEM x") == ids("Remove-Item x")
    print("test_matching_is_case_insensitive OK")


def test_harmless_commands_do_not_match():
    for safe in ["ls -la", "cat README.md", "git status", "python -V", "echo hi"]:
        assert not ids(safe), f"{safe!r} 不该被判危险"
    print("test_harmless_commands_do_not_match OK")


def test_empty_input_is_safe():
    assert scan("") == [] and scan("   ") == []
    print("test_empty_input_is_safe OK")


def test_scan_reports_risk_and_label():
    matched = scan("rm -rf /")
    assert matched[0]["risk"] == "high"
    assert matched[0]["label"]                      # 有可展示的说明
    print("test_scan_reports_risk_and_label OK")


def test_multiple_rules_can_match_one_command():
    matched = ids("rm -rf /a && chmod 777 /b")
    assert len(matched) >= 2
    print("test_multiple_rules_can_match_one_command OK")


def test_bad_pattern_does_not_break_scanning():
    """某条规则正则写错时，其余规则仍要正常工作 —— 不能一颗老鼠屎坏整锅。"""
    RULES.append({"id": "broken", "pattern": "[unclosed", "label": "x", "risk": "high"})
    try:
        assert "rm_delete" in ids("rm -rf /")
    finally:
        RULES.pop()
    print("test_bad_pattern_does_not_break_scanning OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SENSITIVE-RULES TESTS PASSED")
