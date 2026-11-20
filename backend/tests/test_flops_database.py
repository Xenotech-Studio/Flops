"""FlopsDatabase（框架 Database 协议的产品实现）单测。

主线三条：
1. 协议一致性 —— 同一串操作在 FlopsDatabase 与框架参考实现 InMemoryDatabase 上
   跑出同样的可观测状态（消息序列、条数、meta）。
2. 不退化 —— append/truncate/replace 都不触发全量重写：追加不重写既有消息体，
   截断一个消息体都不碰（LTRIM + meta），替换只写目标那一条。
3. 加密回环 —— K_conv 经 keys 透传落密文；title 哨兵回环不销毁密文
   （encryption-field-read-audit 那类事故的回归钉）。

存储桩：FakeRedis 承担 legacy keyspace（根 meta + message_order）；消息体只写
SQLite（FLOPS_SQLITE_PATH 指向的临时库，Redis message:* 已停写），"写了哪些消息体"
用 ``_body_writes`` 探针在 SQLite 写入口观测。
"""
import contextlib
import json
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_TMPDIR = tempfile.mkdtemp(prefix="flops_db_test_")
os.environ["FLOPS_SQLITE_PATH"] = os.path.join(_TMPDIR, "test.sqlite")
sys.path.insert(0, os.path.join(_HERE, ".."))

from infra import redis_clients
from agent.conversation_system.flops_database import FlopsDatabase  # noqa: E402
from agent.conversation_system.data import hybrid_store  # noqa: E402
from agent.conversation_system.store import (  # noqa: E402
    conversation_meta_key,
    save_merged_conversation,
)
from agent.conversation_system.data import message as message_data  # noqa: E402
from flops_agent.seams.database import Database, InMemoryDatabase, sync_session  # noqa: E402


@contextlib.contextmanager
def _body_writes():
    """Record msg_ids written to the SQLite message table (the only body store)."""
    written = []
    original = hybrid_store.save_message

    def spy(m, *args, **kwargs):
        written.append(m.get("_msg_id") or m.get("msg_id"))
        return original(m, *args, **kwargs)

    hybrid_store.save_message = spy
    try:
        yield written
    finally:
        hybrid_store.save_message = original


def _order_ids(r, cid):
    order_key = conversation_meta_key(UID, cid) + ":message_order"
    return [x.decode() for x in r.lrange(order_key, 0, -1)]
from flops_agent.entities.session import Session  # noqa: E402


# ── FakeRedis：够用的字符串 + list + pipeline ────────────────────────────────

class FakeRedis:
    def __init__(self):
        self.strings = {}
        self.lists = {}
        self.set_calls = []      # 观测：哪些 key 被 SET 过（验"不重写"用）

    # strings
    def get(self, key):
        v = self.strings.get(key)
        return v.encode("utf-8") if isinstance(v, str) else v

    def set(self, key, value):
        self.set_calls.append(key)
        self.strings[key] = value if isinstance(value, str) else value.decode("utf-8")

    def exists(self, key):
        return 1 if (key in self.strings or key in self.lists) else 0

    def delete(self, *keys):
        n = 0
        for key in keys:
            n += int(self.strings.pop(key, None) is not None)
            n += int(self.lists.pop(key, None) is not None)
        return n

    # lists
    def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(str(v) for v in values)

    def lrange(self, key, start, end):
        lst = self.lists.get(key, [])
        end = len(lst) if end == -1 else end + 1
        return [x.encode("utf-8") for x in lst[start:end]]

    def llen(self, key):
        return len(self.lists.get(key, []))

    def ltrim(self, key, start, end):
        lst = self.lists.get(key, [])
        self.lists[key] = lst[start:end + 1] if end != -1 else lst[start:]

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


class _FakePipeline:
    """把命令攒起来，execute 时按序打回 FakeRedis。"""

    def __init__(self, r):
        self._r = r
        self._ops = []

    def __getattr__(self, name):
        def _queue(*a, **k):
            self._ops.append((name, a, k))
            return self
        return _queue

    def execute(self):
        out = []
        for name, a, k in self._ops:
            out.append(getattr(self._r, name)(*a, **k))
        self._ops.clear()
        return out


def make_db(r=None):
    return FlopsDatabase(r or FakeRedis()), r


UID = "u_test"


def msg(role, text, **extra):
    return {"role": role, "content": text, **extra}


def visible(m):
    """对齐两个实现的可比视图：只比 role/content（id 是实现细节且随机）。"""
    return {"role": m.get("role"), "content": m.get("content")}


