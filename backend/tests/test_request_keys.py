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


def raises(exc_type, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except exc_type as e:
        return str(e)
    raise AssertionError(f"本该抛 {exc_type.__name__}")


# ── 加密状态判定：判断不出来必须拒绝 ────────────────────────────────────────


def test_unreadable_meta_refuses_instead_of_assuming_plain():
    """本轮修的方向错误。

    原实现是 try/except: pass，于是读失败 / meta 损坏时 encrypted 保持 False ——
    一场加密对话被当成未加密，这一轮的消息以明文写进去。而那段代码的注释写的正是
    「挡住明文写进加密 conv」，方向恰好反了。
    """
    for bad in ["{不是 json", "[]", '"字符串"', "123", "null"]:
        raises(CryptoStateUnknown, conversation_crypto_state, bad)
    print("test_unreadable_meta_refuses_instead_of_assuming_plain OK")


def test_unreadable_agent_record_refuses():
    raises(CryptoStateUnknown, agent_is_encrypted, "{坏")
    raises(CryptoStateUnknown, agent_is_encrypted, "[]")
    print("test_unreadable_agent_record_refuses OK")


# ── 解包 ─────────────────────────────────────────────────────────────────────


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


# ── 恢复路径 ─────────────────────────────────────────────────────────────────


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} REQUEST-KEY TESTS PASSED")
