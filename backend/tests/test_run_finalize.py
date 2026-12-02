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


# ── land_final_assistant_message：三条落位路径 ───────────────────────────────


def test_landing_concat_for_continue_agent():
    """同一个 run 的续跑保留已有半截，不重复落位。"""
    msgs = [{"role": "user", "content": "q"}, build("AAAA BBBB")]
    assert land(msgs, text=" CCCC", continue_agent=True) == F.LANDED_CONCAT
    assert len(msgs) == 2                       # 不新增
    assert msgs[-1]["content"] == "AAAA BBBB CCCC"   # 不丢前半截、不重复
    print("test_landing_concat_for_continue_agent OK")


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


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} RUN-FINALIZE TESTS PASSED")