# ── 1. 协议一致性：与 InMemoryDatabase 对拍 ─────────────────────────────────

def test_protocol_parity_with_inmemory():
    r = FakeRedis()
    flops = FlopsDatabase(r)
    ref = InMemoryDatabase()
    cid = "c_parity"

    for db, owner in ((flops, UID), (ref, UID)):
        db.create_session(cid, owner_id=owner, meta={"title": "hello"})
        db.create_session(cid, owner_id=owner, meta={"title": "IGNORED"})  # 幂等：第二次不动
        db.append_messages(cid, [msg("user", "q1"), msg("assistant", "a1")], owner_id=owner)
        db.append_messages(cid, [msg("user", "q2"), msg("assistant", "a2")], owner_id=owner)
        assert db.count_messages(cid, owner_id=owner) == 4
        db.truncate_messages(cid, keep=3, owner_id=owner)
        assert db.count_messages(cid, owner_id=owner) == 3
        db.replace_message(cid, 2, msg("user", "q2-edited"), owner_id=owner)
        db.append_messages(cid, [msg("assistant", "a2-new")], owner_id=owner)

    a = [visible(m) for m in flops.load_messages(cid, owner_id=UID)]
    b = [visible(m) for m in ref.load_messages(cid, owner_id=UID)]
    assert a == b, f"\nflops={a}\nref  ={b}"
    assert flops.count_messages(cid, owner_id=UID) == ref.count_messages(cid, owner_id=UID) == 4
    # 范围读同口径
    assert [visible(m) for m in flops.load_messages(cid, owner_id=UID, start=1, limit=2)] == \
           [visible(m) for m in ref.load_messages(cid, owner_id=UID, start=1, limit=2)]
    # meta：产品层会多 message_count 等落库字段，只验注入字段幂等语义
    fm = flops.load_meta(cid, owner_id=UID)
    rm = ref.load_meta(cid, owner_id=UID)
    assert fm["title"] == rm["title"] == "hello"
    # 协议 runtime_checkable 结构校验
    assert isinstance(flops, Database)
    print("test_protocol_parity_with_inmemory OK")


# ── 2. 不退化：细粒度写不触发全量重写 ───────────────────────────────────────

def test_append_does_not_rewrite_existing_bodies():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_incr"
    db.create_session(cid, owner_id=UID)
    db.append_messages(cid, [msg("user", "q1"), msg("assistant", "a1")], owner_id=UID)
    with _body_writes() as written:
        db.append_messages(cid, [msg("user", "q2")], owner_id=UID)
    assert len(written) == 1, f"追加 1 条只该写 1 个消息体，实际写了 {written}"
    print("test_append_does_not_rewrite_existing_bodies OK")


def test_truncate_touches_no_message_bodies_and_keeps_orphans():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_trunc"
    db.create_session(cid, owner_id=UID)
    db.append_messages(cid, [msg("user", "q1"), msg("assistant", "a1"),
                             msg("user", "q2"), msg("assistant", "a2")], owner_id=UID)
    dropped_ids = _order_ids(r, cid)[2:]
    with _body_writes() as written:
        db.truncate_messages(cid, keep=2, owner_id=UID)
    assert not written, f"截断不该重写任何消息体，实际写了 {written}"
    assert db.count_messages(cid, owner_id=UID) == 2
    # 被截掉的消息体保留为 orphan（"硬找回"兜底，与全量重写路径同款不变量）
    for mid in dropped_ids:
        assert message_data.get_message(cid, mid) is not None, f"orphan {mid} 不该被删"
    print("test_truncate_touches_no_message_bodies_and_keeps_orphans OK")


