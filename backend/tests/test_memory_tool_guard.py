"""记忆工具准入单测 —— 写错层不会报错，只会让信息长期待在错的地方。

今天的琐事写进 MEMORY.md 主干，此后每轮对话都带着它；一条重要的长期偏好写进当天的
day 文件，过几天就随日文件淡出了。两种都不会有人当场发现，所以每次工具调用都要过
白名单。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.memory_system.phases import PHASE_ORDER  # noqa: E402
from agent.memory_system.tool_guard import (  # noqa: E402
    PHASE_ALLOWED_TARGETS,
    allowed_targets,
    conversation_phase_file_refusal as conv_refusal,
    encryption_block_reason as block_reason,
    encryption_refusal,
    target_allowed as allowed,
    tools_for_phase,
    wrong_target_refusal,
)


def parsed(raw):
    o = json.loads(raw)
    assert o["ok"] is False and o["error"]
    return o


# ── 每步只动自己那层 ────────────────────────────────────────────────────────

def test_each_file_phase_owns_exactly_one_layer():
    assert allowed_targets("day") == {"day"}
    assert allowed_targets("recent") == {"recent"}
    assert allowed_targets("long") == {"long"}
    print("test_each_file_phase_owns_exactly_one_layer OK")


def test_no_phase_may_touch_another_phases_layer():
    """核心：第 2 步不能去改长期主干。"""
    for phase in PHASE_ORDER:
        for target in ("day", "recent", "long"):
            if target != phase:
                assert not allowed(phase, target), f"{phase} 不该能写 {target}"
    print("test_no_phase_may_touch_another_phases_layer OK")


def test_conversation_phase_touches_no_file_layer():
    assert allowed_targets("conversation") == set()
    for target in ("day", "recent", "long"):
        assert not allowed("conversation", target)
    print("test_conversation_phase_touches_no_file_layer OK")


def test_unknown_phase_allows_nothing():
    """白名单的意义：没列出的一律禁止，而不是默认放行。"""
    for phase in ["", "nonsense", None, "LONG_TERM"]:
        assert allowed_targets(phase) == set(), phase
    print("test_unknown_phase_allows_nothing OK")


def test_new_layers_are_denied_until_listed():
    """新增一层记忆时，白名单里没提到它就自动是禁止的 —— 黑名单会默认放行。"""
    for phase in PHASE_ORDER:
        assert not allowed(phase, "some_future_layer")
    print("test_new_layers_are_denied_until_listed OK")


def test_target_matching_is_case_and_space_insensitive():
    assert allowed("day", " DAY ") and allowed(" Day ", "day")
    print("test_target_matching_is_case_and_space_insensitive OK")


def test_every_phase_has_an_entry():
    """漏一个 phase 就等于那一步什么都写不了，且只会表现为「管家好像没干活」。"""
    assert set(PHASE_ALLOWED_TARGETS) == set(PHASE_ORDER)
    print("test_every_phase_has_an_entry OK")


# ── 工具表 ───────────────────────────────────────────────────────────────────

def test_conversation_phase_gets_no_file_tools():
    """不该用的工具不出现在工具表里 —— 出现了再拒绝等于邀请模型去试。"""
    t = tools_for_phase("conversation")
    assert "memory_apply_edit" not in t and "memory_read_file" not in t
    assert "update_conversation_impression" in t
    print("test_conversation_phase_gets_no_file_tools OK")


def test_file_phases_get_no_impression_tool():
    for phase in ("day", "recent", "long"):
        t = tools_for_phase(phase)
        assert "update_conversation_impression" not in t
        assert {"memory_read_file", "memory_apply_edit"} <= t
    print("test_file_phases_get_no_impression_tool OK")


def test_every_phase_can_end_itself():
    """少了 done，那一步只能空转到 max_turns 用尽 —— 白花好几次调用。"""
    for phase in list(PHASE_ORDER) + ["nonsense"]:
        assert "memory_steward_done" in tools_for_phase(phase)
    print("test_every_phase_can_end_itself OK")


# ── 拒绝措辞 ─────────────────────────────────────────────────────────────────

def test_wrong_target_refusal_lists_what_is_allowed():
    o = parsed(wrong_target_refusal("day", "long"))
    assert "day" in o["error"] and "long" in o["error"]
    print("test_wrong_target_refusal_lists_what_is_allowed OK")


def test_conversation_refusal_names_the_right_alternative():
    edit = parsed(conv_refusal("memory_apply_edit"))["error"]
    read = parsed(conv_refusal("memory_read_file"))["error"]
    assert "memory_apply_edit" in edit
    assert "update_conversation_impression" in read
    print("test_conversation_refusal_names_the_right_alternative OK")


# ── 加密守卫必须 fail-closed ────────────────────────────────────────────────

def rec_ok(*a, **k):
    return {"encrypted": True}


def rec_plain(*a, **k):
    return {"encrypted": False}


def rec_boom(*a, **k):
    raise RuntimeError("redis timeout")


def test_encrypted_agent_without_kagent_is_refused():
    """防的是一次真实事故：解不了密 → 读到空 → 模型用「首次写入」顶掉真实密文。"""
    o = parsed(encryption_refusal(None, "u", "a1",
                                  load_agent_record=rec_ok, active_kagent=lambda: None))
    assert "k_agent_wire" in o["error"]
    print("test_encrypted_agent_without_kagent_is_refused OK")


def test_encrypted_agent_with_kagent_passes():
    assert encryption_refusal(None, "u", "a1",
                              load_agent_record=rec_ok, active_kagent=lambda: "K") is None
    print("test_encrypted_agent_with_kagent_passes OK")


def test_plain_agent_passes():
    assert encryption_refusal(None, "u", "a1",
                              load_agent_record=rec_plain, active_kagent=lambda: None) is None
    assert encryption_refusal(None, "u", "a1",
                              load_agent_record=lambda *a, **k: None,
                              active_kagent=lambda: None) is None
    print("test_plain_agent_passes OK")


def test_undeterminable_state_is_refused_not_allowed():
    """本轮修的方向错误：此前是 except Exception: pass —— 判定失败即放行。

    判定不出加密状态时放行，可能重演 28KB 记忆被顶掉的事故且不可恢复；
    拒绝的代价只是这一轮不写记忆，下一轮照写。
    """
    o = parsed(encryption_refusal(None, "u", "a1",
                                  load_agent_record=rec_boom, active_kagent=lambda: None))
    assert "无法确认" in o["error"] and "redis timeout" in o["error"]
    print("test_undeterminable_state_is_refused_not_allowed OK")


def test_refusal_is_valid_json_for_the_tool_channel():
    """结果直接进 tool 消息 —— 不是合法 JSON 的话模型收到的是一段乱码。"""
    for raw in [wrong_target_refusal("day", "long"),
                conv_refusal("memory_read_file"),
                encryption_refusal(None, "u", "a", load_agent_record=rec_boom,
                                   active_kagent=lambda: None)]:
        assert json.loads(raw)["ok"] is False
    print("test_refusal_is_valid_json_for_the_tool_channel OK")


def test_steward_and_dream_share_one_decision():
    """两处此前各有一份写法相同的守卫，也各自带着同一个 fail-open。

    共用之后方向只需保证一次 —— 这正是重复的代价：同一个 bug 要修两遍，
    而且第二遍很容易漏掉（dream 做 GC、跨层去重、整层重写，比 steward 更需要它）。
    """
    assert block_reason(None, "u", "a", load_agent_record=rec_boom,
                        active_kagent=lambda: None) is not None
    assert block_reason(None, "u", "a", load_agent_record=rec_plain,
                        active_kagent=lambda: None) is None
    print("test_steward_and_dream_share_one_decision OK")


def test_malformed_record_is_also_undeterminable():
    """record 不是 dict（协议漂移 / 半个写入）—— 同样属于判定不出来。"""
    for junk in ["a string", 42, ["list"]]:
        assert block_reason(None, "u", "a", load_agent_record=lambda *a, **k: junk,
                            active_kagent=lambda: None) is not None, junk
    print("test_malformed_record_is_also_undeterminable OK")


def test_kagent_lookup_failure_is_undeterminable():
    """取 K_agent 本身抛异常时也不能放行。"""
    def boom():
        raise RuntimeError("contextvar gone")
    assert block_reason(None, "u", "a", load_agent_record=rec_ok, active_kagent=boom) is not None
    print("test_kagent_lookup_failure_is_undeterminable OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} MEMORY-TOOL-GUARD TESTS PASSED")
