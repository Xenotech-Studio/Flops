"""fork_conversation() 的 meta 拷贝钉子。

事故背景：FORKED_META_DROP_FIELDS 曾漏掉 preview/summary_* 四个 per-conv K 加密
字段——child 是全新 K_child，父对话的密文被原样拷过去，永远解不开，前端一直显示
"[encrypted summary_overall]" 之类的服务端哨兵，直到 child 自己成功产出过一次新
概括为止（可能永远等不到）。title 因为在 fork.py 里被显式丢弃 + 用调用方传入的
K_child 密文重设，从未中招。

这里钉住：加密源对话的 preview/summary_overall/summary_latest 明文哨兵 + 密文，
一个字段都不能原样出现在 child meta 里；title_ciphertext 必须等于调用方传入的
new_title_ciphertext（新 key 加密的那份），而不是源对话的旧密文。
"""
import json
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.join(_HERE, "..")
_REPO_ROOT = os.path.join(_BACKEND, "..")
_TMPDIR = tempfile.mkdtemp(prefix="flops_fork_test_")
os.environ["FLOPS_SQLITE_PATH"] = os.path.join(_TMPDIR, "test.sqlite")
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _REPO_ROOT)

# store.py 透传 import 到 subsystems.auth_system -> infra.transport_key，后者在模块
# 加载期就要读一把真实 RSA PEM（config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH）——跟本测试
# 要验的 fork 字段拷贝逻辑毫无关系，纯属传递依赖的副作用。本机 config.py 没配这项时
# （比如只跑 Desktop 侧开发、没有完整 server 密钥）现场生成一把一次性 key 补上，
# 不碰仓库里的 config.py；真机/CI 上 config.py 本就配了真实路径，这段是 no-op。
import config as _config  # noqa: E402

if not getattr(_config, "FLOPS_TRANSPORT_PRIVATE_KEY_PATH", None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    _key_path = os.path.join(_TMPDIR, "transport_key.pem")
    _priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with open(_key_path, "wb") as _f:
        _f.write(_priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ))
    setattr(_config, "FLOPS_TRANSPORT_PRIVATE_KEY_PATH", _key_path)  # noqa: B010 -- 动态补属性，见上注释

from agent.conversation_system.fork import _preserved_compactions, fork_conversation  # noqa: E402
from agent.conversation_system.store import conversation_meta_key  # noqa: E402


# ── FakeRedis：够 fork_conversation 用的字符串 + list + set + pipeline ───────

class FakeRedis:
    def __init__(self):
        self.strings = {}
        self.lists = {}
        self.sets = {}

    def get(self, key):
        v = self.strings.get(key)
        return v.encode("utf-8") if isinstance(v, str) else v

    def set(self, key, value):
        self.strings[key] = value if isinstance(value, str) else value.decode("utf-8")

    def exists(self, key):
        return 1 if (key in self.strings or key in self.lists) else 0

    def delete(self, *keys):
        n = 0
        for key in keys:
            n += int(self.strings.pop(key, None) is not None)
            n += int(self.lists.pop(key, None) is not None)
        return n

    def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(str(v) for v in values)

    def lrange(self, key, start, end):
        lst = self.lists.get(key, [])
        end = len(lst) if end == -1 else end + 1
        return [x.encode("utf-8") for x in lst[start:end]]

    def sadd(self, key, *values):
        self.sets.setdefault(key, set()).update(values)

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


UID = "u_test"
SRC_CID = "c_src_encrypted"

# 源对话的四个 per-conv K 加密字段：明文位是服务端哨兵，密文位是"上一把 K_conv"
# 加密出来的东西（fork_conversation 不解密它们，跟真实场景一样是不透明 blob）。
SRC_SUMMARY_OVERALL_SENTINEL = "[encrypted summary_overall]"
SRC_SUMMARY_OVERALL_CT = "parent-key-summary-overall-ciphertext"
SRC_SUMMARY_LATEST_SENTINEL = "[encrypted summary_latest]"
SRC_SUMMARY_LATEST_CT = "parent-key-summary-latest-ciphertext"
SRC_PREVIEW_SENTINEL = "[encrypted preview]"
SRC_PREVIEW_CT = "parent-key-preview-ciphertext"
SRC_TITLE_CT = "parent-key-title-ciphertext"