def test_replace_rewrites_exactly_one_body_and_reissues_its_identity():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_repl"
    db.create_session(cid, owner_id=UID)
    db.append_messages(cid, [msg("user", "q1"), msg("assistant", "a1")], owner_id=UID)
    ids_before = _order_ids(r, cid)
    with _body_writes() as written:
        db.replace_message(cid, 1, msg("assistant", "a1-rewritten"), owner_id=UID)
    ids_after = _order_ids(r, cid)
    # 身份不变量：模型可见内容变了 → 这一槽换新 id（只写这一条正文），其余身份不动；
    # 旧 id 留作 orphan，内容仍是旧的。
    assert written == [ids_after[1]], written
    assert ids_after[0] == ids_before[0] and ids_after[1] != ids_before[1]
    assert message_data.get_message(cid, ids_before[1])["content"] == "a1"
    with _body_writes() as written:
        db.replace_message(cid, 1, msg("assistant", "a1-rewritten"), owner_id=UID)
    assert _order_ids(r, cid) == ids_after, "内容未变的替换保留身份"
    got = [visible(m) for m in db.load_messages(cid, owner_id=UID)]
    assert got == [{"role": "user", "content": "q1"},
                   {"role": "assistant", "content": "a1-rewritten"}]
    # 越界 / 过期身份 → 响亮失败，不静默落空
    try:
        db.replace_message(cid, 9, msg("user", "x"), owner_id=UID)
        raise AssertionError("越界替换应抛 IndexError")
    except IndexError:
        pass
    try:
        db.replace_message(cid, 0, {"role": "user", "content": "x", "_msg_id": "m_stale"},
                           owner_id=UID)
        raise AssertionError("身份不匹配的替换应抛 ValueError")
    except ValueError:
        pass
    print("test_replace_rewrites_exactly_one_body_and_keeps_identity OK")


def test_preview_tracks_last_message_and_card_projection():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_preview"
    db.create_session(cid, owner_id=UID)
    long_text = "x" * 81
    db.append_messages(cid, [msg("user", "ignored"), msg("assistant", long_text)], owner_id=UID)
    meta = json.loads(r.get(conversation_meta_key(UID, cid)))
    assert meta["preview"] == ("x" * 80) + "…"

    # 末条改写与截断都必须重算，而不是把已经被裁掉的末条预览留在列表里。
    db.replace_message(cid, 1, msg("assistant", "rewritten reply"), owner_id=UID)
    db.truncate_messages(cid, keep=1, owner_id=UID)
    meta = json.loads(r.get(conversation_meta_key(UID, cid)))
    assert meta["preview"] == "ignored"

    # SQLite 卡片窄投影必须带 preview，不能为它退回读取完整 meta_json。
    cards = hybrid_store.list_user_conversation_cards(UID)
    card = next(c for c in cards if c["id"] == cid)
    assert card["meta"]["preview"] == "ignored"
    print("test_preview_tracks_last_message_and_card_projection OK")


def test_preview_skips_tools_and_recomputes_visible_message():
    import base64
    from flops_agent.crypto import aes_gcm_decrypt

    for encrypted in (False, True):
        r = FakeRedis()
        db = FlopsDatabase(r)
        cid = f"c_preview_filter_{encrypted}"
        keys = {"k_conv": KCONV} if encrypted else None
        db.create_session(cid, owner_id=UID, meta={"encrypted": encrypted})

        def preview():
            meta = json.loads(r.get(conversation_meta_key(UID, cid)))
            if encrypted and meta.get("preview_ciphertext"):
                return json.loads(aes_gcm_decrypt(base64.b64decode(meta["preview_ciphertext"]), KCONV))
            return meta.get("preview", "")

        db.append_messages(cid, [msg("user", "question"), msg("assistant", "visible reply"),
                                 msg("tool", '{"ok": true, "command": "secret"}')], owner_id=UID, keys=keys)
        assert preview() == "visible reply"
        # 单独追加工具、系统及调用元数据，仍向既有历史回退。
        db.append_messages(cid, [msg("system", "internal"),
                                 msg("assistant", None, tool_calls=[{"id": "call"}]),
                                 msg("assistant", '{"command": "' + "x" * 100 + '", "ok": false}')],
                           owner_id=UID, keys=keys)
        assert preview() == "visible reply"
        db.replace_message(cid, 1, msg("assistant", "edited reply"), owner_id=UID, keys=keys)
        assert preview() == "edited reply"
        db.replace_message(cid, 1, msg("tool", "not visible"), owner_id=UID, keys=keys)
        assert preview() == "question"
        from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
        token = set_active_kconv(KCONV) if encrypted else None
        try:
            db.truncate_messages(cid, keep=3, owner_id=UID)
            assert preview() == "question"
            db.truncate_messages(cid, keep=0, owner_id=UID)
            assert preview() == ""
        finally:
            if token is not None:
                clear_active_kconv(token)
        db.append_messages(cid, [msg("assistant", [
            {"type": "tool_result", "text": "internal"},
            {"type": "text", "text": "normal text"},
            {"type": "image_url", "image_url": {"url": "hidden"}},
        ])], owner_id=UID, keys=keys)
        assert preview() == "normal text"


