"""请求意图单测 —— 一个端点七种意图，判定错了整条路径就走反。

包含一个**穷举等价对拍**：把原来那个五项布尔式与新判定在全部 256 组组合上比对。
布尔重构就该这么验 —— 抽查几个用例正好会漏掉那些没人想过的组合。
"""
import itertools
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from conversation_system.request_intent import (  # noqa: E402
    Intent,
    classify,
    conflicting_fields,
)


def kind(body, *, v2=True, msg=False):
    return classify(body, is_chat_v2=v2, message_nonempty=msg)


# ── 带新发言 ─────────────────────────────────────────────────────────────────

def test_a_message_is_the_only_thing_that_makes_a_query():
    i = kind({}, msg=True)
    assert i is Intent.NEW_MESSAGE and i.carries_user_message and i.starts_execution
    print("test_a_message_is_the_only_thing_that_makes_a_query OK")


def test_no_other_intent_carries_a_user_message():
    """把它们塞成 Query 等于往历史里插一条并不存在的用户消息 —— 历史被污染，
    而且模型会以为用户刚说了话。"""
    for body, msg in [({"regenerate": True}, False), ({"continue_agent": True}, False),
                      ({"internal_resume_run_id": "r1"}, False),
                      ({"background_trigger": True}, False),
                      ({"resume_user_interaction": True}, False),
                      ({"subscribe_only": True}, False)]:
        assert not kind(body, msg=msg).carries_user_message, body
    print("test_no_other_intent_carries_a_user_message OK")


# ── 只接流 ───────────────────────────────────────────────────────────────────

def test_subscribe_only_does_not_start_execution():
    """换设备、刷新页面、断线重连 —— 执行早就在后台跑，来的只是一个新读者。"""
    i = kind({"subscribe_only": True})
    assert i is Intent.SUBSCRIBE and not i.starts_execution
    print("test_subscribe_only_does_not_start_execution OK")


def test_empty_v2_body_means_subscribe():
    """v2 下什么都不带是常态（刷新页面），不是参数错误。"""
    assert kind({}) is Intent.SUBSCRIBE
    print("test_empty_v2_body_means_subscribe OK")


def test_v1_has_no_subscribe_concept():
    """v1 没有 run 的概念，空 body 仍按新消息走，由下游报参数错误。"""
    assert kind({}, v2=False) is Intent.NEW_MESSAGE
    assert kind({"subscribe_only": True}, v2=False) is Intent.NEW_MESSAGE
    print("test_v1_has_no_subscribe_concept OK")


# ── 内部自调用 ───────────────────────────────────────────────────────────────

def test_internal_calls_win_over_body_noise():
    """服务端自己构造的请求语义明确，不该被 body 里其它字段干扰。"""
    noisy = {"internal_resume_run_id": "r1", "subscribe_only": True, "regenerate": True}
    assert kind(noisy, msg=True) is Intent.RESUME_RUN
    print("test_internal_calls_win_over_body_noise OK")


def test_internal_intents_are_marked_as_such():
    """分辨它有实际用处：这些请求不该受客户端版本网关、用户配额这类面向外部调用者的
    检查约束 —— 拦下它们等于拦下服务端自己的恢复流程。"""
    assert kind({"internal_resume_run_id": "r1"}).is_internal
    assert kind({"background_trigger": True}).is_internal
    assert kind({"resume_user_interaction": True}).is_internal
    assert not kind({}, msg=True).is_internal
    assert not kind({"subscribe_only": True}).is_internal
    print("test_internal_intents_are_marked_as_such OK")


def test_internal_intents_are_v2_only():
    """v1 上不存在 run，这些内部形态无从谈起。"""
    for body in [{"internal_resume_run_id": "r1"}, {"background_trigger": True},
                 {"resume_user_interaction": True}]:
        assert not kind(body, v2=False).is_internal, body
    print("test_internal_intents_are_v2_only OK")


def test_blank_resume_id_is_not_a_resume():
    """空串不是 run_id —— 当成 resume 会拿着空身份去接管一轮。"""
    for blank in ["", "   ", None]:
        assert kind({"internal_resume_run_id": blank}) is not Intent.RESUME_RUN
    print("test_blank_resume_id_is_not_a_resume OK")


def test_flags_must_be_exactly_true():
    """"true" / 1 / "yes" 都不算 —— 松了的话一个拼错的字段就能把请求送去别的分支。"""
    for junk in ["true", 1, "yes", {}, [1]]:
        assert kind({"background_trigger": junk}) is not Intent.BACKGROUND_TRIGGER, junk
        assert kind({"regenerate": junk}) is not Intent.REGENERATE, junk
    print("test_flags_must_be_exactly_true OK")


# ── 重新生成不是一种 query ───────────────────────────────────────────────────

def test_regenerate_starts_execution_without_a_query():
    """架构上是「截断历史」+「起一轮执行」两个动作，只是 HTTP 上合成了一个请求。"""
    i = kind({"regenerate": True})
    assert i is Intent.REGENERATE and i.starts_execution and not i.carries_user_message
    print("test_regenerate_starts_execution_without_a_query OK")


def test_continue_is_its_own_intent():
    i = kind({"continue_agent": True})
    assert i is Intent.CONTINUE and i.starts_execution
    print("test_continue_is_its_own_intent OK")


