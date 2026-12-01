"""regenerate_prep 单测 —— 拆细之后才写得出来的那种测试。

原先这套逻辑埋在 chat_stream 的 167 行 if 分支里，只能靠端到端 golden 间接覆盖；
拆成纯函数后每一步都能直接喂输入验输出，边界条件（越界 / 空历史 / isMeta 尾随 /
非最新目标）一条条钉死。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from fastapi import HTTPException  # noqa: E402

from agent.conversation_system import regenerate_prep as R  # noqa: E402


def U(text, meta=False):
    m = {"role": "user", "content": text}
    if meta:
        m["isMeta"] = True
    return m


def A(text):
    return {"role": "assistant", "content": text}


# 典型历史：u0 / a / u1 / a / u2(+isMeta 尾随) / a
HIST = [U("q0"), A("a0"), U("q1"), A("a1"), U("q2"), U("meta", meta=True), A("a2")]


def test_parse_after_user_index():
    assert R.parse_after_user_index({"after_user_index": 2}) == 2
    assert R.parse_after_user_index({"after_user_index": "2"}) == 2
    assert R.parse_after_user_index({}) is None
    assert R.parse_after_user_index({"after_user_index": "x"}) is None   # 非法当没传
    assert R.parse_after_user_index({"after_user_index": None}) is None
    print("test_parse_after_user_index OK")


def test_standalone_user_indices_skips_meta():
    assert R.standalone_user_indices(HIST) == [0, 2, 4]   # isMeta 的那条不算
    assert R.standalone_user_indices([]) == []
    print("test_standalone_user_indices_skips_meta OK")


def test_locate_target_user_index():
    assert R.locate_target_user_index(HIST, 0) == 0
    assert R.locate_target_user_index(HIST, 2) == 4
    assert R.locate_target_user_index(HIST, 3) is None     # 越界
    assert R.locate_target_user_index(HIST, -1) is None
    print("test_locate_target_user_index OK")


def test_guard_allows_latest_target():
    R.guard_non_latest_regenerate(HIST, 2, {})             # 最新一条 → 放行
    R.guard_non_latest_regenerate(HIST, None, {})          # 没传 → 放行
    print("test_guard_allows_latest_target OK")


def test_guard_blocks_non_latest_without_confirm():
    try:
        R.guard_non_latest_regenerate(HIST, 0, {})
    except HTTPException as e:
        assert e.status_code == 409
        assert e.detail["error"] == "non_latest_regenerate_requires_confirm"
        assert e.detail["latest_user_index"] == 2
        assert e.detail["messages_to_drop"] == len(HIST) - 1
        assert e.detail["user_messages_to_drop"] == 2      # q1 / q2
        print("test_guard_blocks_non_latest_without_confirm OK")
        return
    raise AssertionError("应当抛 409")


def test_guard_bypassed_by_confirm_flags():
    R.guard_non_latest_regenerate(HIST, 0, {"confirm_non_latest_regenerate": True})
    R.guard_non_latest_regenerate(HIST, 0, {"force_truncate": True})
    print("test_guard_bypassed_by_confirm_flags OK")


def test_truncate_to_user_index_includes_trailing_meta():
    out, hit = R.truncate_to_user_index(HIST, 2)
    assert hit and [m["content"] for m in out] == ["q0", "a0", "q1", "a1", "q2", "meta"]
    out, hit = R.truncate_to_user_index(HIST, 0)
    assert hit and [m["content"] for m in out] == ["q0"]
    print("test_truncate_to_user_index_includes_trailing_meta OK")


def test_truncate_to_user_index_miss_returns_unchanged():
    out, hit = R.truncate_to_user_index(HIST, 9)
    assert not hit and out is HIST                          # 越界 → 原样交回，由调用方回退
    out, hit = R.truncate_to_user_index(HIST, None)
    assert not hit and out is HIST
    print("test_truncate_to_user_index_miss_returns_unchanged OK")


def test_truncate_to_last_user():
    out = R.truncate_to_last_user(HIST)
    assert [m["content"] for m in out] == ["q0", "a0", "q1", "a1", "q2", "meta"]
    print("test_truncate_to_last_user OK")


def test_truncate_to_last_user_raises_when_no_user():
    try:
        R.truncate_to_last_user([A("only assistant")])
    except HTTPException as e:
        assert e.status_code == 400
        print("test_truncate_to_last_user_raises_when_no_user OK")
        return
    raise AssertionError("应当抛 400")


def test_title_from_user_message():
    assert R.title_from_user_message("hello") == "hello"
    assert R.title_from_user_message("x" * 80) == "x" * 50            # 截断到 50
    assert R.title_from_user_message([{"type": "image_url", "image_url": {}}]) == "图片"
    assert R.title_from_user_message([{"type": "text", "text": "hi"}]) == "hi"
    print("test_title_from_user_message OK")


def test_flops_session_user_turn_excludes_injection():
    """回归：FlopsSession.is_user_turn 必须与前端 _is_standalone_user_turn 同口径
    —— arrival=='injection' 的 user 消息不算独立回合。否则重答「最新一轮」时，
    尾部被折叠的 injection 消息会被框架当成「会丢的用户消息」→ 凭空弹「丢 0 条」确认。"""
    import sys, os
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from agent.conversation_system.flops_session import FlopsSession
    from flops_agent.entities.session import TruncationNeedsConsent

    def M(role, txt, **kw):
        return {"role": role, "content": txt, "_msg_id": txt, **kw}

    # u0 / a0 / injection-user / a1  —— 只有 u0 是独立回合
    s = FlopsSession("c", messages=[
        M("user", "u0"), M("assistant", "a0"),
        M("user", "inj", arrival="injection"), M("assistant", "a1"),
    ])
    assert [s.messages[i]["content"] for i in s.user_turns()] == ["u0"]
    # 重答最新独立回合（-1=u0）：尾部只有 injection-user + assistant → 无独立 user 丢失
    s.rewind_to_user_turn(-1)          # 不该抛 TruncationNeedsConsent
    # 对照：真丢一条独立 user 仍要 consent
    s2 = FlopsSession("c", messages=[
        M("user", "u0"), M("assistant", "a0"), M("user", "u1"), M("assistant", "a1"),
    ])
    try:
        s2.rewind_to_user_turn(0)
    except TruncationNeedsConsent as e:
        assert e.dropped_user_messages == 1
        print("test_flops_session_user_turn_excludes_injection OK")
        return
    raise AssertionError("真丢独立 user 应抛 TruncationNeedsConsent")



def test_standard_reply_regenerates_from_the_exact_website_receipt():
    from agent.conversation_system.flops_session import FlopsSession

    def receipt(phase):
        return {"role": "user", "isMeta": True, "kind": "task_event", "arrival": "injection",
                "_msg_id": phase, "task_event": {"kind": "external_wait", "phase": phase, "task_id": "same-wait"}}

    session = FlopsSession("synthetic", messages=[
        {"role": "user", "_msg_id": "question", "content": "question"},
        receipt("registered"), receipt("terminal"),
        {"role": "assistant", "_msg_id": "reply", "content": "reply",
         "metadata": {"background_event_anchor": "terminal"}},
    ])
    session.rewind_to_reply("reply")
    assert [m["_msg_id"] for m in session.messages] == ["question", "registered", "terminal"]


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} REGENERATE-PREP TESTS PASSED")
