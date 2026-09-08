"""选目标执行端单测 —— 选错的表现不是报错，是命令在别的机器上成功执行了。

所以这里几乎每条测试都在问同一件事：**不确定的时候，它拒绝了吗，还是挑了一台**。
拒绝结构本身也要测 —— 拒绝里给不出候选和下一步，agent 只会原样重试。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.executor_target import (  # noqa: E402
    browser_device_required_refusal as browser_refuse,
    ambiguous_target_refusal as ambiguous,
    bound_device_is_offline as bound_offline,
    bound_device_offline_refusal as bound_offline_refusal,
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


def test_offline_binding_is_detected():
    assert bound_offline(bound_id="desktop", online_ids=["laptop"]) is True
    assert bound_offline(bound_id="desktop", online_ids=["desktop"]) is False
    assert bound_offline(bound_id="", online_ids=["laptop"]) is False   # 没绑定就无从违背
    print("test_offline_binding_is_detected OK")


def test_offline_binding_refuses_instead_of_switching_machines():
    """用户设过「这个对话用桌面机」，桌面机休眠 —— 不改投笔记本。

    绑定是显式动作，而 device_id 的 schema 说明承诺的就是「当前会话绑定的设备」，
    没说那台不在时换一台。此前多台在线会拒绝（闸门判为不明确），恰好只剩一台在线
    反而放行 —— 同一个绑定两种情况下行为相反，这才是说不通的地方。
    """
    r = bound_offline_refusal(
        bound_id="desktop-01", bound_name="书房台式机",
        online_executors=[{"device_id": "lap-1", "device_name": "笔记本"}],
        function_name="local_exec_command",
    )
    assert r["success"] is False and r["error_code"] == "bound_executor_offline"
    assert "书房台式机" in r["error"] and r["bound_device_id"] == "desktop-01"
    assert r["available_executors"] == [{"device_id": "lap-1", "device_name": "笔记本"}]
    assert "确认" in r["hint"] and "select_default_executor_for_current_session" in r["hint"]
    print("test_offline_binding_refuses_instead_of_switching_machines OK")


def test_offline_binding_refusal_falls_back_to_device_id_for_display():
    """绑定的那台离线，注册信息可能已过期读不到名字 —— 不能显示成空。"""
    r = bound_offline_refusal(bound_id="d-9", bound_name="", online_executors=[],
                              function_name="t")
    assert "d-9" in r["error"]
    print("test_offline_binding_refusal_falls_back_to_device_id_for_display OK")


def test_sole_online_fallback_only_applies_without_a_binding():
    """没有绑定时用唯一在线的那台不算「换机器」—— 没有任何用户意图被覆盖。"""
    assert pick(resolved=None, bound_id="", online_ids=["only"]) == "only"
    print("test_sole_online_fallback_only_applies_without_a_binding OK")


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


# ── 浏览器工具：必须显式 device_id，不吃会话默认 ─────────────────────────────
# 浏览器窗口是物理上长在某台机器上的资源。会话默认执行端（select_default_executor 写的）
# 对用户不可见也无法清除，却曾让 agent 在一个月后于用户意想不到的机器上开窗口。
# 所以浏览器工具在数据层要求显式指定；"默认用哪台"只留在前端视图层。


def test_browser_refusal_demands_device_id_and_lists_only_browser_capable():
    r = browser_refuse(
        function_name="local_browser_navigate",
        online_executors=[
            {"device_id": "d1", "device_name": "Mac", "online": True,
             "capabilities": ["executor.browser", "executor.command.exec"]},
            {"device_id": "d2", "device_name": "PC", "online": True, "capabilities": ["executor.browser"]},
            {"device_id": "d3", "device_name": "无浏览器", "online": True, "capabilities": ["executor.command.exec"]},
        ],
    )
    assert r["success"] is False
    assert r["error_code"] == "browser_device_id_required"
    # agent 靠这个标志知道「补个 device_id 重试」而不是放弃
    assert r["requires_device_id"] is True
    # 候选只列具备 executor.browser 的，别把开不了浏览器的机器塞给 agent 选
    assert [c["device_id"] for c in r["browser_executors"]] == ["d1", "d2"]
    assert "Mac" in r["hint"] and "PC" in r["hint"]
    print("test_browser_refusal_demands_device_id_and_lists_only_browser_capable OK")


def test_browser_refusal_when_no_browser_capable_executor_says_what_to_do():
    r = browser_refuse(
        function_name="local_browser_click",
        online_executors=[{"device_id": "d", "device_name": "n", "online": True, "capabilities": []}],
    )
    assert r["browser_executors"] == []
    # 没有候选时不能只说「缺 device_id」——要说清缺的是能力
    assert "FlopsDesktop" in r["hint"]
    print("test_browser_refusal_when_no_browser_capable_executor_says_what_to_do OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-TARGET TESTS PASSED")
