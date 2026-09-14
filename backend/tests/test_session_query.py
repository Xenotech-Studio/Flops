"""Session / Query 单测 —— 验证新架构的核心判定是否自洽。

两条设计主张在这里被钉住：

1. **「续写」与「重新生成」不需要调用方声明**，从会话状态即可判定
   （``ends_with_open_reply``）。今天那个"续写内容拼两遍"的 bug 根源正是
   标志与状态可以不一致。
2. **截断的防误伤是框架属性**，判据是「会不会丢掉用户自己写的消息」——
   丢助手回答正是重新生成的本意，丢用户产出才需要征得同意。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.entities.query import Contributor, Query  # noqa: E402
from flops_agent.entities.session import (  # noqa: E402
    MessageNotFound,
    Session,
    TruncationNeedsConsent,
)


def U(mid, text="q", meta=False):
    m = {"external_id": mid, "role": "user", "content": text}
    if meta:
        m["is_system"] = True
    return m


def A(mid, text="a", tool_calls=None):
    m = {"external_id": mid, "role": "assistant", "content": text}
    if tool_calls:
        m["tool_calls"] = tool_calls
    return m


def sess(*msgs):
    """带防误伤开关的会话（该开关默认关，这里显式打开以测其行为）。"""
    return Session("c1", owner_id="u1", messages=list(msgs), guard_user_message_loss=True)


# ── 「续写 vs 重新生成」由状态判定 ────────────────────────────────────────────

def test_open_reply_detected_from_state():
    assert sess(U("u1"), A("a1")).ends_with_open_reply is True      # 尾条是回复 → 续写
    assert sess(U("u1")).ends_with_open_reply is False              # 尾条是提问 → 新起一轮
    assert sess().ends_with_open_reply is False                     # 空会话
    print("test_open_reply_detected_from_state OK")


def test_tool_call_turn_is_not_an_open_reply():
    # 带 tool_calls 的助手轮是「等工具结果」的中间态，下一步是执行工具而非续写正文
    s = sess(U("u1"), A("a1", tool_calls=[{"id": "c1"}]))
    assert s.ends_with_open_reply is False
    print("test_tool_call_turn_is_not_an_open_reply OK")


# ── 按 id 寻址 ───────────────────────────────────────────────────────────────

def test_index_of_and_not_found():
    s = sess(U("u1"), A("a1"), U("u2"))
    assert s.index_of("u2") == 2
    try:
        s.index_of("nope")
    except MessageNotFound:
        print("test_index_of_and_not_found OK")
        return
    raise AssertionError("应当抛 MessageNotFound")


# ── 截断防误伤：判据是「会不会丢用户产出」───────────────────────────────────

def test_truncate_after_drops_assistant_freely():
    # 重新生成的常态：只丢助手回答，无需同意
    s = sess(U("u1"), A("a1"))
    assert s.truncate_after("u1") == 1
    assert [m["external_id"] for m in s.messages] == ["u1"]
    print("test_truncate_after_drops_assistant_freely OK")


def test_truncate_after_blocks_when_user_messages_lost():
    s = sess(U("u1"), A("a1"), U("u2"), A("a2"), U("u3"))
    try:
        s.truncate_after("u1")
    except TruncationNeedsConsent as e:
        assert e.dropped == 4
        assert e.dropped_user_messages == 2       # u2 / u3
        assert e.total == 5
        assert len(s.messages) == 5               # 未同意 → 一条没动
        print("test_truncate_after_blocks_when_user_messages_lost OK")
        return
    raise AssertionError("应当要求同意")


def test_truncate_after_proceeds_with_consent():
    s = sess(U("u1"), A("a1"), U("u2"), A("a2"))
    assert s.truncate_after("u1", consent=True) == 3
    assert [m["external_id"] for m in s.messages] == ["u1"]
    print("test_truncate_after_proceeds_with_consent OK")


def test_meta_user_messages_are_not_user_output():
    # 系统注入的元消息（任务事件、skill 正文…）role 也是 user，但不是用户产出
    s = sess(U("u1"), A("a1"), U("m1", meta=True))
    assert s.truncate_after("u1") == 2             # 不需要同意
    print("test_meta_user_messages_are_not_user_output OK")


def test_truncate_before_includes_target():
    s = sess(U("u1"), A("a1"), U("u2"), A("a2"))
    assert s.truncate_before("u2", consent=True) == 2
    assert [m["external_id"] for m in s.messages] == ["u1", "a1"]
    print("test_truncate_before_includes_target OK")


def test_truncate_before_target_user_counts_as_loss():
    # 编辑后重新生成：目标 user 消息本身会被丢，故默认也要求同意
    s = sess(U("u1"), A("a1"))
    try:
        s.truncate_before("u1")
    except TruncationNeedsConsent as e:
        assert e.dropped_user_messages == 1
        print("test_truncate_before_target_user_counts_as_loss OK")
        return
    raise AssertionError("应当要求同意")


# ── Query：只有「贡献」才是 Query ────────────────────────────────────────────

def test_query_emptiness():
    assert Query().is_empty is True                       # 空 = 从现状接着跑
    assert Query.text("  ").is_empty is True
    assert Query.text("hi").is_empty is False
    assert Query(attachments=[{"url": "x"}]).is_empty is False
    assert Query(refs=[{"doc": "d1"}]).is_empty is False
    assert Query(content=[{"type": "text"}]).is_empty is False
    print("test_query_emptiness OK")


def test_query_contributor_and_initiation():
    assert Query.text("hi").by is Contributor.USER
    assert Query.answer(["是"]).by is Contributor.ANSWER
    assert Query.event({"task": "done"}).by is Contributor.SYSTEM_EVENT
    assert Query.text("hi").is_user_initiated is True
    assert Query.answer(["是"]).is_user_initiated is True   # 回答也是用户在等
    assert Query.event({}).is_user_initiated is False       # 没人在等
    print("test_query_contributor_and_initiation OK")


def test_guard_defaults_off():
    """开关默认关 —— 需要产品层配合的保护，不该让没适配的人踩坑。"""
    s = Session("c1", messages=[U("u1"), A("a1"), U("u2")])   # 默认关
    assert s.truncate_after("u1") == 2          # 丢了 u2 也不拦
    assert [m["external_id"] for m in s.messages] == ["u1"]
    assert Session("c2").guard_user_message_loss is False     # 默认关：不适配也不会被莫名其妙拦住
    print("test_guard_defaults_off OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} SESSION/QUERY TESTS PASSED")