# ── 冲突 ─────────────────────────────────────────────────────────────────────

def test_conflicts_name_the_offending_fields():
    """这些请求多半来自别人写的客户端 —— 告诉他哪几个字段打架，他才知道去掉哪个。"""
    got = conflicting_fields({"regenerate": True, "continue_agent": True}, message_nonempty=True)
    assert set(got) == {"message", "regenerate", "continue_agent"}
    print("test_conflicts_name_the_offending_fields OK")


def test_a_single_request_is_not_a_conflict():
    for body, msg in [({"regenerate": True}, False), ({}, True), ({}, False)]:
        assert conflicting_fields(body, message_nonempty=msg) == []
    print("test_a_single_request_is_not_a_conflict OK")


# ── 穷举等价对拍 ─────────────────────────────────────────────────────────────

def _legacy_is_subscribe(b, v2, msg):
    """重构前那个五项布尔式，逐字照抄。"""
    internal_resume = bool(str(b.get("internal_resume_run_id") or "").strip()) and v2
    background_trigger = (b.get("background_trigger") is True) and v2
    resume_interaction = (b.get("resume_user_interaction") is True) and v2
    return (
        v2 and not internal_resume and not background_trigger and not resume_interaction
        and (bool(b.get("subscribe_only"))
             or (not msg and b.get("regenerate") is not True
                 and b.get("continue_agent") is not True))
    )


def test_exhaustive_equivalence_with_the_old_boolean():
    """全部 256 组组合上与原条件式等价。

    抽查几个用例正好会漏掉那些没人想过的组合 —— 而「没人想过」恰恰是这种五项布尔式
    出错的地方。
    """
    fields = ["internal_resume_run_id", "background_trigger", "resume_user_interaction",
              "subscribe_only", "regenerate", "continue_agent"]
    checked = 0
    for values in itertools.product([None, True], repeat=len(fields)):
        for v2 in (True, False):
            for msg in (True, False):
                body = {
                    f: (("r1" if f.endswith("_id") else True) if v else None)
                    for f, v in zip(fields, values)
                }
                expected = _legacy_is_subscribe(body, v2, msg)
                actual = not classify(body, is_chat_v2=v2, message_nonempty=msg).starts_execution
                assert actual == expected, (body, v2, msg)
                checked += 1
    assert checked == 256
    print(f"test_exhaustive_equivalence_with_the_old_boolean OK ({checked} 组)")




# ── ChatRequest：解析 + 组合校验（端点塌缩第 1 项迁入后可直接单测）──────────

from fastapi import HTTPException as _HTTPExc  # noqa: E402
from conversation_system.request_intent import parse_chat_request  # noqa: E402


def _parse(body, path="/api/conversations/c1/chat_v2", header=None):
    return parse_chat_request(body, path=path, device_header=header)


def _expect_400(body, needle):
    try:
        _parse(body).validate()
    except _HTTPExc as e:
        assert e.status_code == 400 and needle in str(e.detail), e.detail
        return
    raise AssertionError(f"应 400（{needle}）: {body}")


def test_parse_normalization():
    r = _parse({"message": "hi", "thinking_strength": "AUTO", "replay_from": "x",
                "run_id": " r1 "}, header=" dev9 ")
    assert r.is_chat_v2 and r.msg_nonempty
    assert r.thinking_strength is None          # auto → None（老前端兼容）
    assert r.replay_from == 0                    # 非法值静默归 0
    assert r.run_id_from_client == "r1"
    assert r.active_device_id == "dev9"          # body 无 device_id → header 回退
    r2 = _parse({"message": "hi", "device_id": "body-dev"}, header="hdr-dev")
    assert r2.active_device_id == "body-dev"     # body 优先
    assert not _parse({"message": "hi"}, path="/api/conversations/c1/chat").is_chat_v2
    print("test_parse_normalization OK")


def test_validate_mutual_exclusions():
    _expect_400({}, "Message is required")
    _expect_400({"background_trigger": True, "message": "x"}, "background_trigger cannot combine")
    _expect_400({"resume_user_interaction": True, "regenerate": True}, "resume_user_interaction cannot combine")
    _expect_400({"internal_resume_run_id": "r", "message": "x"}, "internal_resume_run_id cannot combine")
    _expect_400({"continue_agent": True, "message": "x"}, "continue_agent cannot combine")
    _expect_400({"regenerate": True, "message": ""}, "Edited message cannot be empty")
    # 合法组合不抛
    _parse({"message": "hi"}).validate()
    _parse({"regenerate": True}).validate()                       # 无编辑正文的重答
    _parse({"background_trigger": True}).validate()
    _parse({"internal_resume_run_id": "r_x"}).validate()
    print("test_validate_mutual_exclusions OK")


def test_validate_image_cap():
    from tools.message_normalize import _chat_multimodal_max_images
    cap = _chat_multimodal_max_images()
    imgs = [{"type": "image_url", "image_url": {"url": f"u{i}"}} for i in range(cap + 1)]
    _expect_400({"message": imgs + [{"type": "text", "text": "看图"}]}, "图片数量超过上限")
    ok = [{"type": "image_url", "image_url": {"url": "u"}}, {"type": "text", "text": "k"}]
    _parse({"message": ok}).validate()
    print("test_validate_image_cap OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} REQUEST-INTENT TESTS PASSED")
