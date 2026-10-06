"""run_finalize 单测 —— 把"继续生成内容拼两遍"那类 bug 钉在纯函数层。

2026-07-21 的真实事故：框架循环已 append 纯文本尾轮，收尾整形又按"尾轮尚未落位"
的假设走了一遍，续写模式下内容拼两遍 + 多留一条消息。当时是靠端到端 golden 才
发现的；下面 test_landing_* 那组把三条落位路径逐条钉死，同类回归秒级可见。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system import run_finalize as F  # noqa: E402
from agent.conversation_system import title_agent as T  # noqa: E402  —— 标题触发/输入整形已并入 title_agent

RUN = "run-1"


def build(content):
    """模拟 _assistant_with_reasoning：造一条带 run_id 的纯文本 assistant。"""
    return {"role": "assistant", "content": content, "run_id": RUN}


def land(messages, text="new", reasoning="", meta=None, continue_agent=False):
    return F.land_final_assistant_message(
        messages, text=text, reasoning=reasoning, call_meta=meta,
        continue_agent=continue_agent, build_message=build,
    )


# ── drop_kernel_appended_tail ────────────────────────────────────────────────

def test_drop_tail_removes_own_run_plain_assistant():
    msgs = [{"role": "user", "content": "q"}, build("partial")]
    assert F.drop_kernel_appended_tail(msgs, RUN) is True
    assert len(msgs) == 1
    print("test_drop_tail_removes_own_run_plain_assistant OK")


def test_drop_tail_keeps_other_run_message():
    # 续写场景：尾条是上一轮遗留的半截，run_id 不同 → 绝不能摘
    msgs = [{"role": "assistant", "content": "AAAA", "run_id": "run-0"}]
    assert F.drop_kernel_appended_tail(msgs, RUN) is False
    assert len(msgs) == 1
    print("test_drop_tail_keeps_other_run_message OK")


def test_drop_tail_keeps_tool_call_turn_and_empty():
    msgs = [{"role": "assistant", "tool_calls": [{"id": "c1"}], "run_id": RUN}]
    assert F.drop_kernel_appended_tail(msgs, RUN) is False
    assert F.drop_kernel_appended_tail([], RUN) is False
    print("test_drop_tail_keeps_tool_call_turn_and_empty OK")


# ── land_final_assistant_message：三条落位路径 ───────────────────────────────

def test_landing_noop_when_nothing_to_land():
    msgs = [{"role": "user", "content": "q"}]
    assert land(msgs, text="", reasoning="  ") == F.LANDED_NONE
    assert len(msgs) == 1
    print("test_landing_noop_when_nothing_to_land OK")


def test_landing_append_after_tool_call_turn():
    msgs = [{"role": "assistant", "tool_calls": [{"id": "c1"}]}]
    assert land(msgs, text="answer") == F.LANDED_APPEND
    assert len(msgs) == 2 and msgs[-1]["content"] == "answer"
    print("test_landing_append_after_tool_call_turn OK")


def test_landing_append_on_empty_or_user_tail():
    msgs = []
    assert land(msgs, text="a") == F.LANDED_APPEND and len(msgs) == 1
    msgs = [{"role": "user", "content": "q"}]
    assert land(msgs, text="a") == F.LANDED_APPEND and len(msgs) == 2
    print("test_landing_append_on_empty_or_user_tail OK")


def test_landing_concat_for_continue_agent():
    """同一个 run 的续跑保留已有半截，不重复落位。"""
    msgs = [{"role": "user", "content": "q"}, build("AAAA BBBB")]
    assert land(msgs, text=" CCCC", continue_agent=True) == F.LANDED_CONCAT
    assert len(msgs) == 2                       # 不新增
    assert msgs[-1]["content"] == "AAAA BBBB CCCC"   # 不丢前半截、不重复
    print("test_landing_concat_for_continue_agent OK")


def test_landing_replace_for_normal_run():
    msgs = [build("占位")]
    assert land(msgs, text="final") == F.LANDED_REPLACE
    assert len(msgs) == 1 and msgs[-1]["content"] == "final"
    print("test_landing_replace_for_normal_run OK")


def test_landing_reasoning_set_and_cleared():
    msgs = [{**build("x"), "reasoning_content": "旧思考"}]
    land(msgs, text="y", reasoning="新思考")
    assert msgs[-1]["reasoning_content"] == "新思考"
    land(msgs, text="z", reasoning="   ")       # 空白思考 → 清掉残留
    assert "reasoning_content" not in msgs[-1]
    print("test_landing_reasoning_set_and_cleared OK")


def test_landing_attaches_call_meta():
    msgs = [build("x")]
    land(msgs, text="y", meta={"model": "m1"})
    assert msgs[-1]["metadata"]["llm"] == {"model": "m1"}
    print("test_landing_attaches_call_meta OK")


def test_landing_reasoning_only_still_lands():
    # 只有思考没有正文也要落位（思考模式模型直接以 tool_calls 收尾的场景）
    msgs = [{"role": "user", "content": "q"}]
    assert land(msgs, text="", reasoning="想了想") == F.LANDED_APPEND
    print("test_landing_reasoning_only_still_lands OK")


def test_new_run_never_changes_previous_message_identity_or_content():
    for old_run in (None, "older-run"):
        for continuing in (False, True):
            old = {"role": "assistant", "content": "original", "_msg_id": "original-id"}
            if old_run:
                old["run_id"] = old_run
            messages = [dict(old)]
            assert land(messages, text="new work", continue_agent=continuing) == F.LANDED_APPEND
            assert messages == [old, build("new work")]


# ── 标题 agent 触发判定 ──────────────────────────────────────────────────────

CHAT = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]


def test_title_agent_runs_for_normal_conversation():
    assert T.should_run_title_agent({}, CHAT) is True
    print("test_title_agent_runs_for_normal_conversation OK")


def test_title_agent_skipped_when_user_set_title():
    assert T.should_run_title_agent({"title_user_set": True}, CHAT) is False
    print("test_title_agent_skipped_when_user_set_title OK")


def test_title_agent_skipped_for_fresh_fork():
    conv = {"forked_from": {"user_msg_count_at_fork": 5}}
    msgs = CHAT + [{"role": "user", "content": "q2"}]     # fork 后才 1 条新 user
    assert T.should_run_title_agent(conv, msgs) is False
    # 续聊满 3 条 user 后放行
    many = [{"role": "user", "content": f"q{i}"} for i in range(8)]
    assert T.should_run_title_agent(conv, many) is True
    print("test_title_agent_skipped_for_fresh_fork OK")


def test_title_agent_skipped_without_messages():
    assert T.should_run_title_agent({}, []) is False
    assert T.should_run_title_agent({}, [{"role": "tool", "content": "x"}]) is False
    print("test_title_agent_skipped_without_messages OK")


def test_build_title_agent_input_filters_roles():
    msgs = CHAT + [{"role": "tool", "content": "ignored"}]
    out = T.build_title_agent_input(msgs)
    assert [m["role"] for m in out] == ["user", "assistant"]
    print("test_build_title_agent_input_filters_roles OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} RUN-FINALIZE TESTS PASSED")
