"""agent 工具直传附件（local_file_to_attachment_url）落库回归测试。

背景（2026-09-11 排查 colmap4d 交付包链接未生成附件卡片）：`on_tool_result` 对
`session.meta["attachments"]` 的 append 曾经只改内存——工具步收尾（`on_step_end`）
与 run 收尾（`_finish_run`）都只手术写白名单字段，不含 `attachments`；本步之后只要
还有下一步（几乎总有，模型上传完常再确认一句），下一步顶 `_prepare_step` 的
`_refresh_meta_from_database`（即 `database.load_meta`）会用 Redis 里的旧
`attachments` 整字段覆盖回内存，把刚 append 的这条悄悄冲掉。

修复：`append_conversation_attachment_to_root_meta` 在工具结果落地的当下就把附件
写进 Redis 根 key（同 `patch_conversation_root_meta` 的"读基线+立刻写回"套路），
让后续任何刷新读到的都已经是含新附件的版本。本测试直接复刻"append → 下一步刷新
meta"序列，钉住不回归。
"""
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_TMPDIR = tempfile.mkdtemp(prefix="flops_attach_test_")
os.environ["FLOPS_SQLITE_PATH"] = os.path.join(_TMPDIR, "test.sqlite")
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.conversation_system.flops_database import FlopsDatabase  # noqa: E402
from agent.conversation_system.store import (  # noqa: E402
    append_conversation_attachment_to_root_meta,
    conversation_meta_key,
)

UID = "u_test"
COS_PREFIX = "https://flowtask-1302933783.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/steven/"


class FakeRedis:
    """够用的字符串 + pipeline（create_session 走 pipeline delete+set）。"""

    def __init__(self):
        self.strings = {}

    def get(self, key):
        v = self.strings.get(key)
        return v.encode("utf-8") if isinstance(v, str) else v

    def set(self, key, value):
        self.strings[key] = value if isinstance(value, str) else value.decode("utf-8")

    def exists(self, key):
        return 1 if key in self.strings else 0

    def delete(self, *keys):
        n = 0
        for key in keys:
            n += int(self.strings.pop(key, None) is not None)
        return n

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


class _FakePipeline:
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


def test_append_survives_next_step_meta_refresh():
    """回归主线：append_conversation_attachment_to_root_meta 写完之后，模拟下一步顶
    _prepare_step 的 _refresh_meta_from_database（本体就是 database.load_meta）——
    附件必须还在，这正是 colmap4d 链接丢失那次的真实序列。"""
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_attach"
    db.create_session(cid, owner_id=UID, meta={"attachments": []})

    conv_key = conversation_meta_key(UID, cid)
    ok = append_conversation_attachment_to_root_meta(
        r, conv_key,
        url=COS_PREFIX + "demo.tar.gz",
        filename="demo.tar.gz", mime_type="application/x-tar", size_bytes=123, source="agent",
    )
    assert ok, "首次 append 应成功写入根 key"

    refreshed = db.load_meta(cid, owner_id=UID) or {}
    atts = refreshed.get("attachments") or []
    assert len(atts) == 1, f"下一步刷新后附件应仍在，实际: {atts}"
    assert atts[0]["url"] == COS_PREFIX + "demo.tar.gz"
    assert atts[0]["source"] == "agent"
    print("test_append_survives_next_step_meta_refresh OK")


def test_append_dedups_by_url():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_attach_dedup"
    db.create_session(cid, owner_id=UID, meta={"attachments": []})
    conv_key = conversation_meta_key(UID, cid)
    url = COS_PREFIX + "dup.zip"
    for _ in range(2):
        append_conversation_attachment_to_root_meta(
            r, conv_key, url=url, filename="dup.zip", source="agent",
        )
    atts = (db.load_meta(cid, owner_id=UID) or {}).get("attachments") or []
    assert len(atts) == 1, f"同 URL 重复登记应去重，实际: {atts}"
    print("test_append_dedups_by_url OK")


def test_append_missing_conversation_returns_false():
    r = FakeRedis()
    ok = append_conversation_attachment_to_root_meta(
        r, conversation_meta_key(UID, "c_missing"),
        url=COS_PREFIX + "x.zip", filename="x.zip", source="agent",
    )
    assert ok is False, "会话根 key 不存在时应返回 False、不抛异常"
    print("test_append_missing_conversation_returns_false OK")


def test_append_empty_url_is_noop():
    r = FakeRedis()
    db = FlopsDatabase(r)
    cid = "c_attach_empty"
    db.create_session(cid, owner_id=UID, meta={"attachments": []})
    conv_key = conversation_meta_key(UID, cid)
    ok = append_conversation_attachment_to_root_meta(
        r, conv_key, url="  ", filename="x.zip", source="agent",
    )
    assert ok is False
    atts = (db.load_meta(cid, owner_id=UID) or {}).get("attachments") or []
    assert atts == []
    print("test_append_empty_url_is_noop OK")


if __name__ == "__main__":
    test_append_survives_next_step_meta_refresh()
    test_append_dedups_by_url()
    test_append_missing_conversation_returns_false()
    test_append_empty_url_is_noop()
    print("ALL OK")
