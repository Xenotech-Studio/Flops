"""记忆管家阶段策略单测 —— 顺序是语义，不是排列。

四层记忆按时间尺度排列，每层的提示词都引用前后文（「第 1 步」「与后两步分工」）。
乱序执行不会报错，只会让模型收到一份自相矛盾的指令 —— 这类失败最难查，因为一切
看起来都正常运行了。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.memory_system.phases import (  # noqa: E402
    EXECUTE,
    NUDGE,
    PHASE_ORDER,
    STOP,
    canonical_phase_sequence as seq,
    capacity_note,
    phase_index,
    turn_action,
)


# ── 顺序 ─────────────────────────────────────────────────────────────────────

def test_pipeline_runs_from_nearest_to_furthest_in_time():
    """conversation → day → recent → long，越靠后时间尺度越大。"""
    assert PHASE_ORDER == ("conversation", "day", "recent", "long")
    print("test_pipeline_runs_from_nearest_to_furthest_in_time OK")


def test_caller_order_is_not_honored():
    """本轮加固：按管线顺序重排，不采纳调用方给的顺序。

    今天唯一的调用者（阶段路由）本就只产出前缀，这对它是恒等变换；但这个不变量
    此前只存在于调用者的实现里，签名上是一个任意 List[str]。
    """
    assert seq(["long", "day"]) == ("day", "long")
    assert seq(["long", "recent", "conversation"]) == ("conversation", "recent", "long")
    print("test_caller_order_is_not_honored OK")


def test_router_prefixes_pass_through_unchanged():
    """真实调用者给的一律是前缀 —— 规范化对它必须是恒等。"""
    for i in range(1, len(PHASE_ORDER) + 1):
        prefix = list(PHASE_ORDER[:i])
        assert seq(prefix) == tuple(prefix), prefix
    print("test_router_prefixes_pass_through_unchanged OK")


def test_none_means_everything():
    assert seq(None) == PHASE_ORDER
    print("test_none_means_everything OK")


def test_unknown_names_are_dropped():
    """模型可能编出 long_term / memory 这类名字。"""
    assert seq(["long", "long_term", "memory", ""]) == ("long",)
    assert seq([None, 42, {}, ["day"]]) == ()
    print("test_unknown_names_are_dropped OK")


def test_nothing_recognized_runs_nothing_rather_than_everything():
    """解析全失败时不跑，而不是回退到跑全套。

    回退等于把一次解析失败放大成一次完整写入流程 —— 多花几次 LLM 调用，还可能
    往用户记忆里写进本不该这轮写的东西。
    """
    assert seq(["nonsense"]) == () and seq([]) == ()
    print("test_nothing_recognized_runs_nothing_rather_than_everything OK")


def test_duplicates_collapse():
    """重复不该让某一层跑两遍 —— 那会让同一条记忆被写两次。"""
    assert seq(["day", "day", "DAY", " day "]) == ("day",)
    print("test_duplicates_collapse OK")


def test_names_are_normalized_before_matching():
    assert seq([" LONG ", "Day"]) == ("day", "long")
    print("test_names_are_normalized_before_matching OK")


def test_phase_index_matches_the_step_numbers_in_the_prompts():
    """提示词里写「第 1 步」「第 4 步」—— 索引必须与之对齐。"""
    assert phase_index("conversation") == 0 and phase_index("long") == 3
    assert phase_index("nonsense") == -1 and phase_index("") == -1
    print("test_phase_index_matches_the_step_numbers_in_the_prompts OK")


# ── 容量说明 ─────────────────────────────────────────────────────────────────

def test_capacity_note_states_all_three_numbers():
    """上限、已用、剩余都要给 —— 只说上限的话模型算不出还能写多少。"""
    note = capacity_note(used=3000, cap=8000)
    assert "8000" in note and "3000" in note and "5000" in note
    print("test_capacity_note_states_all_three_numbers OK")


def test_capacity_note_never_reports_negative_headroom():
    """已经超限时余量是 0，不是负数 —— 负的剩余量会让模型以为可以再写。"""
    assert "剩余约 0" in capacity_note(used=9000, cap=8000)
    print("test_capacity_note_never_reports_negative_headroom OK")


def test_capacity_note_says_writes_are_refused_not_truncated():
    """必须说清是拒绝而不是截断，否则模型会以为「写多了会自动裁掉」而继续堆。"""
    note = capacity_note(used=0, cap=100)
    assert "拒绝" in note and "不再自动截断" in note
    print("test_capacity_note_says_writes_are_refused_not_truncated OK")


# ── 一轮之后做什么 ───────────────────────────────────────────────────────────

def test_tool_calls_are_executed():
    assert turn_action(has_tool_calls=True, already_nudged=False) == EXECUTE
    assert turn_action(has_tool_calls=True, already_nudged=True) == EXECUTE
    print("test_tool_calls_are_executed OK")


def test_text_only_reply_gets_exactly_one_nudge():
    """只提醒一次：第二次仍然只回文字，说明它理解不了这个要求，再问只是多花一次调用。

    记忆管家跑在用户看不见的后台，多余的重试没人会喊停。
    """
    assert turn_action(has_tool_calls=False, already_nudged=False) == NUDGE
    assert turn_action(has_tool_calls=False, already_nudged=True) == STOP
    print("test_text_only_reply_gets_exactly_one_nudge OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} MEMORY-PHASE TESTS PASSED")
