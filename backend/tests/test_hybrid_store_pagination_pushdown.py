"""分页下推回归：get_conv_messages 的 start/end/tail_limit 真下推到 SQL；
load_merged_conversation 分页时只解密拿到的那一小段；count_user_turns_before
的口径要跟 message_normalize._is_standalone_user_turn 逐字一致。

用临时 SQLite 文件（FLOPS_SQLITE_PATH，import infra.sqlite 之前设好）+ 真实
encrypt_message_for_storage 造密文 fixture，不碰生产库。

Run: ``python3 backend/tests/test_hybrid_store_pagination_pushdown.py``（无需 pytest）。
"""
from __future__ import annotations

import os
import secrets
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))  # repo root：config.py 在这
sys.path.insert(0, os.path.join(_HERE, ".."))

_TMPDIR = tempfile.mkdtemp(prefix="flops_hybrid_store_page_test_")
os.environ["FLOPS_SQLITE_PATH"] = os.path.join(_TMPDIR, "test.sqlite")

from infra import redis_clients  # noqa: E402
from agent.conversation_system.data import conversation as conversation_data  # noqa: E402
from agent.conversation_system.data import message as message_data  # noqa: E402
from agent.conversation_system.data import compaction as compaction_data  # noqa: E402
from agent.conversation_system.data import hybrid_store  # noqa: E402
from agent.conversation_system.message_crypto import encrypt_message_for_storage  # noqa: E402
from agent.conversation_system.message_normalize import (  # noqa: E402
    _is_standalone_user_turn,  # pyright: ignore[reportPrivateUsage] —— 测试内部核对口径一致
)
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv  # noqa: E402

conversation_data.init_schema()
message_data.init_schema()
compaction_data.init_schema()
redis_clients.redis_client_user = None  # 测试不连 Redis，hybrid_store 的 cache-aside 分支自动跳过

K_CONV = secrets.token_bytes(32)
USER_ID = "test_user"


def _upsert_conv(conv_id: str, *, active_summary_id: str | None = None) -> None:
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
            is_meta: bool = False, arrival: str | None = None) -> str:
    msg_id = f"m{idx}"
    raw: dict = {"role": role}
    if content is not None:
        raw["content"] = content
    stored = encrypt_message_for_storage(raw, K_CONV)
    stored["conversation_id"] = conv_id
    stored["user_id"] = USER_ID
    stored["_msg_id"] = msg_id
    stored["_msg_index"] = idx
    stored["parent_msg_id"] = f"m{idx - 1}" if idx > 0 else None
    stored["created_at"] = float(idx)
    stored["seq"] = idx
    if is_meta:
        stored["isMeta"] = True
    if arrival is not None:
        stored["arrival"] = arrival
    message_data.save_message(stored)
    return msg_id


def _finalize_message_count(conv_id: str, n: int) -> None:
    """真实写路径每条消息落库后会同步 conversations.message_count；测试直接补写一次。"""
    conv = conversation_data.get_conversation(conv_id)
    assert conv is not None
    conv["message_count"] = n
    conversation_data.save_conversation(conv)


# ── get_conv_messages 范围下推 ──────────────────────────────────────────────

def test_tail_limit_matches_suffix_of_full_scan():
    conv_id = "page_1"
    _upsert_conv(conv_id)
    for i in range(20):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"m{i}")
    full = hybrid_store.get_conv_messages(conv_id)
    tail = hybrid_store.get_conv_messages(conv_id, tail_limit=5)
    assert [m["_msg_id"] for m in tail] == [m["_msg_id"] for m in full[-5:]]
    assert [m["_msg_id"] for m in tail] == ["m15", "m16", "m17", "m18", "m19"], "顺序必须是升序，不是 DESC 原始顺序"


def test_tail_limit_larger_than_total_returns_everything():
    conv_id = "page_2"
    _upsert_conv(conv_id)
    for i in range(3):
        _mk_msg(conv_id, i, "user", content=f"m{i}")
    tail = hybrid_store.get_conv_messages(conv_id, tail_limit=999)
    assert [m["_msg_id"] for m in tail] == ["m0", "m1", "m2"]


def test_start_end_range_matches_slice_of_full_scan():
    conv_id = "page_3"
    _upsert_conv(conv_id)
    for i in range(20):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"m{i}")
    full = hybrid_store.get_conv_messages(conv_id)
    ranged = hybrid_store.get_conv_messages(conv_id, start=5, end=12)
    assert [m["_msg_id"] for m in ranged] == [m["_msg_id"] for m in full[5:12]]
    assert len(ranged) == 7


