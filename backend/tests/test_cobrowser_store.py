"""Cobrowser 窗口状态持久化单测 —— 「这个对话开过哪些窗口」跨设备/跨重启还答得上来。

重点是**索引一致性**：窗口的对话集合（owner + sharedWith）会变（share/unshare/对话删除），
每次写入都必须把不再引用它的对话索引摘掉。漏摘的表现是 unshare 之后那个对话仍查得到这个窗口——
即"关掉的标签又冒出来"，比查不到更难排查。
"""
import importlib.util
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

# 按文件路径直接加载：走 `from tools import ...` 会触发 tools/__init__.py 的整条依赖链
# （navigation → conversation_system → database._sqlite），后者在 import 期就要建库目录，
# 在开发机上直接炸。本模块只依赖标准库，独立加载即可，测试因而在任何机器上都能跑。
_spec = importlib.util.spec_from_file_location(
    "cobrowser_store", os.path.join(_HERE, "..", "agent", "tool_system", "cobrowser_store.py")
)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)


class FakeRedis:
    """够用的内存 Redis：string get/set/delete + set sadd/srem/smembers + pipeline。

    **读一律返回 bytes**，与生产一致：``redis_client_user`` 是 ``decode_responses=False``
    （backend/subsystems/user_system/user_apis.py:387）。早期版本这里返回 str，把一个真 bug 盖住了——
    ``str(b"win-1")`` 得到 ``"b'win-1'"``，索引全部对不上。

    pipeline 在这里是"攒着最后一起执行"的顺序队列（真 Redis 也是顺序执行），
    足以覆盖本模块的用法。
    """

    def __init__(self):
        self.kv = {}
        self.sets = {}

    @staticmethod
    def _b(v):
        return v if isinstance(v, bytes) else str(v).encode("utf-8")

    def get(self, k):
        v = self.kv.get(k)
        return None if v is None else self._b(v)

    def set(self, k, v, ex=None):
        self.kv[k] = v

    def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)
            self.sets.pop(k, None)

    def sadd(self, k, *vs):
        self.sets.setdefault(k, set()).update(self._b(v) for v in vs)

    def srem(self, k, *vs):
        if k in self.sets:
            self.sets[k] -= {self._b(v) for v in vs}

    def smembers(self, k):
        return set(self.sets.get(k, set()))

    def expire(self, k, ttl):
        return True

    def pipeline(self):
        return _Pipe(self)


class _Pipe:
    def __init__(self, r):
        self.r = r
        self.ops = []

    def __getattr__(self, name):
        def _queue(*a, **kw):
            self.ops.append((name, a, kw))
            return self

        return _queue

    def execute(self):
        for name, a, kw in self.ops:
            getattr(self.r, name)(*a, **kw)
        self.ops = []


U = "user-1"
EID = "dev_mac"


def W(wid, owner, shared=None, url="https://e.com", created=1):
    return {
        "window_id": wid,
        "executor_id": EID,
        "owner_conversation_id": owner,
        "shared_with": shared or [],
        "url": url,
        "title": "t",
        "created_at": created,
        "updated_at": created,
    }


# ── window_id 命名空间化：两台机器的 win-1 不能互相覆盖 ──────────────────────


def test_window_id_namespaced_by_executor():
    rec = S.normalize_record({"window_id": "win-1", "owner_conversation_id": "c1"}, executor_id="dev_pc")
    assert rec["window_id"] == "dev_pc:win-1"
    # 已带前缀的不重复加
    rec2 = S.normalize_record({"window_id": "dev_pc:win-1", "owner_conversation_id": "c1"}, executor_id="dev_pc")
    assert rec2["window_id"] == "dev_pc:win-1"


def test_two_executors_same_local_seq_do_not_collide():
    r = FakeRedis()
    S.upsert_windows(r, U, "dev_mac", [{"window_id": "win-1", "owner_conversation_id": "c1", "url": "https://mac"}])
    S.upsert_windows(r, U, "dev_pc", [{"window_id": "win-1", "owner_conversation_id": "c1", "url": "https://pc"}])
    got = S.list_conversation_windows(r, U, "c1")
    assert len(got) == 2
    assert {w["executor_id"] for w in got} == {"dev_mac", "dev_pc"}


