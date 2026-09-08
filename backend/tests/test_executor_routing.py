"""执行端路由单测 —— 「这次调用发给哪台机器」。

重点是**第 4 条规则**：多台在线且没有默认目标时**不猜**。
静默挑一台等于让 agent 在用户没预期的机器上动手 —— 那是删错文件的经典成因。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.executor_routing import (  # noqa: E402
    _bound_executor_id_from_conversation as bound_id,
    _has_local_tool_default_target as has_target,
    _normalize_executor_token as norm,
    _online_executor_device_ids as online_ids,
)


def E(device_id, **kw):
    return {"device_id": device_id, **kw}


# ── 「多台在线不猜」──────────────────────────────────────────────────────────

def test_single_online_executor_is_an_unambiguous_target():
    assert has_target(conv_data={}, online_executors=[E("a")], requested_executor_id="") is True
    print("test_single_online_executor_is_an_unambiguous_target OK")


def test_multiple_online_without_binding_is_ambiguous():
    """核心安全规则：多台在线又没绑定，绝不替用户挑一台。"""
    assert has_target(
        conv_data={}, online_executors=[E("a"), E("b")], requested_executor_id=""
    ) is False
    print("test_multiple_online_without_binding_is_ambiguous OK")


def test_explicit_request_resolves_ambiguity():
    assert has_target(
        conv_data={}, online_executors=[E("a"), E("b")], requested_executor_id="b"
    ) is True
    print("test_explicit_request_resolves_ambiguity OK")


def test_conversation_binding_resolves_ambiguity():
    conv = {"session_default_device_id": "b"}
    assert has_target(
        conv_data=conv, online_executors=[E("a"), E("b")], requested_executor_id=""
    ) is True
    print("test_conversation_binding_resolves_ambiguity OK")


def test_binding_to_an_offline_executor_does_not_count():
    """绑定的那台掉线了，就退回「不明确」—— 而不是顺手挑个在线的。"""
    conv = {"session_default_device_id": "gone"}
    assert has_target(
        conv_data=conv, online_executors=[E("a"), E("b")], requested_executor_id=""
    ) is False
    print("test_binding_to_an_offline_executor_does_not_count OK")


def test_no_online_executor_is_not_a_target():
    assert has_target(conv_data={}, online_executors=[], requested_executor_id="") is False
    print("test_no_online_executor_is_not_a_target OK")


# ── 取值辅助 ─────────────────────────────────────────────────────────────────

def test_online_ids_extracts_and_skips_blanks():
    assert online_ids([E("a"), E(""), E("b"), {}]) == ["a", "b"]
    assert online_ids([]) == []
    print("test_online_ids_extracts_and_skips_blanks OK")


def test_bound_id_prefers_new_key_over_legacy():
    """新旧 key 并存时以新的为准 —— 旧 key 只为兼容历史 Redis 数据而保留。"""
    assert bound_id({"session_default_device_id": " new ", "bound_device_id": "old"}) == "new"
    assert bound_id({"bound_device_id": "old"}) == "old"
    assert bound_id({}) == "" and bound_id(None) == ""
    print("test_bound_id_prefers_new_key_over_legacy OK")


def test_bound_id_has_no_first_online_fallback():
    """不回退到「第一台在线」—— 否则模型会把列表顺序误当成用户的选择。"""
    assert bound_id({"whatever": "a"}) == ""
    print("test_bound_id_has_no_first_online_fallback OK")


def test_token_normalization_is_forgiving():
    """设备名是用户手打的，容错要宽：大小写、空白、分隔符一律忽略。"""
    assert norm("  ABC  ") == norm("abc") == "abc"
    assert norm("my-laptop") == norm("My_Laptop") == norm("my laptop") == "mylaptop"
    assert norm(None) == "" and norm("") == ""
    print("test_token_normalization_is_forgiving OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-ROUTING TESTS PASSED")
