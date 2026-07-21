"""选目标执行端单测 —— 选错的表现不是报错，是命令在别的机器上成功执行了。

所以这里几乎每条测试都在问同一件事：**不确定的时候，它拒绝了吗，还是挑了一台**。
拒绝结构本身也要测 —— 拒绝里给不出候选和下一步，agent 只会原样重试。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from tools.executor_target import (  # noqa: E402
    ambiguous_target_refusal as ambiguous,
    bound_device_is_offline as bound_offline,
    no_target_refusal,
    pick_active_device as pick,
    session_owner_routing as by_session,
    unresolved_selector_refusal as unresolved,
)

OK = lambda dev: {"ok": True, "device_id": dev}   # noqa: E731
IDENTITY = lambda x: x if isinstance(x, list) else []   # noqa: E731


# ── 定标优先级 ───────────────────────────────────────────────────────────────

def test_explicit_request_wins_over_everything():
    assert pick(resolved=OK("asked"), bound_id="bound", online_ids=["bound", "other"]) == "asked"
    print("test_explicit_request_wins_over_everything OK")


def test_session_binding_used_when_nothing_requested():
    assert pick(resolved=None, bound_id="bound", online_ids=["bound", "other"]) == "bound"
    print("test_session_binding_used_when_nothing_requested OK")


def test_sole_online_device_used_as_last_resort():
    assert pick(resolved=None, bound_id="", online_ids=["only"]) == "only"
    print("test_sole_online_device_used_as_last_resort OK")


def test_nothing_online_picks_nothing():
    assert pick(resolved=None, bound_id="bound", online_ids=[]) == ""
    print("test_nothing_online_picks_nothing OK")


def test_multiple_online_without_a_reason_picks_nothing():
    """定标步骤自己不猜 —— 「多台在线」由上游闸门拒绝，这里落到空串是第二道保险。"""
    assert pick(resolved=None, bound_id="", online_ids=["a", "b"]) == ""
    print("test_multiple_online_without_a_reason_picks_nothing OK")


def test_failed_resolution_is_not_treated_as_a_choice():
    """resolved 存在但 ok=False 时不能拿它的 device_id —— 那是候选残留不是结论。"""
    assert pick(resolved={"ok": False, "device_id": "x"}, bound_id="", online_ids=["y"]) == "y"
    print("test_failed_resolution_is_not_treated_as_a_choice OK")


def test_offline_binding_falls_through_known_tension():
    """已知口径张力（记录现状，未改）。

    用户设过「这个对话用桌面机」，桌面机休眠后命令会静默落到笔记本上。多台在线时
    不会这样（上游闸门判为不明确并拒绝），恰好单台在线时那条闸门根本不触发。
    两种取舍都说得通（「只有一台还挑什么」vs「用户明确说了哪台」），属产品决策，
    结构重构里保持原行为，用 bound_device_is_offline 把这个状态显式暴露出来。
    """
    assert pick(resolved=None, bound_id="desktop", online_ids=["laptop"]) == "laptop"
    assert bound_offline(bound_id="desktop", online_ids=["laptop"]) is True
    assert bound_offline(bound_id="desktop", online_ids=["desktop"]) is False
    assert bound_offline(bound_id="", online_ids=["laptop"]) is False
    print("test_offline_binding_falls_through_known_tension OK")


# ── session 反查 ─────────────────────────────────────────────────────────────

def test_subagent_continue_routes_to_session_owner():
    """session 只存在于建它的那台机 —— 路由到别处必然失败。"""
    dev, refusal = by_session(
        function_name="subagent_continue", arguments={"session_id": "s1"},
        online_ids=["a", "b"], session_device=lambda s: "b",
    )
    assert dev == "b" and refusal is None
    print("test_subagent_continue_routes_to_session_owner OK")


def test_offline_session_owner_is_refused_not_rerouted():
    """退回让后续步骤挑一台，等于把续接送到没有该 session 的机器上 —— 换来一个
    语焉不详的失败，而真正的原因（那台机离线）就此丢失。"""
    dev, refusal = by_session(
        function_name="subagent_continue", arguments={"session_id": "s1"},
        online_ids=["a"], session_device=lambda s: "gone",
    )
    assert dev is None and refusal["error_code"] == "subagent_session_executor_offline"
    assert refusal["owner_device_id"] == "gone" and "s1" in refusal["error"]
    print("test_offline_session_owner_is_refused_not_rerouted OK")


def test_session_routing_only_applies_to_session_scoped_tools():
    for fn in ["local_exec_command", "install_skill_on_executor", "subagent_start"]:
        assert by_session(function_name=fn, arguments={"session_id": "s1"},
                          online_ids=["a"], session_device=lambda s: "b") == (None, None), fn
    print("test_session_routing_only_applies_to_session_scoped_tools OK")


def test_session_routing_declines_when_it_has_nothing_to_go_on():
    """反查不到就交回给正常流程 —— 不是错误，只是这条捷径不适用。"""
    for args, owner in [({}, "b"), ({"session_id": ""}, "b"),
                        ({"session_id": "s1"}, ""), (None, "b"), ("junk", "b")]:
        assert by_session(function_name="subagent_continue", arguments=args,
                          online_ids=["a"], session_device=lambda s: owner) == (None, None)
    print("test_session_routing_declines_when_it_has_nothing_to_go_on OK")


# ── 拒绝结构要能让 agent 自己纠正 ────────────────────────────────────────────

def test_ambiguous_refusal_lists_what_to_choose_from():
    """只回「请指定 device_id」等于把问题原样丢回去 —— 它并不知道有哪些可选。"""
    r = ambiguous(
        function_name="local_exec_command",
        online_executors=[{"device_id": "a", "device_name": "Mac", "capabilities": ["conda"]},
                          {"device_id": "b", "device_name": "PC"}],
        required_caps=["conda"], normalize_skills=IDENTITY,
    )
    assert r["requires_device_id"] is True and r["success"] is False
    assert [e["device_id"] for e in r["available_executors"]] == ["a", "b"]
    assert r["available_executors"][0]["capabilities"] == ["conda"]
    assert r["required_capabilities"] == ["conda"] and r["hint"]
    print("test_ambiguous_refusal_lists_what_to_choose_from OK")


def test_ambiguous_refusal_tolerates_sparse_executor_records():
    r = ambiguous(function_name="t", online_executors=[{}], required_caps=[],
                  normalize_skills=IDENTITY)
    assert r["available_executors"][0]["capabilities"] == []
    print("test_ambiguous_refusal_tolerates_sparse_executor_records OK")


def test_ambiguity_and_nonexistence_are_different_errors():
    """agent 的正确反应不同：歧义要它从候选里挑精确 id，没注册要它换个名字。
    合成一句 'invalid device' 它只会原样重试。"""
    amb = unresolved("mac", {"ok": False, "reason": "ambiguous", "candidates": ["a", "b"]})
    assert amb["error_code"] == "executor_selector_ambiguous" and amb["candidates"] == ["a", "b"]

    missing = unresolved("nope", {"ok": False, "available_device_ids": ["a"],
                                  "available_device_names": ["Mac"]})
    assert missing["error_code"] == "executor_not_registered"
    assert missing["available_device_ids"] == ["a"]
    assert missing["available_device_names"] == ["Mac"]
    print("test_ambiguity_and_nonexistence_are_different_errors OK")


def test_refusals_all_carry_success_false():
    """下游只看 success 字段 —— 漏一个就变成「工具成功了但什么也没干」。"""
    for r in [no_target_refusal(),
              unresolved("x", {}),
              unresolved("x", {"reason": "ambiguous"}),
              ambiguous(function_name="t", online_executors=[], required_caps=[],
                        normalize_skills=IDENTITY),
              by_session(function_name="subagent_continue", arguments={"session_id": "s"},
                         online_ids=[], session_device=lambda s: "gone")[1]]:
        assert r["success"] is False and r.get("error")
    print("test_refusals_all_carry_success_false OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-TARGET TESTS PASSED")