# ── 对话 → 窗口 / 窗口 → 对话 双向 ──────────────────────────────────────────


def test_bidirectional_lookup():
    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("w1", "c1", shared=["c2"])])
    assert [w["window_id"] for w in S.list_conversation_windows(r, U, "c1")] == [f"{EID}:w1"]
    assert [w["window_id"] for w in S.list_conversation_windows(r, U, "c2")] == [f"{EID}:w1"]
    rec = S.get_window(r, U, f"{EID}:w1")
    assert rec["owner_conversation_id"] == "c1"
    assert rec["shared_with"] == ["c2"]


def test_unshare_removes_from_that_conversation_index():
    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("w1", "c1", shared=["c2"])])
    assert len(S.list_conversation_windows(r, U, "c2")) == 1
    # unshare：再次上报时 shared_with 不含 c2
    S.upsert_windows(r, U, EID, [W("w1", "c1", shared=[])])
    assert S.list_conversation_windows(r, U, "c2") == []
    assert len(S.list_conversation_windows(r, U, "c1")) == 1


def test_created_at_preserved_across_updates():
    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("w1", "c1", created=1000)])
    S.upsert_windows(r, U, EID, [{"window_id": "w1", "owner_conversation_id": "c1", "url": "https://x", "updated_at": 2000}])
    assert S.get_window(r, U, f"{EID}:w1")["created_at"] == 1000


# ── 关闭 / 对话删除 ────────────────────────────────────────────────────────


def test_remove_window_drops_all_indexes():
    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("w1", "c1", shared=["c2"])])
    S.remove_windows(r, U, [f"{EID}:w1"])
    assert S.list_conversation_windows(r, U, "c1") == []
    assert S.list_conversation_windows(r, U, "c2") == []
    assert S.get_window(r, U, f"{EID}:w1") is None


def test_clear_conversation_keeps_windows_shared_with_others():
    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("w1", "c1", shared=["c2"]), W("w2", "c1")])
    S.clear_conversation(r, U, "c1")
    # w2 只属于 c1 → 整条删除；w1 还被 c2 引用 → 留着，owner 顺位给 c2
    assert S.get_window(r, U, f"{EID}:w2") is None
    left = S.list_conversation_windows(r, U, "c2")
    assert [w["window_id"] for w in left] == [f"{EID}:w1"]
    assert left[0]["owner_conversation_id"] == "c2"
    assert S.list_conversation_windows(r, U, "c1") == []


# ── 执行端重启对账：kill -9 留下的悬挂记录要能收掉 ───────────────────────────


def test_full_reconcile_drops_stale_windows_of_that_executor_only():
    r = FakeRedis()
    S.upsert_windows(r, U, "dev_mac", [W("w1", "c1"), W("w2", "c1")])
    S.upsert_windows(r, U, "dev_pc", [{"window_id": "w9", "owner_conversation_id": "c1", "executor_id": "dev_pc"}])
    # mac 重启后只剩 w1
    stats = S.replace_executor_windows(r, U, "dev_mac", [W("w1", "c1")])
    assert stats["removed"] == 1
    ids = {w["window_id"] for w in S.list_conversation_windows(r, U, "c1")}
    assert ids == {"dev_mac:w1", "dev_pc:w9"}  # 另一台机器的记录不受影响


# ── 健壮性 ────────────────────────────────────────────────────────────────


def test_bad_records_are_dropped_not_raised():
    r = FakeRedis()
    n = S.upsert_windows(r, U, EID, [None, {}, {"window_id": "w"}, {"owner_conversation_id": "c"}, 42])
    assert n == 0
    assert S.list_conversation_windows(r, U, "c1") == []


def test_stale_index_entry_is_pruned_on_read():
    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("w1", "c1")])
    # 模拟 win 键 TTL 过期而索引还在
    r.kv.pop(f"cobrowser:win:{U}:{EID}:w1")
    assert S.list_conversation_windows(r, U, "c1") == []
    assert r.smembers(f"cobrowser:conv:{U}:c1") == set()


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok  {name}")
            except AssertionError as e:
                fails += 1
                print(f"FAIL  {name}: {e}")
    print("all passed" if not fails else f"{fails} failed")
    sys.exit(1 if fails else 0)
