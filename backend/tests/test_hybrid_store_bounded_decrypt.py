"""有界解密（P3 简化版）回归：hybrid_store.load_merged_conversation 只解密摘要边界
之后的尾巴，边界之前的历史保留密文形态；无有效活跃摘要时退回全量解密（安全默认）。

用临时 SQLite 文件（FLOPS_SQLITE_PATH，import infra.sqlite 之前设好）+ 真实
encrypt_message_for_storage 造密文 fixture，不碰生产库。

Run: ``python3 backend/tests/test_hybrid_store_bounded_decrypt.py``（无需 pytest）。
"""
from __future__ import annotations

import os
import secrets
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))  # repo root：config.py 在这
sys.path.insert(0, os.path.join(_HERE, ".."))

_TMPDIR = tempfile.mkdtemp(prefix="flops_hybrid_store_test_")
os.environ["FLOPS_SQLITE_PATH"] = os.path.join(_TMPDIR, "test.sqlite")

from infra import redis_clients  # noqa: E402
from agent.conversation_system.data import conversation as conversation_data  # noqa: E402
from agent.conversation_system.data import message as message_data  # noqa: E402
from agent.conversation_system.data import compaction as compaction_data  # noqa: E402
from agent.conversation_system.data import hybrid_store  # noqa: E402
from agent.conversation_system.message_crypto import encrypt_message_for_storage  # noqa: E402
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv  # noqa: E402

conversation_data.init_schema()
message_data.init_schema()
compaction_data.init_schema()
redis_clients.redis_client_user = None  # 测试不连 Redis，hybrid_store 的 cache-aside 分支自动跳过

K_CONV = secrets.token_bytes(32)
USER_ID = "test_user"


def _upsert_conv(conv_id: str, *, active_summary_id: str | None = None) -> None:
    """save_conversation 是全字段 upsert；建会话、之后改 active_context_summary_id
    都调这个，FK 要求会话先于消息/摘要存在。"""
    conversation_data.save_conversation({
        "id": conv_id,
        "user_id": USER_ID,
        "encrypted": True,
        "active_context_summary_id": active_summary_id,
        "message_count": 0,
        "created_at": 0.0,
        "updated_at": 0.0,
    })


def _mk_msg(conv_id: str, idx: int, role: str, *, content: str | None = None,
            tool_calls: list | None = None, tool_call_id: str | None = None) -> str:
    msg_id = f"m{idx}"
    raw = {"role": role}
    if content is not None:
        raw["content"] = content
    if tool_calls is not None:
        raw["tool_calls"] = tool_calls
    if tool_call_id is not None:
        raw["tool_call_id"] = tool_call_id
    stored = encrypt_message_for_storage(raw, K_CONV)
    stored["conversation_id"] = conv_id
    stored["user_id"] = USER_ID
    stored["_msg_id"] = msg_id
    stored["_msg_index"] = idx
    stored["parent_msg_id"] = f"m{idx - 1}" if idx > 0 else None
    stored["created_at"] = float(idx)
    stored["seq"] = idx
    message_data.save_message(stored)
    return msg_id


def _mk_summary(conv_id: str, comp_id: str, covers_exclusive_end: int) -> None:
    compaction_data.save_compaction({
        "id": comp_id,
        "conversation_id": conv_id,
        "summary_text": f"summary up to {covers_exclusive_end}",
        "covers_exclusive_end": covers_exclusive_end,
    })


def test_bounded_decrypt_skips_prefix_before_summary_boundary():
    """稳态：有效活跃摘要存在，边界之前的消息不解密（密文字段原样保留），边界之后正常解密。"""
    conv_id = "conv_bounded_1"
    _upsert_conv(conv_id)
    for i in range(10):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"msg{i}")
    _mk_summary(conv_id, "comp1", covers_exclusive_end=6)
    _upsert_conv(conv_id, active_summary_id="comp1")

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id)
    finally:
        clear_active_kconv(token)

    assert merged is not None
    messages = merged["messages"]
    assert len(messages) == 10

    # 边界之前（下标 0-5）：还是密文形态，没有明文 content
    for i in range(6):
        assert messages[i].get("content") is None, f"msg{i} 不该被解密"
        assert "content_ciphertext" in messages[i], f"msg{i} 密文字段应保留"

    # 边界之后（下标 6-9）：已解密，明文 content 正确
    for i in range(6, 10):
        assert messages[i].get("content") == f"msg{i}", f"msg{i} 应该被正确解密"
        assert "content_ciphertext" not in messages[i], f"msg{i} 解密后不该留密文字段"


def test_bounded_decrypt_snaps_to_tool_call_boundary():
    """摘要边界砍在 tool 消息中间时，往回找到发起 tool_calls 的 assistant 锚点——
    加密感知版要在未解密时也能通过 tool_calls_ciphertext 判断该 assistant 带工具调用。"""
    conv_id = "conv_bounded_2"
    _upsert_conv(conv_id)
    _mk_msg(conv_id, 0, "user", content="q0")
    _mk_msg(conv_id, 1, "assistant", tool_calls=[{"id": "c1", "function": {"name": "f"}}])
    _mk_msg(conv_id, 2, "tool", content="tool result 1", tool_call_id="c1")
    _mk_msg(conv_id, 3, "tool", content="tool result 2", tool_call_id="c1")
    _mk_msg(conv_id, 4, "assistant", content="a4")
    # 摘要边界砍在下标 3（role=tool 的中间）——正确行为应回退到下标 1（assistant 锚点）
    _mk_summary(conv_id, "comp1", covers_exclusive_end=3)
    _upsert_conv(conv_id, active_summary_id="comp1")

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id)
    finally:
        clear_active_kconv(token)

    messages = merged["messages"]
    # 下标 0 之前没有更早的了；下标 1(assistant 锚点)及之后都应该解密
    assert messages[0].get("content") is None, "边界回退到1，下标0仍应保持密文"
    assert messages[1].get("tool_calls") == [{"id": "c1", "function": {"name": "f"}}]
    assert messages[2].get("content") == "tool result 1"
    assert messages[3].get("content") == "tool result 2"
    assert messages[4].get("content") == "a4"