def test_preview_full_save_filters_before_truncation():
    r = FakeRedis()
    key = conversation_meta_key(UID, "c_preview_save")
    save_merged_conversation(r, key, {"messages": [msg("user", "fallback"),
        msg("assistant", '{"ok": true, "command": "' + "x" * 100 + '"}'),
        msg("tool", "tool output"), msg("system", "internal")]})
    assert json.loads(r.get(key))["preview"] == "fallback"
    save_merged_conversation(r, key, {"messages": [msg("tool", "tool only")]})
    assert "preview" not in json.loads(r.get(key))


def test_conversation_list_api_returns_preview_fields(monkeypatch):
    """列表 HTTP 投影必须把窄查询得到的 preview 原样送到客户端。"""
    import asyncio
    import server

    raw_card = {
        "id": "c_preview_api",
        "user_id": UID,
        "title": "[encrypted title]",
        "title_ciphertext": "title-ct",
        "encrypted": True,
        "k_conv_blob": "kconv-blob",
        "model": None,
        "message_count": 1,
        "active_context_summary_id": None,
        "forked_from_conv_id": None,
        "forked_from_msg_id": None,
        "lineage_root_id": None,
        "created_at": 0.0,
        "updated_at": 0.0,
        "meta": {
            "preview": "[encrypted preview]", "preview_ciphertext": "preview-ct",
            "summary_overall": "[encrypted summary_overall]", "summary_overall_ciphertext": "overall-ct",
            "summary_latest": "[encrypted summary_latest]", "summary_latest_ciphertext": "latest-ct",
        },
    }
    monkeypatch.setattr(server.hybrid_store, "list_user_conversation_cards", lambda _uid: [raw_card])
    monkeypatch.setattr(server, "_inbox_snapshot_conv_pairs", lambda *_a, **_kw: [])
    monkeypatch.setattr(server, "running_bg_task_ids_by_conversation", lambda *_a, **_kw: {})
    response = asyncio.run(server.get_conversations(
        user_id=UID, flowtask_project_id=None, flowtask_folder_id=None, limit=None, offset=0,
    ))
    payload = json.loads(response.body)
    assert payload[0]["preview"] == "[encrypted preview]"
    assert payload[0]["preview_ciphertext"] == "preview-ct"
    assert payload[0]["summary_overall_ciphertext"] == "overall-ct"
    assert payload[0]["summary_latest_ciphertext"] == "latest-ct"
    print("test_conversation_list_api_returns_preview_fields OK")


# ── 3. 与全量重写等价：同一目标态，两条路径读出来一致 ───────────────────────

def test_equivalence_with_full_rewrite():
    r = FakeRedis()
    db = FlopsDatabase(r)
    # A：细粒度路径
    db.create_session("c_a", owner_id=UID, meta={"title": "t"})
    db.append_messages("c_a", [msg("user", "q1"), msg("assistant", "a1"),
                               msg("user", "q2"), msg("assistant", "a2")], owner_id=UID)
    db.truncate_messages("c_a", keep=3, owner_id=UID)
    db.append_messages("c_a", [msg("assistant", "a2v2")], owner_id=UID)
    # B：全量 save_merged_conversation 直达同一目标态
    db.create_session("c_b", owner_id=UID, meta={"title": "t"})
    save_merged_conversation(r, conversation_meta_key(UID, "c_b"), {
        "title": "t",
        "messages": [msg("user", "q1"), msg("assistant", "a1"),
                     msg("user", "q2"), msg("assistant", "a2v2")],
        "context_summaries": [],
    })
    a = [visible(m) for m in db.load_messages("c_a", owner_id=UID)]
    b = [visible(m) for m in db.load_messages("c_b", owner_id=UID)]
    assert a == b, f"\nA={a}\nB={b}"
    assert db.count_messages("c_a", owner_id=UID) == db.count_messages("c_b", owner_id=UID)
    # 根 meta message_count 也同口径
    ma = json.loads(r.get(conversation_meta_key(UID, "c_a")))
    mb = json.loads(r.get(conversation_meta_key(UID, "c_b")))
    assert ma["message_count"] == mb["message_count"] == 4
    print("test_equivalence_with_full_rewrite OK")


# ── 4. 加密：keys 透传 + 密文落库 + 哨兵回环不毁 title ──────────────────────

KCONV = bytes(range(32))