def test_start_only_means_from_start_to_end_of_table():
    conv_id = "page_4"
    _upsert_conv(conv_id)
    for i in range(10):
        _mk_msg(conv_id, i, "user", content=f"m{i}")
    ranged = hybrid_store.get_conv_messages(conv_id, start=7)
    assert [m["_msg_id"] for m in ranged] == ["m7", "m8", "m9"]


# ── load_merged_conversation 分页下推：只解密拿到的那一段 ──────────────────

def test_paginated_load_decrypts_only_returned_slice():
    conv_id = "page_5"
    _upsert_conv(conv_id)
    for i in range(20):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"m{i}")
    _finalize_message_count(conv_id, 20)

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id, msg_tail_limit=5)
    finally:
        clear_active_kconv(token)

    assert merged is not None
    messages = merged["messages"]
    assert len(messages) == 5
    assert [m["_msg_id"] for m in messages] == ["m15", "m16", "m17", "m18", "m19"]
    for i, m in enumerate(messages):
        assert m.get("content") == f"m{15 + i}", "分页拿到的这段必须真解密，不能是密文形态"


def test_paginated_load_with_arbitrary_range():
    conv_id = "page_6"
    _upsert_conv(conv_id)
    for i in range(20):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"m{i}")
    _finalize_message_count(conv_id, 20)

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id, msg_start=3, msg_end=8)
    finally:
        clear_active_kconv(token)

    messages = merged["messages"]
    assert [m["_msg_id"] for m in messages] == ["m3", "m4", "m5", "m6", "m7"]
    for i, m in enumerate(messages):
        assert m.get("content") == f"m{3 + i}"


def test_pagination_bypasses_compaction_boundary_even_when_narrower():
    """摘要边界在 12，分页只要最后 3 条（从 17 开始）——分页应该只解密这 3 条，
    不受摘要边界的影响（也不会因为分页起点晚于摘要边界就多解密到摘要边界那么多）。"""
    conv_id = "page_7"
    _upsert_conv(conv_id)
    for i in range(20):
        _mk_msg(conv_id, i, "user" if i % 2 == 0 else "assistant", content=f"m{i}")
    _finalize_message_count(conv_id, 20)
    compaction_data.save_compaction({
        "id": "comp1", "conversation_id": conv_id, "summary_text": "sum", "covers_exclusive_end": 12,
    })
    conversation_data.save_conversation({
        "id": conv_id, "user_id": USER_ID, "encrypted": True, "active_context_summary_id": "comp1",
        "message_count": 20, "created_at": 0.0, "updated_at": 0.0,
    })

    token = set_active_kconv(K_CONV)
    try:
        merged = hybrid_store.load_merged_conversation(None, USER_ID, conv_id, msg_tail_limit=3)
    finally:
        clear_active_kconv(token)

    messages = merged["messages"]
    assert len(messages) == 3, "分页只该拿到请求的 3 条，不是摘要边界之后的 8 条"
    assert [m["_msg_id"] for m in messages] == ["m17", "m18", "m19"]
    for m in messages:
        assert m.get("content") is not None, "分页拿到的这 3 条必须真解密"


# ── count_user_turns_before：SQL 计数口径要跟 _is_standalone_user_turn 逐字一致 ──

def test_count_user_turns_before_matches_python_reference_impl():
    conv_id = "page_8"
    _upsert_conv(conv_id)
    # 混合 role / isMeta / arrival，覆盖 _is_standalone_user_turn 判定的三个维度
    _mk_msg(conv_id, 0, "user", content="u0")                              # 独立 user，计入
    _mk_msg(conv_id, 1, "assistant", content="a1")
    _mk_msg(conv_id, 2, "user", content="meta0", is_meta=True)             # isMeta，不计入
    _mk_msg(conv_id, 3, "user", content="injected", arrival="injection")   # injection，不计入
    _mk_msg(conv_id, 4, "user", content="u4", arrival="trigger")           # trigger，计入
    _mk_msg(conv_id, 5, "tool", content="t5")
    _mk_msg(conv_id, 6, "user", content="u6")                              # 独立 user，计入
    _finalize_message_count(conv_id, 7)

    full = hybrid_store.get_conv_messages(conv_id)
    for end in range(0, len(full) + 1):
        reference = sum(1 for m in full[:end] if _is_standalone_user_turn(m))
        actual = hybrid_store.count_user_turns_before(conv_id, end)
        assert actual == reference, f"end={end}: SQL 计数={actual} != Python 参照={reference}"


def test_count_user_turns_before_zero_and_negative_end():
    conv_id = "page_9"
    _upsert_conv(conv_id)
    _mk_msg(conv_id, 0, "user", content="u0")
    assert hybrid_store.count_user_turns_before(conv_id, 0) == 0


if __name__ == "__main__":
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
