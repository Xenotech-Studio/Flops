"""选目标执行端单测 —— 选错的表现不是报错，是命令在别的机器上成功执行了。

所以这里几乎每条测试都在问同一件事：**不确定的时候，它拒绝了吗，还是挑了一台**。
拒绝结构本身也要测 —— 拒绝里给不出候选和下一步，agent 只会原样重试。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tools.executor_target import (  # noqa: E402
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


def test_multiple_online_without_a_reason_picks_nothing():
    """定标步骤自己不猜 —— 「多台在线」由上游闸门拒绝，这里落到空串是第二道保险。"""
    assert pick(resolved=None, bound_id="", online_ids=["a", "b"]) == ""
    print("test_multiple_online_without_a_reason_picks_nothing OK")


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


# ── session 反查 ─────────────────────────────────────────────────────────────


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


# ── 拒绝结构要能让 agent 自己纠正 ────────────────────────────────────────────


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


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-TARGET TESTS PASSED")
