"""执行端工具入参/出参整形单测。

对外的工具名按意图取，对内的按实现取，中间这层翻译要保证两件事：
**不该带的参数别带过去**，**翻译不出来时给模型一条能自己纠正的路**。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tools.executor_tool_prep import (  # noqa: E402
    filter_overlay_packages as filter_pkgs,
    invoke_skill_inner_args as inner_args,
    invoke_skill_success_payload as success_payload,
    is_failed_result as failed,
    missing_slug_refusal,
    subagent_session_busy_refusal as busy_refusal,
    subagent_session_live_task as live_task,
    subagent_untranslatable_refusal as untranslatable,
)

VALID = {"/tools/fs", "/tools/net"}.__contains__


# ── invoke_skill 入参 ────────────────────────────────────────────────────────

def test_inner_args_carry_only_what_the_prepare_step_needs():
    """agent 传的 args/其它字段是给技能正文用的，不该混进准备阶段的参数。"""
    got = inner_args({"args": "写一篇周报", "device_id": "d1", "junk": 1}, "my-skill")
    assert got == {"skill_slug": "my-skill"}
    print("test_inner_args_carry_only_what_the_prepare_step_needs OK")


def test_inner_args_pass_through_install_path():
    assert inner_args({"skills_relative_path": " .flops/skills "}, "s") == {
        "skill_slug": "s", "skills_relative_path": ".flops/skills",
    }
    print("test_inner_args_pass_through_install_path OK")


def test_blank_install_path_is_omitted_not_sent_empty():
    """发一个空串过去，执行端会把它当成「装在根目录」而不是「没指定」。"""
    for blank in ["", "   ", None]:
        assert "skills_relative_path" not in inner_args({"skills_relative_path": blank}, "s")
    print("test_blank_install_path_is_omitted_not_sent_empty OK")


def test_inner_args_tolerates_non_dict():
    assert inner_args(None, "s") == {"skill_slug": "s"}
    assert inner_args("junk", "s") == {"skill_slug": "s"}
    print("test_inner_args_tolerates_non_dict OK")


# ── 技能声明的工具包必须过白名单 ────────────────────────────────────────────

def test_overlay_packages_are_whitelisted():
    """这个列表来自执行端上的 SKILL.md —— 用户装的第三方内容。

    不校验就等于让一份 markdown 决定 agent 能用哪些工具。
    """
    assert filter_pkgs(["/tools/fs", "/tools/evil", "/etc/passwd"], VALID) == ["/tools/fs"]
    print("test_overlay_packages_are_whitelisted OK")


def test_overlay_packages_drop_non_strings_and_junk_shapes():
    assert filter_pkgs([None, 1, {"a": 1}, ["/tools/fs"], "/tools/net"], VALID) == ["/tools/net"]
    for junk in [None, "not-a-list", {}, 42]:
        assert filter_pkgs(junk, VALID) == [], junk
    print("test_overlay_packages_drop_non_strings_and_junk_shapes OK")


def test_overlay_filtering_drops_silently():
    """技能少开一个包只是功能不全；放进一个不该开的包会污染整个会话的工具表。

    所以这里是丢弃而不是整体失败 —— 一个坏条目不该让技能装不上。
    """
    assert filter_pkgs(["/tools/evil"], VALID) == []
    print("test_overlay_filtering_drops_silently OK")


# ── 成功/失败的口径 ─────────────────────────────────────────────────────────

def test_success_payload_carries_both_ok_and_success():
    """执行端一路用 ok，工具层统一看 success —— 两边此处交汇，少给一个就会判反。"""
    r = success_payload(slug="s", packages=["/tools/fs"],
                        prepare_result={"skill_md_relative": "x/SKILL.md", "body_char_count": 12},
                        hint="记得读辅文")
    assert r["ok"] is True and r["success"] is True
    assert r["opened_tool_packages"] == ["/tools/fs"] and r["skill_md_relative"] == "x/SKILL.md"
    print("test_success_payload_carries_both_ok_and_success OK")


def test_only_an_explicit_failure_counts_as_failure():
    """判据是「明说了 success=False 且给了原因」。"""
    assert failed({"success": False, "error": "boom"})
    assert not failed({"success": False})              # 没给原因 —— 不当失败
    assert not failed({"success": True, "error": "warn"})
    print("test_only_an_explicit_failure_counts_as_failure OK")


def test_unrecognized_shapes_count_as_success():
    """结果结构由执行端版本决定。认不出就判失败的话，一次协议升级会把所有正常结果
    判成失败 —— 真正的失败执行端一定会明说。"""
    for shape in [None, "text", [], {}, {"ok": True}, 42]:
        assert not failed(shape), shape
    print("test_unrecognized_shapes_count_as_success OK")


# ── 翻译失败的拒绝 ───────────────────────────────────────────────────────────

def test_unlanded_actions_tell_the_model_to_upgrade_not_to_retry():
    """get_session / stop 是这个动作还没落地 —— 换 agent_type 也没用。"""
    for fn in ["subagent_get_session", "subagent_stop"]:
        r = untranslatable(function_name=fn, agent_type="claude", supported_types=["claude"])
        assert "升级" in r["error"] and "supported_agent_types" not in r, fn
    print("test_unlanded_actions_tell_the_model_to_upgrade_not_to_retry OK")


def test_unknown_agent_type_gets_the_supported_list():
    """附上支持列表，模型下一轮就能自己改对；不给的话它会拿另一个同样不支持的再试。"""
    r = untranslatable(function_name="subagent_start", agent_type="gpt5",
                       supported_types=["cursor", "claude"])
    assert r["supported_agent_types"] == ["claude", "cursor"]     # 排序稳定，便于比对
    assert "claude" in r["error"] and "gpt5" in r["error"]
    print("test_unknown_agent_type_gets_the_supported_list OK")


def test_all_refusals_carry_success_false():
    for r in [missing_slug_refusal(),
              untranslatable(function_name="subagent_stop", agent_type=None, supported_types=[]),
              untranslatable(function_name="subagent_start", agent_type=None, supported_types=[]),
              busy_refusal(session_id="s1", agent_type="codex", task_id="t1", spawner_conversation_id="c1")]:
        assert r["success"] is False and r["error"]
    print("test_all_refusals_carry_success_false OK")


# ── 同一 CLI 会话并发续接门禁 ─────────────────────────────────────────────────
# 忙 = 注册表 running **且** 那个 task 仍在运行集。少一个证据都放行——判忙方向保守。

def test_session_is_busy_only_when_registry_and_running_set_agree():
    rec = {"status": "running", "task_id": "t1"}
    assert live_task(session_rec=rec, running_task_ids=["t1", "t9"]) == "t1"
    print("test_session_is_busy_only_when_registry_and_running_set_agree OK")


def test_stale_running_status_without_live_task_is_not_busy():
    # task_finished 丢了 / 掉线对账已把 task 从运行集剔除：注册表还写着 running 也不算忙
    assert live_task(session_rec={"status": "running", "task_id": "t1"}, running_task_ids=[]) is None
    assert live_task(session_rec={"status": "running", "task_id": "t1"}, running_task_ids=["t2"]) is None
    print("test_stale_running_status_without_live_task_is_not_busy OK")


def test_finished_or_unknown_session_is_not_busy():
    assert live_task(session_rec={"status": "done", "task_id": "t1"}, running_task_ids=["t1"]) is None
    assert live_task(session_rec={"status": "running", "task_id": ""}, running_task_ids=["t1"]) is None
    assert live_task(session_rec=None, running_task_ids=["t1"]) is None
    assert live_task(session_rec="junk", running_task_ids=["t1"]) is None
    print("test_finished_or_unknown_session_is_not_busy OK")


def test_busy_refusal_names_the_running_task_and_the_way_out():
    r = busy_refusal(session_id="s1", agent_type="claude", task_id="t1", spawner_conversation_id="c1")
    assert r["error_code"] == "subagent_session_busy"
    assert r["running_task_id"] == "t1" and r["session_id"] == "s1" and r["agent_type"] == "claude"
    # 拒绝里必须给出「等 / 看进度 / force 顶替」三条出路，否则模型只会原样重试
    assert "subagent_done" in r["error"] and "subagent_get_session" in r["error"] and "force=true" in r["error"]
    print("test_busy_refusal_names_the_running_task_and_the_way_out OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-TOOL-PREP TESTS PASSED")