def test_no_active_summary_falls_back_to_full_decrypt():
    """没有摘要（未压缩过）→ tail_start=0，退回全量解密，行为与改动前一致。"""
    conv_id = "conv_bounded_3"
    _upsert_conv(conv_id)
    for i in range(5):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"msg{i}")

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id)
    finally:
        clear_active_kconv(token)

    messages = merged["messages"]
    for i in range(5):
        assert messages[i].get("content") == f"msg{i}", "无摘要时应全量解密"


def test_invalid_summary_boundary_falls_back_to_full_decrypt():
    """covers_exclusive_end 越界（> 消息数）→ 视为无效摘要，退回全量解密。"""
    conv_id = "conv_bounded_4"
    _upsert_conv(conv_id)
    for i in range(5):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"msg{i}")
    _mk_summary(conv_id, "comp1", covers_exclusive_end=999)
    _upsert_conv(conv_id, active_summary_id="comp1")

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id)
    finally:
        clear_active_kconv(token)

    messages = merged["messages"]
    for i in range(5):
        assert messages[i].get("content") == f"msg{i}", "越界摘要应退回全量解密"


def test_no_kconv_path_ignores_tail_start_entirely():
    """kconv=None（GET 未带钥场景）：有界解密的 `if kconv is not None and i < tail_start`
    判断恒假（kconv is not None 本身就不成立），走的是原有"每条都过
    _apply_encryption_view"分支，摘要边界对这条路径没有任何影响——这是本次改动
    唯一动过的分支判断，必须确认没有意外波及 kconv=None 的既有行为。

    补充说明（非本次改动引入、顺手发现的既有细节）：hybrid_store 的 SQLite 行
    `_row_to_dict`（message.py）对未加密存储的字段永远输出 `content: None`（列存在，
    只是 NULL），不是"键缺失"；`_apply_encryption_view` 里"content_ciphertext 在 +
    content 不在 → 补哨兵"这条分支的判据是`"content" not in msg`，对 hybrid_store
    产出的行永远为 False——这条哨兵分支在这条数据路径上其实从改造前就没被触发过，
    与本次改动无关，如实记录不假装它在生效。"""
    conv_id = "conv_bounded_5"
    _upsert_conv(conv_id)
    for i in range(5):
        _mk_msg(conv_id, i, "user", content=f"msg{i}")
    _mk_summary(conv_id, "comp1", covers_exclusive_end=3)
    _upsert_conv(conv_id, active_summary_id="comp1")

    merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id)  # 无 set_active_kconv

    messages = merged["messages"]
    for i in range(5):
        # 边界(3)之前之后一视同仁：content 仍是 None，密文原样保留——kconv=None 时
        # tail_start 完全不生效，跟改动前行为逐字节一致。
        assert messages[i].get("content") is None, f"msg{i} 无 kconv 时不该被解密"
        assert "content_ciphertext" in messages[i], f"msg{i} 密文字段应保留"


def test_bounded_messages_reencrypt_roundtrip_is_noop():
    """窗口外的密文形态消息（无明文 content，只有 content_ciphertext）过
    encrypt_fields_for_storage 应该是 no-op（已加密分支，不需要 K_conv）——
    确认"密文态消息被后续写路径摸到"不会被误判成"待加密的明文"。"""
    conv_id = "conv_bounded_6"
    _upsert_conv(conv_id)
    for i in range(3):
        _mk_msg(conv_id, i, "user", content=f"msg{i}")

    raw = hybrid_store.get_conv_messages(conv_id)  # 本就不解密，K_conv 无关
    ciphertext_msg = raw[0]
    assert ciphertext_msg.get("content") is None
    assert "content_ciphertext" in ciphertext_msg

    # 不传 K_conv 也能安全"重新入库"：不报错、不产生新明文、密文原样保留
    restored = encrypt_message_for_storage(dict(ciphertext_msg), None)
    assert restored.get("content_ciphertext") == ciphertext_msg.get("content_ciphertext")
    assert restored.get("content") is None


if __name__ == "__main__":
    # /tmp/bdecrypt_off 是生产上用来做有界解密 A/B 对照的全局开关（另一条并发会话在用，
    # 不该由这个单测去删）；它一旦存在会让 load_merged_conversation 强制退回全量解密，
    # 跟这份单测要验的"稳态下确实收窄了范围"直接冲突。测试进程里屏蔽这一个路径的
    # os.path.exists 判定，不动真实文件、也不影响其它任何路径的 exists() 结果。
    import os.path as _os_path
    _real_exists = _os_path.exists

    def _exists_ignoring_bdecrypt_off(path):  # type: ignore[no-untyped-def]
        if path == "/tmp/bdecrypt_off":
            return False
        return _real_exists(path)

    _os_path.exists = _exists_ignoring_bdecrypt_off  # type: ignore[assignment]

    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"OK   {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL {t.__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
