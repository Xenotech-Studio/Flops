"""每请求密钥解包单测 —— 零知识加密的入口闸门。

这里的失败方向决定一件不可逆的事：**明文会不会被写进一场加密对话**。写进去之后密文
明文混在同一场对话里，既解不出统一视图，也说不清哪些内容曾以明文存在过。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system.request_keys import (  # noqa: E402
    KEY_LENGTH,
    CryptoStateUnknown,
    KeyUnwrapError,
    agent_is_encrypted,
    conversation_crypto_state,
    resolve_key,
    unwrap_key,
)

GOOD_KEY = b"k" * KEY_LENGTH
WIRE = "d29ya3M="                     # base64("works")


def good_decrypt(_raw):
    return GOOD_KEY


def raises(exc_type, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except exc_type as e:
        return str(e)
    raise AssertionError(f"本该抛 {exc_type.__name__}")


# ── 加密状态判定：判断不出来必须拒绝 ────────────────────────────────────────

def test_encrypted_flag_and_bound_agent_are_read():
    enc, agent = conversation_crypto_state(json.dumps({"encrypted": True, "bound_agent_id": " a1 "}))
    assert enc is True and agent == "a1"
    print("test_encrypted_flag_and_bound_agent_are_read OK")


def test_plain_conversation_reads_as_plain():
    assert conversation_crypto_state(json.dumps({"encrypted": False})) == (False, None)
    assert conversation_crypto_state(json.dumps({})) == (False, None)
    print("test_plain_conversation_reads_as_plain OK")


def test_absent_meta_is_a_new_conversation_not_an_unknown():
    """新对话还没有 meta —— 那是确定的「未加密」，不是「不知道」。"""
    assert conversation_crypto_state(None) == (False, None)
    assert conversation_crypto_state("") == (False, None)
    print("test_absent_meta_is_a_new_conversation_not_an_unknown OK")


def test_unreadable_meta_refuses_instead_of_assuming_plain():
    """本轮修的方向错误。

    原实现是 try/except: pass，于是读失败 / meta 损坏时 encrypted 保持 False ——
    一场加密对话被当成未加密，这一轮的消息以明文写进去。而那段代码的注释写的正是
    「挡住明文写进加密 conv」，方向恰好反了。
    """
    for bad in ["{不是 json", "[]", '"字符串"', "123", "null"]:
        raises(CryptoStateUnknown, conversation_crypto_state, bad)
    print("test_unreadable_meta_refuses_instead_of_assuming_plain OK")


def test_unknown_state_error_says_why():
    msg = raises(CryptoStateUnknown, conversation_crypto_state, "{坏")
    assert "无法确认" in msg
    print("test_unknown_state_error_says_why OK")


def test_missing_agent_record_is_definitely_plain():
    """没有这个 agent 就没有要保护的东西 —— 这是结论，不是未知。"""
    assert agent_is_encrypted(None) is False and agent_is_encrypted("") is False
    print("test_missing_agent_record_is_definitely_plain OK")


def test_unreadable_agent_record_refuses():
    raises(CryptoStateUnknown, agent_is_encrypted, "{坏")
    raises(CryptoStateUnknown, agent_is_encrypted, "[]")
    print("test_unreadable_agent_record_refuses OK")


# ── 解包 ─────────────────────────────────────────────────────────────────────

def test_valid_wire_unwraps():
    assert unwrap_key(WIRE, label="K_conv", decrypt=good_decrypt) == GOOD_KEY
    print("test_valid_wire_unwraps OK")


def test_missing_wire_names_the_field_to_add():
    """客户端要知道补哪个字段 —— 一句「参数错误」它无从下手。"""
    msg = raises(KeyUnwrapError, unwrap_key, "", label="K_conv", decrypt=good_decrypt)
    assert "k_conv_wire" in msg
    msg2 = raises(KeyUnwrapError, unwrap_key, None, label="K_agent", decrypt=good_decrypt)
    assert "k_agent_wire" in msg2
    print("test_missing_wire_names_the_field_to_add OK")


def test_wrong_length_is_refused():
    """长度不对说明解出来的不是钥匙 —— 绝不能拿去当钥匙用。"""
    for bad_len in (0, 16, 31, 33, 64):
        msg = raises(KeyUnwrapError, unwrap_key, WIRE, label="K_conv",
                     decrypt=lambda _r, n=bad_len: b"x" * n)
        assert "32 bytes" in msg
    print("test_wrong_length_is_refused OK")


def test_decrypt_failure_is_reported_not_swallowed():
    def boom(_raw):
        raise ValueError("私钥不匹配")

    msg = raises(KeyUnwrapError, unwrap_key, WIRE, label="K_conv", decrypt=boom)
    assert "K_conv decrypt failed" in msg and "私钥不匹配" in msg
    print("test_decrypt_failure_is_reported_not_swallowed OK")


def test_bad_base64_is_refused():
    raises(KeyUnwrapError, unwrap_key, "!!!not base64!!!", label="K_conv", decrypt=good_decrypt)
    print("test_bad_base64_is_refused OK")


def test_labels_distinguish_the_two_keys():
    """两把钥匙的失败要能分辨，否则客户端不知道该补哪个。"""
    conv = raises(KeyUnwrapError, unwrap_key, WIRE, label="K_conv",
                  decrypt=lambda _r: b"short")
    agent = raises(KeyUnwrapError, unwrap_key, WIRE, label="K_agent",
                   decrypt=lambda _r: b"short")
    assert "K_conv" in conv and "K_agent" in agent
    print("test_labels_distinguish_the_two_keys OK")


# ── 恢复路径 ─────────────────────────────────────────────────────────────────

def test_existing_key_is_reused_without_a_wire():
    """进程重启后的恢复是服务端自调用，body 里没有 wire。

    不允许复用的话，每次热加载都会让所有加密对话的续跑失败。
    """
    assert resolve_key(label="K_conv", wire_b64=None, existing=GOOD_KEY,
                       decrypt=good_decrypt) == GOOD_KEY
    print("test_existing_key_is_reused_without_a_wire OK")


def test_existing_key_wins_over_the_wire():
    """两者都有时用现成的 —— 它是本进程已验证过的，wire 还要再解一次。"""
    other = b"z" * KEY_LENGTH
    assert resolve_key(label="K_conv", wire_b64=WIRE, existing=other,
                       decrypt=good_decrypt) == other
    print("test_existing_key_wins_over_the_wire OK")


def test_no_existing_key_falls_back_to_the_wire():
    assert resolve_key(label="K_conv", wire_b64=WIRE, existing=None,
                       decrypt=good_decrypt) == GOOD_KEY
    raises(KeyUnwrapError, resolve_key, label="K_conv", wire_b64=None,
           existing=None, decrypt=good_decrypt)
    print("test_no_existing_key_falls_back_to_the_wire OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} REQUEST-KEY TESTS PASSED")