def _make_source_redis():
    r = FakeRedis()
    src_meta = {
        "id": SRC_CID,
        "user_id": UID,
        "encrypted": True,
        "title": "[encrypted title]",
        "title_ciphertext": SRC_TITLE_CT,
        "preview": SRC_PREVIEW_SENTINEL,
        "preview_ciphertext": SRC_PREVIEW_CT,
        "summary_overall": SRC_SUMMARY_OVERALL_SENTINEL,
        "summary_overall_ciphertext": SRC_SUMMARY_OVERALL_CT,
        "summary_latest": SRC_SUMMARY_LATEST_SENTINEL,
        "summary_latest_ciphertext": SRC_SUMMARY_LATEST_CT,
        "k_conv_blob": "parent-k-conv-blob",
        "bound_agent_id": "default",
        "message_count": 0,
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }
    r.set(conversation_meta_key(UID, SRC_CID), json.dumps(src_meta, ensure_ascii=False))
    return r, src_meta


def test_fork_does_not_carry_parent_keyed_summary_and_preview_ciphertext():
    r, _src_meta = _make_source_redis()
    k_parent = b"\x01" * 32
    k_child = b"\x02" * 32
    new_title_ct = "child-key-title-ciphertext"

    result = fork_conversation(
        r, UID, SRC_CID,
        k_parent=k_parent,
        k_child=k_child,
        k_child_blob_b64="child-k-conv-blob",
        new_title_ciphertext=new_title_ct,
        new_title_plain=None,
        wrapped_parent_kconv_b64="wrapped-parent-kconv",
        source_title_ciphertext=None,
    )
    child_meta = result["meta"]

    # 事故字段：一个都不能带进 child meta —— 带了就是父 K_conv 密文永远解不开的哨兵。
    for field in (
        "preview", "preview_ciphertext",
        "summary_overall", "summary_overall_ciphertext",
        "summary_latest", "summary_latest_ciphertext",
    ):
        assert field not in child_meta, f"{field} 不应该从父对话原样带进子对话 meta"

    # title 走的是"丢弃父密文 + 用调用方传入的 K_child 密文重设"这条本来就对的路径，
    # 顺带钉住防回归：不能变回继承源密文。
    assert child_meta["title_ciphertext"] == new_title_ct
    assert child_meta["title_ciphertext"] != SRC_TITLE_CT


def test_fork_plaintext_source_unaffected():
    """明文对话没有这些 ciphertext 字段，drop 名单新增项不应该引入副作用。"""
    r = FakeRedis()
    src_meta = {
        "id": SRC_CID,
        "user_id": UID,
        "encrypted": False,
        "title": "普通对话",
        "preview": "上一条消息预览",
        "message_count": 0,
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }
    r.set(conversation_meta_key(UID, SRC_CID), json.dumps(src_meta, ensure_ascii=False))

    result = fork_conversation(
        r, UID, SRC_CID,
        k_parent=None,
        k_child=None,
        k_child_blob_b64=None,
        new_title_ciphertext=None,
        new_title_plain="普通对话（续）",
        wrapped_parent_kconv_b64=None,
        source_title_ciphertext=None,
    )
    child_meta = result["meta"]
    assert child_meta["title"] == "普通对话（续）"
    # 明文对话的 preview 本来就不是 per-conv K 加密的，新增 drop 项不影响它被继承
    # ——但 drop 名单现在无差别丢弃 preview，明文场景下也一并不继承，属预期内的
    # 行为收紧（child 就是没预览的新对话，等第一条消息自己补）。
    assert "preview" not in child_meta


def test_fork_summary_boundaries_never_extend_past_trimmed_history():
    """A copied summary must cover only an unchanged child prefix."""
    source = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ]
    summaries = [
        {"id": "cs-before", "covers_exclusive_end": 1, "summary_text": "s1"},
        {"id": "cs-inside", "covers_exclusive_end": 2, "summary_text": "s2"},
        {"id": "cs-after", "covers_exclusive_end": 3, "summary_text": "s3"},
    ]

    # Trim before the first summary: none can be inherited.
    assert _preserved_compactions(source, source[1:], summaries) == []
    # Trim inside the second summary: only the fully intact first boundary stays.
    assert [r["id"] for r in _preserved_compactions(source, [source[0], source[2]], summaries)] == ["cs-before"]
    # A trim after all covered history does not throw away valid work.
    assert [r["id"] for r in _preserved_compactions(source, list(source), summaries)] == [
        "cs-before", "cs-inside", "cs-after",
    ]


if __name__ == "__main__":
    test_fork_does_not_carry_parent_keyed_summary_and_preview_ciphertext()
    test_fork_plaintext_source_unaffected()
    print("test_fork.py OK")
