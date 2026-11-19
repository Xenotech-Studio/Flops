"""
doc_edit_as_md 的 old_string 匹配：反斜杠过度转义兜底回归测试。

事故场景：doc_read 把文档原文序列化成 JSON 工具结果时，代码块行尾续行符 `\`（1 个字面反斜杠）
显示为 `\\`；agent 误把协议层的 `\\` 当成内容、构造 old_string 时再 JSON-escape 一层，
传进来的 needle 比真实文档多翻一倍反斜杠 → exact 匹配失败（典型见 ``--world \`` 这类行）。
修复：`_halve_even_backslash_runs` 作为兜底候选，把偶数反斜杠连段折半。
"""
import sys
from pathlib import Path

# backend/ 进 sys.path（与 manual_flowtask_tools.py 同款约定）
sys.path.insert(0, str(Path(__file__).parent.parent))

from agent.tools.flowdoc.tools import (  # noqa: E402
    _halve_even_backslash_runs,
    _resolve_old_string_in_document,
)


def test_halve_even_runs_only():
    # 偶数段折半（双重转义的逆运算）
    assert _halve_even_backslash_runs("\\\\") == "\\"          # 2 -> 1
    assert _halve_even_backslash_runs("\\\\\\\\") == "\\\\"      # 4 -> 2
    # 奇数段原样不动（含合法的单个反斜杠）
    assert _halve_even_backslash_runs("\\") == "\\"            # 1 -> 1
    assert _halve_even_backslash_runs("\\\\\\") == "\\\\\\"      # 3 -> 3
    assert _halve_even_backslash_runs("a\\\\b") == "a\\b"


def _code_block_haystack():
    # 文档里续行符是单个反斜杠
    return (
        "```\npython vis_3d_ff_holo.py \\\n"
        "  --world \\\n"
        "  --webrtc \\\n"
        "  --expose-port 8828 --headless\n```\n"
    )


def test_over_escaped_needle_now_matches():
    haystack = _code_block_haystack()
    # agent 把每行续行符过度转义成两个反斜杠
    over = "--world \\\\\n  --webrtc \\\\\n  --expose-port 8828 --headless"
    hit = _resolve_old_string_in_document(haystack, over, replace_all=False)
    assert hit is not None
    # 命中的是文档里真实的单反斜杠子串，而非 needle 的双反斜杠
    assert "\\\\" not in hit
    assert "--world \\\n" in hit


def test_correct_needle_still_matches():
    haystack = _code_block_haystack()
    right = "--world \\\n  --webrtc \\\n  --expose-port 8828 --headless"
    assert _resolve_old_string_in_document(haystack, right, replace_all=False) is not None


def test_real_double_backslash_not_clobbered():
    # 文档真有 `\\d+`（2 个反斜杠），正确 needle 走 exact 首选命中，不被折半误伤
    haystack = "regex: `\\\\d+` 匹配数字\n"
    needle = "`\\\\d+`"
    assert _resolve_old_string_in_document(haystack, needle, replace_all=False) is not None


if __name__ == "__main__":
    test_halve_even_runs_only()
    test_over_escaped_needle_now_matches()
    test_correct_needle_still_matches()
    test_real_double_backslash_not_clobbered()
    print("all passed")
