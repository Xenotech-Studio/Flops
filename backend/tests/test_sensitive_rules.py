"""危险命令规则表单测 —— 策略与机制分开之后才写得出来的那种。

这张表是**安全边界**：漏一条就是一个绕过口子。它最容易出问题的地方不是「有没有
写 rm」，而是**同一件危险事在别的 shell 里的写法有没有覆盖到** —— agent 完全
可能在 Windows 执行端上跑 `Remove-Item`，如果表里只有 `rm`，审核直接失效。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tools.sensitive.review import _scan_sensitive_local_exec_command as scan  # noqa: E402
from agent.tools.sensitive.rules import SENSITIVE_COMMAND_RULES as RULES  # noqa: E402


def ids(command):
    return {m["id"] for m in scan(command)}


def test_deletion_covered_across_shells():
    """删除类在三种 shell 下都要命中 —— 少一个就是绕过口子。"""
    assert ids("rm -rf /data")                      # POSIX
    assert ids("del C:\\data")                      # Windows CMD
    assert ids("Remove-Item -Recurse C:\\data")     # PowerShell
    assert ids("rmdir /s /q C:\\data")
    print("test_deletion_covered_across_shells OK")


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