def test_encrypted_roundtrip_via_keys():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_enc"
    db.create_session(cid, owner_id=UID, meta={"encrypted": True, "title": "secret-title"})
    keys = {"k_conv": KCONV}
    db.append_messages(cid, [msg("user", "plain-q"), msg("assistant", "plain-a")],
                       owner_id=UID, keys=keys)
    # 落盘必须是密文形态：无明文 content
    for mid in _order_ids(r, cid):
        stored = message_data.get_message(cid, mid)
        assert stored is not None and "content_ciphertext" in stored, stored
        assert stored.get("content") in (None, "",) or "plain" not in str(stored.get("content")), \
            f"明文泄漏进存储: {stored.get('content')!r}"
    meta = json.loads(r.get(conversation_meta_key(UID, cid)))
    assert meta["preview"] == "[encrypted preview]"
    assert meta.get("preview_ciphertext"), "preview 应与 title 同样落 K_conv 密文"
    from flops_agent.crypto import aes_gcm_decrypt
    import base64
    preview = json.loads(aes_gcm_decrypt(base64.b64decode(meta["preview_ciphertext"]), KCONV).decode("utf-8"))
    assert preview == "plain-a"
    # 带 keys 读回明文
    got = [visible(m) for m in db.load_messages(cid, owner_id=UID, keys=keys)]
    assert got == [{"role": "user", "content": "plain-q"},
                   {"role": "assistant", "content": "plain-a"}]
    # 替换同样走加密
    db.replace_message(cid, 1, msg("assistant", "plain-a-v2"), owner_id=UID, keys=keys)
    got = [visible(m) for m in db.load_messages(cid, owner_id=UID, keys=keys)]
    assert got[1]["content"] == "plain-a-v2"
    print("test_encrypted_roundtrip_via_keys OK")


def test_patch_meta_sentinel_roundtrip_keeps_title_ciphertext():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_enc_meta"
    db.create_session(cid, owner_id=UID, meta={"encrypted": True})
    keys = {"k_conv": KCONV}
    # 先经 patch 写入明文 title → 落成密文 + 哨兵
    db.patch_meta(cid, {"title": "real-title"}, owner_id=UID, keys=keys)
    meta1 = json.loads(r.get(conversation_meta_key(UID, cid)))
    assert meta1.get("title_ciphertext"), "title 应已加密落库"
    ct = meta1["title_ciphertext"]
    assert meta1["title"] == "[encrypted title]"
    # 回环：load_meta 读出的整包（title=哨兵 + 密文 + 改别的字段）再 patch 回去
    loaded = db.load_meta(cid, owner_id=UID, keys=keys)
    loaded["some_flag"] = True
    db.patch_meta(cid, dict(loaded), owner_id=UID, keys=keys)
    meta2 = json.loads(r.get(conversation_meta_key(UID, cid)))
    assert meta2.get("title_ciphertext") == ct, "哨兵回环销毁了 title 密文"
    assert meta2.get("some_flag") is True
    print("test_patch_meta_sentinel_roundtrip_keeps_title_ciphertext OK")


# ── 5. 框架 Runtime 集成：load_session / save_session 走细粒度原语 ──────────

def test_kernel_sync_session_appends_only_tail():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_sync"
    db.create_session(cid, owner_id=UID)
    db.append_messages(cid, [msg("user", "q1"), msg("assistant", "a1")], owner_id=UID)
    # 模拟 Runtime.save_session：Session 带着已存 2 条 + 新 2 条
    session = Session(cid, owner_id=UID, messages=db.load_messages(cid, owner_id=UID))
    session.append(msg("user", "q2"))
    session.append(msg("assistant", "a2"))
    with _body_writes() as written:
        appended = sync_session(db, session)
    assert appended == 2
    assert len(written) == 2, f"sync 只该写新增 2 条，实际 {written}"
    assert db.count_messages(cid, owner_id=UID) == 4
    # 截断形态（重新生成）
    session.messages = session.messages[:1]
    assert sync_session(db, session) == -3
    assert db.count_messages(cid, owner_id=UID) == 1
    print("test_kernel_sync_session_appends_only_tail OK")


if __name__ == "__main__":
    test_protocol_parity_with_inmemory()
    test_append_does_not_rewrite_existing_bodies()
    test_truncate_touches_no_message_bodies_and_keeps_orphans()
    test_replace_rewrites_exactly_one_body_and_keeps_identity()
    test_equivalence_with_full_rewrite()
    test_kernel_sync_session_appends_only_tail()
    test_encrypted_roundtrip_via_keys()
    test_patch_meta_sentinel_roundtrip_keeps_title_ciphertext()
    print("ALL OK")
