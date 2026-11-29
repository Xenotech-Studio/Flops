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
    "cobrowser_store", os.path.join(_HERE, "..", "agent", "tools", "cobrowser_store.py")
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

    def scard(self, k):
        return len(self.sets.get(k, set()))

    def expire(self, k, ttl):
        return True

    def pipeline(self):
        return _Pipe(self)


def test_native_newtab_stable_identity_and_idempotency():
    r = FakeRedis()
    wid = 'newtab-0123456789abcdef'
    first = S.open_window(r, 'probe', '', 'conv', S.NEW_TAB_URL, wid)
    assert first['window_id'] == wid
    assert first['executor_id'] == ''
    assert first['special'] == 'newtab'
    assert S.open_window(r, 'probe', '', 'conv', S.NEW_TAB_URL, wid) == first
    assert r.scard(S._conv_key('probe', 'conv')) == 1
    assert S.open_window(r, 'probe', '', 'other', S.NEW_TAB_URL, wid) is None
    assert S.open_window(r, 'probe', 'device', 'conv', 'https://example.com', wid) is None
    assert S.open_window(r, 'probe', '', 'conv', S.NEW_TAB_URL, 'newtab-invalid') is None
    assert S.open_window(r, 'another-user', '', 'conv', S.NEW_TAB_URL, wid)['window_id'] == wid
    assert S.close_window(r, 'probe', 'conv', wid)['action'] == 'removed'
    assert r.scard(S._conv_key('probe', 'conv')) == 0


class _Pipe:
    def __init__(self, r):
        self.r = r
        self.ops = []

    def watch(self, *keys):
        pass

    def get(self, key):
        return self.r.get(key)

    def multi(self):
        pass

    def reset(self):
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


def test_shared_tab_has_one_initial_instance_and_explicit_local_open_only():
    r = FakeRedis()
    tab = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/start")
    assert tab and [x["device_id"] for x in tab["instances"]] == ["mac"]
    assert S.list_shared_tabs(r, U, "conv")[0]["shared_tab_id"] == tab["shared_tab_id"]
    # Merely listing on Windows is not materialization; this only happens after
    # the explicit open action.
    opened = S.open_shared_instance(r, U, tab["shared_tab_id"], tab["generation"], "windows")
    assert opened and {x["device_id"] for x in opened["instances"]} == {"mac", "windows"}
    closed = S.close_shared_instance(r, U, tab["shared_tab_id"], tab["generation"], "mac")
    assert closed["ok"] and [x["device_id"] for x in closed["shared_tab"]["instances"]] == ["windows"]


def test_shared_tab_create_mutation_replay_reuses_identity_but_new_mutation_does_not():
    r = FakeRedis()
    first = S.open_shared_tab(r, U, "conv", "mac", "flops://newtab", "create-a")
    replay = S.open_shared_tab(r, U, "conv", "mac", "flops://newtab", "create-a")
    distinct = S.open_shared_tab(r, U, "conv", "mac", "flops://newtab", "create-b")
    assert first and replay and distinct
    assert replay["shared_tab_id"] == first["shared_tab_id"]
    assert distinct["shared_tab_id"] != first["shared_tab_id"]
    assert first["instances"] == [] and len(S.list_shared_tabs(r, U, "conv")) == 2


def test_four_neutral_tabs_converge_on_two_devices_without_replay_growth_or_peer_materialization():
    r = FakeRedis()
    created = [
        S.open_shared_tab(r, U, "four-tabs", "mac", S.NEW_TAB_URL, f"explicit-{index}")
        for index in range(4)
    ]
    assert all(created)
    expected = S.list_shared_tabs(r, U, "four-tabs")
    assert len(expected) == 4
    assert all(tab["instances"] == [] for tab in expected)

    # Both devices consume the same authoritative identities. Reconnect/list
    # replay is read-only, and replaying a committed explicit mutation cannot
    # append another identity.
    assert S.list_shared_tabs(r, U, "four-tabs") == expected
    assert S.list_shared_tabs(r, U, "four-tabs") == expected
    replay = S.open_shared_tab(r, U, "four-tabs", "windows", S.NEW_TAB_URL, "explicit-3")
    assert replay["shared_tab_id"] == created[3]["shared_tab_id"]
    assert len(S.list_shared_tabs(r, U, "four-tabs")) == 4

    # Leaving one neutral page materializes only the initiating device. The
    # peer keeps URL/preview metadata and must not acquire a browser entity.
    navigated = S.navigate_shared_tab(
        r, U, created[0]["shared_tab_id"], 1, 1, "https://example.test/page", "explicit",
    )
    assert navigated["ok"]
    materialized = S.open_shared_instance(r, U, created[0]["shared_tab_id"], 1, "mac")
    assert [row["device_id"] for row in materialized["instances"]] == ["mac"]


def test_shared_tab_revision_and_tombstone_reject_stale_offline_reopen():
    r = FakeRedis()
    tab = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/start")
    assert tab
    # Login/OAuth redirects are instance-local and cannot mutate canonical URL.
    assert S.navigate_shared_tab(r, U, tab["shared_tab_id"], 1, 1, "https://login.example/callback", "automatic")["error"] == "automatic_navigation_is_instance_local"
    published = S.navigate_shared_tab(r, U, tab["shared_tab_id"], 1, 1, "https://example.test/next", "explicit")
    assert published["ok"] and published["shared_tab"]["canonical_revision"] == 2
    assert S.navigate_shared_tab(r, U, tab["shared_tab_id"], 1, 1, "https://stale.example", "explicit")["error"] == "revision_conflict"
    assert S.delete_shared_tab(r, U, tab["shared_tab_id"], 1)["ok"]
    assert S.open_shared_instance(r, U, tab["shared_tab_id"], 1, "windows") is None
    assert S.navigate_shared_tab(r, U, tab["shared_tab_id"], 1, 2, "https://resurrect.example", "explicit")["error"] == "deleted"


def test_shared_selection_is_conversation_wide_cas_and_never_creates_instance():
    r = FakeRedis()
    first = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/a")
    second = S.open_shared_tab(r, U, "conv", "win", "https://example.test/b")
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": "", "revision": 0}
    selected = S.select_shared_tab(r, U, "conv", first["shared_tab_id"], 0)
    assert selected["ok"] and selected["selection"] == {"shared_tab_id": first["shared_tab_id"], "revision": 1}
    # A delayed click/poll cannot replace the newer selection.
    late = S.select_shared_tab(r, U, "conv", second["shared_tab_id"], 0)
    assert late["error"] == "selection_conflict"
    assert len(S.list_shared_tabs(r, U, "conv")[0]["instances"]) == 1
    cleared = S.select_shared_tab(r, U, "conv", "", 1)
    assert cleared["selection"] == {"shared_tab_id": "", "revision": 2}


def test_deleting_selected_shared_tab_advances_and_clears_workspace_selection():
    r = FakeRedis()
    tab = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/a")
    assert tab
    assert S.select_shared_tab(r, U, "conv", tab["shared_tab_id"], 0)["ok"]
    deleted = S.delete_shared_tab(r, U, tab["shared_tab_id"], tab["generation"])
    assert deleted["ok"] and deleted["conversation_id"] == "conv"
    assert deleted["shared_selection"] == {"shared_tab_id": "", "revision": 2}
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": "", "revision": 2}


def test_shared_batch_delete_is_bounded_deduplicated_and_conversation_scoped():
    r = FakeRedis()
    first = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/a")
    second = S.open_shared_tab(r, U, "conv", "win", "https://example.test/b")
    foreign = S.open_shared_tab(r, U, "other", "mac", "https://example.test/c")
    assert first and second and foreign
    targets = [
        {"shared_tab_id": first["shared_tab_id"], "generation": first["generation"]},
        {"shared_tab_id": first["shared_tab_id"], "generation": first["generation"]},
        {"shared_tab_id": second["shared_tab_id"], "generation": second["generation"]},
    ]
    deleted = S.delete_shared_tabs_batch(r, U, "conv", targets)
    assert deleted["ok"] and deleted["deleted_count"] == 2
    assert len(deleted["instances"]) == 2
    assert S.list_shared_tabs(r, U, "conv") == []
    assert len(S.list_shared_tabs(r, U, "other")) == 1
    rejected = S.delete_shared_tabs_batch(r, U, "conv", [{"shared_tab_id": foreign["shared_tab_id"], "generation": 1}])
    assert rejected["error"] == "wrong_conversation"


def _rail(r, conv="conv", count=4):
    for i in range(count):
        assert S.open_shared_tab(r, U, conv, "mac", f"https://example.test/{i}")
    return [row["shared_tab_id"] for row in S.list_shared_tabs(r, U, conv)]


def _select(r, tab_id, conv="conv"):
    current = S.get_shared_selection(r, U, conv)
    assert S.select_shared_tab(r, U, conv, tab_id, current["revision"])["ok"]


def _delete(r, tab_id):
    return S.delete_shared_tab(r, U, tab_id, 1)


def test_deleting_selected_shared_tab_moves_selection_left_first_for_any_deleter():
    """An Agent/server-side delete must leave the same selection a UI × would."""
    r = FakeRedis()
    a, b, c, d = _rail(r)
    _select(r, c)
    assert _delete(r, c)["shared_selection"] == {"shared_tab_id": b, "revision": 2}
    _select(r, a)  # first chip: no left neighbour, so the right one
    assert _delete(r, a)["shared_selection"] == {"shared_tab_id": b, "revision": 4}
    assert _delete(r, b)["shared_selection"] == {"shared_tab_id": d, "revision": 5}
    assert _delete(r, d)["shared_selection"] == {"shared_tab_id": "", "revision": 6}


def test_deleting_unselected_shared_tab_leaves_selection_alone():
    r = FakeRedis()
    a, b, c, _d = _rail(r)
    _select(r, b)
    assert _delete(r, a)["shared_selection"] is None
    assert _delete(r, c)["shared_selection"] is None
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": b, "revision": 1}


def test_batch_delete_fallback_skips_every_tab_in_the_batch():
    r = FakeRedis()
    a, b, c, d = _rail(r, count=5)[:4]
    _select(r, c)
    batch = [{"shared_tab_id": x, "generation": 1} for x in (c, b, a)]
    result = S.delete_shared_tabs_batch(r, U, "conv", batch)
    # Never a neighbour that disappears in the same request.
    assert result["shared_selection"]["shared_tab_id"] == d
    assert S.get_shared_selection(r, U, "conv")["shared_tab_id"] == d


def test_select_unselected_never_overrides_a_selection():
    r = FakeRedis()
    a, b, _c, _d = _rail(r)
    first = S.select_unselected_shared_tab(r, U, "conv", a)
    assert first["ok"] and first["selection"] == {"shared_tab_id": a, "revision": 1}
    again = S.select_unselected_shared_tab(r, U, "conv", b)
    assert again["error"] == "already_selected"
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": a, "revision": 1}
    # A selection that points at a deleted identity counts as unselected.
    r.delete(S._shared_tab_key(U, a))
    assert S.select_unselected_shared_tab(r, U, "conv", b)["selection"] == {"shared_tab_id": b, "revision": 2}


def test_delete_fallback_and_carry_over_cas_against_real_redis(monkeypatch):
    """Real WATCH semantics (isolated test Redis): a concurrent rail change or
    click during the transaction is retried or wins, never overwritten."""
    import redis

    r = redis.Redis()
    user = f"probe-{S.secrets.token_hex(4)}"
    for i in range(3):
        tab, _ = S.create_shared_tab(r, user, "conv", "mac", f"https://example.test/{i}", f"m{i}")
        assert tab
    a, b, c = [row["shared_tab_id"] for row in S.list_shared_tabs(r, user, "conv")]
    assert S.select_shared_tab(r, user, "conv", c, 0)["ok"]
    original = S._shared_close_fallback
    picks = []

    def racing_fallback(*args):
        pick = original(*args)
        picks.append(pick)
        if len(picks) == 1:
            # Another device deletes the chosen fallback before this commits.
            assert S.delete_shared_tab(redis.Redis(), user, pick, 1)["ok"]
        return pick

    monkeypatch.setattr(S, "_shared_close_fallback", racing_fallback)
    result = S.delete_shared_tab(r, user, c, 1)
    assert picks == [b, a], "WATCH on the rail forces a retry with a live neighbour"
    assert result["ok"] and result["shared_selection"]["shared_tab_id"] == a
    assert S.get_shared_selection(r, user, "conv")["shared_tab_id"] == a
    monkeypatch.setattr(S, "_shared_close_fallback", original)

    # Carry-over loses to an explicit click that lands first.
    assert S.select_shared_tab(r, user, "conv", "", S.get_shared_selection(r, user, "conv")["revision"])["ok"]
    stale = S.get_shared_selection(r, user, "conv")
    original_select = S.select_shared_tab

    def click_first(client, uid, cid, tab_id, base):
        original_select(redis.Redis(), uid, cid, a, stale["revision"])
        return original_select(client, uid, cid, tab_id, base)

    monkeypatch.setattr(S, "select_shared_tab", click_first)
    d, _ = S.create_shared_tab(r, user, "conv", "mac", "https://example.test/d", "md")
    assert d
    lost = S.select_unselected_shared_tab(r, user, "conv", d["shared_tab_id"])
    assert lost["error"] == "selection_conflict"
    assert S.get_shared_selection(r, user, "conv")["shared_tab_id"] == a


def test_shared_selection_endpoints_expose_one_workspace_identity_without_executor_gate():
    """Selection is workspace presentation, not a browser command or instance open."""
    import asyncio
    import pytest

    r = FakeRedis()
    tab = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/a")
    select, pushed, error = _endpoint("cobrowser_shared_tab_select", r)
    listing, _, _ = _endpoint("cobrowser_shared_tabs_list", r)
    result = asyncio.run(select({"conversation_id": "conv", "shared_tab_id": tab["shared_tab_id"], "base_revision": 0}, U))
    assert result["selection"]["shared_tab_id"] == tab["shared_tab_id"]
    assert pushed == [("cobrowser_shared_selection", (U, "conv", result["selection"]))]
    assert asyncio.run(listing("conv", U))["shared_selection"] == result["selection"]
    with pytest.raises(error) as ex:
        asyncio.run(select({"conversation_id": "conv", "shared_tab_id": tab["shared_tab_id"], "base_revision": 0}, U))
    assert ex.value.status_code == 409
    assert len(S.list_shared_tabs(r, U, "conv")[0]["instances"]) == 1


def test_shared_delete_endpoint_is_user_authenticated_not_requester_capability_gated():
    import asyncio

    r = FakeRedis()
    tab = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/a")
    assert tab and S.select_shared_tab(r, U, "conv", tab["shared_tab_id"], 0)["ok"]
    delete, pushed, _ = _endpoint("cobrowser_shared_tab_delete", r)
    # No device_id: an offline/legacy renderer can still tombstone a visible
    # shared identity; the server targets recorded instance devices itself.
    result = asyncio.run(delete({"shared_tab_id": tab["shared_tab_id"], "generation": tab["generation"]}, U))
    assert result["deleted"]
    assert S.list_shared_tabs(r, U, "conv") == []
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": "", "revision": 2}
    assert ("cobrowser_shared_selection", (U, "conv", {"shared_tab_id": "", "revision": 2})) in pushed


def test_shared_batch_delete_endpoint_coalesces_reaps_by_device():
    import asyncio

    r = FakeRedis()
    first = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/a")
    second = S.open_shared_tab(r, U, "conv", "mac", "https://example.test/b")
    assert first and second
    endpoint, pushed, _ = _endpoint("cobrowser_shared_tab_delete_batch", r)
    result = asyncio.run(endpoint({"conversation_id": "conv", "targets": [
        {"shared_tab_id": first["shared_tab_id"], "generation": 1},
        {"shared_tab_id": second["shared_tab_id"], "generation": 1},
    ]}, U))
    assert result["deleted_count"] == 2
    assert S.list_shared_tabs(r, U, "conv") == []
    relay = next(call for call in pushed if call[0] == "relay")
    assert relay[2]["device_id"] == "mac"
    assert len(relay[2]["arguments"]["args"]["tabs"]) == 2


def test_agent_delete_endpoint_publishes_the_neighbour_selection():
    """local_browser_shared_tabs op=delete reaches /shared_tabs/delete with no
    UI fallback behind it; the endpoint itself must leave a selection."""
    import asyncio

    r = FakeRedis()
    a, b, _c, _d = _rail(r)
    _select(r, b)
    delete, pushed, _ = _endpoint("cobrowser_shared_tab_delete", r)
    result = asyncio.run(delete({"shared_tab_id": b, "generation": 1}, U))
    selection = {"shared_tab_id": a, "revision": 2}
    assert result["shared_selection"] == selection
    assert ("cobrowser_shared_selection", (U, "conv", selection)) in pushed


def test_legacy_adoption_carries_the_presented_highlight_into_an_unselected_workspace():
    import asyncio

    r = FakeRedis()
    S.upsert_windows(r, U, EID, [W("win-shown", "conv"), W("win-bg", "conv", url="https://e.com/bg"),
                                 W("win-old", "conv", url="https://e.com/old")])
    migrated = {wid: S.migrate_legacy_window_to_shared(r, U, "conv", f"{EID}:{wid}", EID)["shared_tab"]
                for wid in ("win-shown", "win-bg", "win-old")}
    # Migration alone never selects (the bug: chip shown, nothing highlighted).
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": "", "revision": 0}
    adopt, pushed, _ = _endpoint("_cobrowser_adopt_legacy_shared_instance", r)
    replies = {"win-bg": {"ok": True, "presented": False}, "win-old": {"ok": True},
               "win-shown": {"ok": True, "presented": True}}

    async def relay(**kwargs):
        args = kwargs["arguments"]["args"]
        assert kwargs["arguments"]["command"] == "sharedtab.adopt"
        return replies[args["legacyWindowId"]]

    adopt.__globals__["_send_run_tool_and_wait_stream"] = relay
    # Background tabs and executors that do not report `presented` never select.
    asyncio.run(adopt(U, EID, "win-bg", migrated["win-bg"]))
    asyncio.run(adopt(U, EID, "win-old", migrated["win-old"]))
    assert S.get_shared_selection(r, U, "conv") == {"shared_tab_id": "", "revision": 0}
    asyncio.run(adopt(U, EID, "win-shown", migrated["win-shown"]))
    selection = {"shared_tab_id": migrated["win-shown"]["shared_tab_id"], "revision": 1}
    assert S.get_shared_selection(r, U, "conv") == selection
    assert ("cobrowser_shared_selection", (U, "conv", selection)) in pushed
    # A later presented adoption (e.g. another device's tab) cannot steal it.
    replies["win-bg"] = {"ok": True, "presented": True}
    pushed.clear()
    asyncio.run(adopt(U, EID, "win-bg", migrated["win-bg"]))
    assert S.get_shared_selection(r, U, "conv") == selection
    assert not [call for call in pushed if call[0] == "cobrowser_shared_selection"]


def test_adjacent_creation_order_and_idempotent_sync():
    r = FakeRedis()
    original = [S.open_window(r, U, EID, 'probe', 'https://example.com') for _ in range(5)]
    ids = [row['window_id'] for row in original]
    S.reorder_windows(r, U, 'probe', ids)
    new_id = 'newtab-0123456789abcdef'
    new = S.open_window(r, U, '', 'probe', S.NEW_TAB_URL, new_id, ids[2])
    order = lambda: [w['window_id'] for w in S.list_conversation_windows(r, U, 'probe')]
    assert order() == ids[:3] + [new_id] + ids[3:]
    assert new['sort_key'] == 3
    assert S.open_window(r, U, '', 'probe', S.NEW_TAB_URL, new_id, ids[0]) == new
    # Manual reorder must survive creation retries and normal executor sync.
    dragged = list(reversed(order()))
    S.reorder_windows(r, U, 'probe', dragged)
    S.open_window(r, U, '', 'probe', S.NEW_TAB_URL, new_id, ids[2])
    assert order() == dragged
    popup = {**original[0], 'window_id': f'{EID}:popup', 'sort_key': None, 'insert_after': ids[2]}
    assert S.upsert_windows(r, U, EID, [popup]) == 1
    at = dragged.index(ids[2]) + 1
    expected = dragged[:at] + [popup['window_id']] + dragged[at:]
    assert order() == expected
    S.reorder_windows(r, U, 'probe', list(reversed(expected)))
    assert S.upsert_windows(r, U, EID, [popup]) == 1
    assert order() == list(reversed(expected))
    # A consumed default page remains shared metadata; its local replacement
    # occupies precisely its position when the consumed row is hidden locally.
    before = order()
    replacement = {**popup, 'window_id': f'{EID}:replacement', 'insert_after': '', 'insert_before': new_id}
    assert S.upsert_windows(r, U, EID, [replacement]) == 1
    visible = [wid for wid in order() if wid != new_id]
    assert visible == [replacement['window_id'] if wid == new_id else wid for wid in before]


def test_insertion_last_and_foreign_anchor():
    r = FakeRedis()
    first = S.open_window(r, U, EID, 'probe', 'https://example.com')
    second = S.open_window(r, U, '', 'probe', S.NEW_TAB_URL, '', first['window_id'])
    third = S.open_window(r, U, '', 'probe', S.NEW_TAB_URL, '', second['window_id'])
    assert [w['window_id'] for w in S.list_conversation_windows(r, U, 'probe')] == [
        first['window_id'], second['window_id'], third['window_id']]
    unrelated = S.open_window(r, U, '', 'other', S.NEW_TAB_URL, '', first['window_id'])
    assert unrelated['sort_key'] is None


def test_insertion_retries_against_concurrent_drag():
    from redis.exceptions import WatchError
    r = FakeRedis()
    initial = [S.open_window(r, U, EID, 'probe', 'https://example.com') for _ in range(3)]
    ids = [row['window_id'] for row in initial]
    S.reorder_windows(r, U, 'probe', ids)
    original_pipeline = r.pipeline
    raced = False

    def racing_pipeline():
        pipe = original_pipeline()
        original_execute = pipe.execute

        def execute():
            nonlocal raced
            if not raced:
                raced = True
                S.reorder_windows(r, U, 'probe', list(reversed(ids)))
                raise WatchError('simulated concurrent drag')
            return original_execute()

        pipe.execute = execute
        return pipe

    r.pipeline = racing_pipeline
    popup = {**initial[0], 'window_id': f'{EID}:popup', 'sort_key': None, 'insert_after': ids[1]}
    assert S.upsert_windows(r, U, EID, [popup]) == 1
    assert [w['window_id'] for w in S.list_conversation_windows(r, U, 'probe')] == [
        ids[2], ids[1], popup['window_id'], ids[0]]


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


def test_newtab_has_no_device_and_is_retained_by_every_executor():
    r = FakeRedis()
    rec = S.open_window(r, U, "dev_mac", "c1", S.NEW_TAB_URL)
    assert rec["special"] == "newtab"
    assert rec["executor_id"] == ""
    assert rec["window_id"].startswith("newtab-")
    for device in ["dev_mac", "dev_pc"]:
        assert S.list_executor_window_ids(r, U, device) == [rec["window_id"]]
        assert r.smembers(S._exec_key(U, device)) == set()
    assert S.list_conversation_windows(r, U, "c1") == [rec]


def test_newtab_open_without_executor_but_regular_page_still_requires_one():
    r = FakeRedis()
    assert S.open_window(r, U, "", "c1", S.NEW_TAB_URL)
    assert S.open_window(r, U, "", "c1", "https://example.com") is None
    assert S.open_window(r, U, EID, "c1", "https://example.com")["executor_id"] == EID


def test_replica_sync_cannot_bind_overwrite_or_resurrect_newtab():
    r = FakeRedis()
    rec = S.open_window(r, U, "", "c1", S.NEW_TAB_URL)
    wid = rec["window_id"]
    for device in ["dev_mac", "dev_pc"]:
        assert S.upsert_windows(r, U, device, [{**rec, "url": "https://other.test"}]) == 0
        assert S.upsert_windows(r, U, device, [W(f"{device}:{wid}", "c1")]) == 0
        assert S.get_window(r, U, wid) == rec
    S.close_window(r, U, "c1", wid)
    assert S.upsert_windows(r, U, "dev_pc", [rec]) == 0
    assert S.list_conversation_windows(r, U, "c1") == []


def test_executor_full_reconcile_does_not_delete_neutral_tabs():
    r = FakeRedis()
    rec = S.open_window(r, U, "", "c1", S.NEW_TAB_URL)
    for device in ["dev_mac", "dev_pc"]:
        S.replace_executor_windows(r, U, device, [])
        assert S.get_window(r, U, rec["window_id"]) == rec


def test_neutral_close_removes_all_replica_retention_and_respects_conversation():
    r = FakeRedis()
    rec = S.open_window(r, U, "", "c1", S.NEW_TAB_URL)
    wid = rec["window_id"]
    assert not S.close_window(r, U, "other", wid)["ok"]
    assert S.close_window(r, U, "c1", wid)["action"] == "removed"
    assert S.close_window(r, U, "c1", wid)["ok"]
    assert S.list_conversation_windows(r, U, "c1") == []
    assert S.list_executor_window_ids(r, U, "dev_mac") == []
    assert S.list_executor_window_ids(r, U, "dev_pc") == []


def test_neutral_reorder_and_conversation_delete():
    r = FakeRedis()
    neutral = S.open_window(r, U, "", "c1", S.NEW_TAB_URL)
    regular = S.open_window(r, U, EID, "c1", "https://example.com")
    S.reorder_windows(r, U, "c1", [regular["window_id"], neutral["window_id"]])
    assert [w["window_id"] for w in S.list_conversation_windows(r, U, "c1")] == [regular["window_id"], neutral["window_id"]]
    S.clear_conversation(r, U, "c1")
    assert S.list_executor_window_ids(r, U, "dev_pc") == []
    assert S.list_executor_window_ids(r, U, EID) == []


def test_legacy_newtab_migrates_without_losing_membership_and_cannot_resurrect():
    r = FakeRedis()
    old = W("win-legacy", "c1", shared=["c2"], url=S.NEW_TAB_URL, created=123)
    S.upsert_windows(r, U, EID, [old])
    S.reorder_windows(r, U, "c1", [EID + ":win-legacy"])
    rec = S.list_conversation_windows(r, U, "c1")[0]
    assert rec["special"] == "newtab" and rec["executor_id"] == ""
    assert rec["created_at"] == 123 and rec["sort_key"] == 0
    wid = rec["window_id"]
    assert S.list_conversation_windows(r, U, "c2")[0]["window_id"] == wid
    assert S.list_executor_window_ids(r, U, "dev_pc") == [wid]
    assert S.list_executor_window_ids(r, U, EID) == [wid]
    assert S.upsert_windows(r, U, EID, [old]) == 0
    assert S.close_window(r, U, "c1", EID + ":win-legacy")["action"] == "unshared"
    assert S.close_window(r, U, "c2", wid)["action"] == "removed"
    assert S.upsert_windows(r, U, EID, [old]) == 0
    assert S.list_conversation_windows(r, U, "c1") == []
    assert S.list_executor_window_ids(r, U, EID) == []


def _endpoint(name, redis):
    """Exercise the actual endpoint body without importing server's unrelated runtime dependencies."""
    import ast
    import asyncio
    import typing
    from pathlib import Path

    tree = ast.parse((Path(__file__).parents[2] / "server.py").read_text())
    node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    node.decorator_list = []
    calls = []

    class HTTPError(Exception):
        def __init__(self, status_code, detail):
            self.status_code = status_code
            super().__init__(detail)

    async def no_relay(*args, **kwargs):
        calls.append(("relay", args, kwargs))
        return None

    namespace = {
        "asyncio": asyncio, "Dict": typing.Dict, "Any": typing.Any, "List": typing.List,
        "cast": typing.cast, "Depends": lambda _: None, "get_current_user_id": None,
        "HTTPException": HTTPError, "redis_client_user": redis, "cobrowser_store": S,
        "_cobrowser_push_tab_new": lambda *args: calls.append(args),
        "_inbox_sse_notify_cobrowser_shared_selection": _inbox_shared_selection(calls),
        "_inbox_sse_notify_cobrowser_shared_tabs_changed": _inbox_shared_tabs_changed(calls),
        "_require_shared_tab_v2_executor": lambda _user, device: device,
        "_shared_browser_refusal": lambda *_args: None,
        "_send_run_tool_and_wait_stream": no_relay,
        "uuid": __import__("uuid"),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "server.py", "exec"), namespace)
    return namespace[name], calls, HTTPError


def _inbox_shared_selection(calls):
    async def notify(*args):
        calls.append(("cobrowser_shared_selection", args))
    return notify


def _inbox_shared_tabs_changed(calls):
    async def notify(*args):
        calls.append(("cobrowser_shared_tabs_changed", args))
    return notify


def test_open_endpoint_accepts_neutral_without_device_and_does_not_push():
    import asyncio
    import pytest

    r = FakeRedis()
    endpoint, pushed, error = _endpoint("cobrowser_windows_open", r)
    response = asyncio.run(endpoint({"conversation_id": "c1", "url": S.NEW_TAB_URL}, U))
    assert response["window"]["executor_id"] == ""
    assert pushed == []
    with pytest.raises(error) as ex:
        asyncio.run(endpoint({"conversation_id": "c1", "url": "https://example.com"}, U))
    assert ex.value.status_code == 400
    asyncio.run(endpoint({"conversation_id": "c1", "url": "https://example.com", "device_id": EID}, U))
    assert pushed[0][1] == EID


def test_sync_endpoint_cannot_remove_neutral_meta():
    import asyncio

    r = FakeRedis()
    rec = S.open_window(r, U, "", "c1", S.NEW_TAB_URL)
    endpoint, _, _ = _endpoint("cobrowser_windows_sync", r)
    response = asyncio.run(endpoint({"executor_id": EID, "removed": [rec["window_id"]], "upsert": [rec]}, U))
    assert response == {"ok": True, "upserted": 0, "removed": 0}
    assert S.get_window(r, U, rec["window_id"]) == rec


def test_reconciliation_does_not_treat_redis_failure_as_empty_meta():
    import pytest

    class BrokenRead(FakeRedis):
        def get(self, key):
            raise ConnectionError("offline")

    r = BrokenRead()
    r.sadd(S._newtab_key(U), "newtab-0123456789abcdef")
    with pytest.raises(ConnectionError):
        S.list_executor_window_ids(r, U, EID)
    assert r.smembers(S._newtab_key(U)) == {b"newtab-0123456789abcdef"}


def test_legacy_to_shared_migration_is_idempotent_and_fences_old_sync():
    r = FakeRedis()
    old = W("win-v1", "c-v2", url="https://example.com/private")
    assert S.upsert_windows(r, U, EID, [old]) == 1
    first = S.migrate_legacy_window_to_shared(r, U, "c-v2", EID + ":win-v1", EID)
    assert first["ok"] and not first.get("already_migrated")
    tab = first["shared_tab"]
    assert tab["canonical_url"] == old["url"]
    assert [x["device_id"] for x in tab["instances"]] == [EID]
    again = S.migrate_legacy_window_to_shared(r, U, "c-v2", EID + ":win-v1", EID)
    assert again["ok"] and again["already_migrated"]
    # A stale offline v1 process cannot write the retired identity back.
    assert S.upsert_windows(r, U, EID, [old]) == 0
    assert S.get_window(r, U, EID + ":win-v1") is None
    assert S.list_shared_tabs(r, U, "c-v2")[0]["shared_tab_id"] == tab["shared_tab_id"]


def test_legacy_migration_never_merges_same_url_or_shared_v1_record():
    r = FakeRedis()
    a, b = W("a", "c-v2", url="https://same.example"), W("b", "c-v2", url="https://same.example")
    assert S.upsert_windows(r, U, EID, [a, b]) == 2
    assert S.migrate_legacy_window_to_shared(r, U, "c-v2", EID + ":a", EID)["ok"]
    assert S.migrate_legacy_window_to_shared(r, U, "c-v2", EID + ":b", EID)["ok"]
    assert len(S.list_shared_tabs(r, U, "c-v2")) == 2
    shared = dict(W("shared", "c-v2"), shared_with=["other"])
    S.upsert_windows(r, U, EID, [shared])
    result = S.migrate_legacy_window_to_shared(r, U, "c-v2", EID + ":shared", EID)
    assert result == {"ok": False, "error": "multi_conversation_requires_explicit_migration"}


def test_real_redis_migration_cas_against_inflight_sync_and_navigation():
    """Exercise WATCH/MULTI on isolated Redis, including both directions of the race."""
    import shutil
    import subprocess
    import time
    import pytest
    import redis

    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("redis-server required for transaction integration test")
    import tempfile
    socket_dir = tempfile.mkdtemp(prefix="cb-redis-", dir="/tmp")
    socket = socket_dir + "/redis.sock"
    process = subprocess.Popen([binary, "--port", "0", "--unixsocket", socket,
                                "--save", "", "--appendonly", "no"], stdout=subprocess.DEVNULL)
    r = redis.Redis(unix_socket_path=socket)
    try:
        for _ in range(100):
            try:
                if r.ping():
                    break
            except redis.ConnectionError:
                time.sleep(0.02)
        else:
            raise AssertionError("isolated Redis did not start")

        class Interleave:
            def __init__(self, action):
                self.action = action

            def __getattr__(self, name):
                return getattr(r, name)

            def pipeline(self):
                pipe = r.pipeline()
                original = pipe.multi

                def multi():
                    action, self.action = self.action, None
                    if action:
                        action()
                    original()

                pipe.multi = multi
                return pipe

        old = W("win-race", "race", url=S.NEW_TAB_URL)
        S.upsert_windows(r, U, EID, [old])
        hooked = Interleave(lambda: S.list_conversation_windows(r, U, "race"))
        assert S.upsert_windows(hooked, U, EID, [old]) == 0
        rec = S.list_conversation_windows(r, U, "race")[0]
        assert rec["special"] == "newtab"
        assert S.get_window(r, U, EID + ":win-race") is None
        assert S.list_executor_window_ids(r, U, "other-device") == [rec["window_id"]]

        old = W("win-navigate", "navigate", url=S.NEW_TAB_URL)
        S.upsert_windows(r, U, EID, [old])
        navigated = dict(old, url="https://example.com/search")
        hooked = Interleave(lambda: S.upsert_windows(r, U, EID, [navigated]))
        rec = S.list_conversation_windows(hooked, U, "navigate")[0]
        assert rec["url"] == navigated["url"] and rec["executor_id"] == EID
        assert not rec.get("special"), "a concurrently navigated real page must keep its device"

        # v2 uses WATCH/MULTI as well: an out-of-order revision loses, and a
        # stale offline instance cannot recreate a tombstoned tab.
        tab = S.open_shared_tab(r, U, "v2-race", EID, "https://start.example")
        assert tab
        assert S.navigate_shared_tab(r, U, tab["shared_tab_id"], 1, 1, "https://first.example", "explicit")["ok"]
        stale = S.navigate_shared_tab(r, U, tab["shared_tab_id"], 1, 1, "https://late.example", "explicit")
        assert stale["error"] == "revision_conflict"
        assert S.delete_shared_tab(r, U, tab["shared_tab_id"], 1)["ok"]
        assert S.open_shared_instance(r, U, tab["shared_tab_id"], 1, "offline") is None
    finally:
        r.close()
        process.terminate()
        process.wait(timeout=5)
        shutil.rmtree(socket_dir)


def test_shared_order_is_authoritative_cas_and_title_is_document_revision_fenced():
    redis = FakeRedis()
    tabs = [S.open_shared_tab(redis, U, "ordered", EID, f"https://example.test/{i}", f"m-{i}") for i in range(3)]
    initial = S.list_shared_tabs(redis, U, "ordered")
    ids = [str(row["shared_tab_id"]) for row in initial]
    moved = [ids[2], ids[0], ids[1]]
    result = S.reorder_shared_tabs(redis, U, "ordered", moved, 0)
    assert result == {"ok": True, "shared_order": {"order": moved, "revision": 1}}
    assert [row["shared_tab_id"] for row in S.list_shared_tabs(redis, U, "ordered")] == moved
    conflict = S.reorder_shared_tabs(redis, U, "ordered", ids, 0)
    assert not conflict["ok"] and conflict["error"] == "order_conflict"
    assert [row["shared_tab_id"] for row in S.list_shared_tabs(redis, U, "ordered")] == moved
    assert not S.reorder_shared_tabs(redis, U, "ordered", moved[:-1], 1)["ok"]

    current = S.list_shared_tabs(redis, U, "ordered")[0]
    updated = S.update_shared_title(redis, U, current["shared_tab_id"], current["generation"],
                                    current["canonical_revision"], current["canonical_url"], "Shared title")
    assert updated["ok"] and updated["changed"] and updated["shared_tab"]["title"] == "Shared title"
    navigated = S.navigate_shared_tab(redis, U, current["shared_tab_id"], current["generation"],
                                      current["canonical_revision"], "https://example.test/new", "explicit")
    assert navigated["ok"] and navigated["shared_tab"]["title"] == ""
    stale = S.update_shared_title(redis, U, current["shared_tab_id"], current["generation"],
                                  current["canonical_revision"], current["canonical_url"], "Old title")
    assert not stale["ok"] and stale["error"] == "stale_document"
    assert next(row for row in S.list_shared_tabs(redis, U, "ordered")
                if row["shared_tab_id"] == current["shared_tab_id"])["title"] == ""


def test_shared_create_http_keeps_legacy_creation_and_replay_has_no_side_effects():
    import ast
    import asyncio
    import typing
    from pathlib import Path

    from fastapi import Depends, FastAPI, HTTPException
    from fastapi.testclient import TestClient

    redis = FakeRedis()
    app = FastAPI()
    selections = []
    metadata = []
    pushes = []

    async def selection(*args):
        selections.append(args)

    async def changed(*args):
        metadata.append(args)

    async def finish_push():
        pass

    def push(*args, **kwargs):
        pushes.append((args, kwargs))
        return finish_push()

    tree = ast.parse((Path(__file__).parents[2] / "server.py").read_text())
    handler = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "cobrowser_shared_tabs_open")
    namespace = {
        "app": app, "asyncio": asyncio, "Dict": typing.Dict, "Any": typing.Any,
        "Optional": typing.Optional, "cast": typing.cast, "Depends": Depends,
        "HTTPException": HTTPException, "get_current_user_id": lambda: U,
        "redis_client_user": redis, "cobrowser_store": S,
        "_require_shared_tab_v2_executor": lambda _user, device: device,
        "_inbox_sse_notify_cobrowser_shared_selection": selection,
        "_inbox_sse_notify_cobrowser_shared_tabs_changed": changed,
        "_cobrowser_push_shared_instance": push,
    }
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "server.py", "exec"), namespace)
    path = "/api/cobrowser/shared_tabs/open"
    body = {"conversation_id": "conv", "device_id": EID, "url": "https://example.test/"}
    with TestClient(app) as client:
        first_legacy = client.post(path, json=body)
        second_legacy = client.post(path, json=body)
        assert first_legacy.status_code == second_legacy.status_code == 200
        assert first_legacy.json()["shared_tab"]["shared_tab_id"] != second_legacy.json()["shared_tab"]["shared_tab_id"]
        keyed_body = dict(body, mutation_id="same-create")
        first = client.post(path, json=keyed_body)
        assert first.status_code == 200
        tab = first.json()["shared_tab"]
        selection_before = S.get_shared_selection(redis, U, "conv")
        selection_after_click = S.select_shared_tab(
            redis, U, "conv", first_legacy.json()["shared_tab"]["shared_tab_id"], selection_before["revision"],
        )["selection"]
        assert len(selections) == len(metadata) == len(pushes) == 3
        assert [kwargs for _args, kwargs in pushes] == [
            {"activate": True, "claim_mutation_id": ""},
            {"activate": True, "claim_mutation_id": ""},
            {"activate": True, "claim_mutation_id": "same-create"},
        ]
        background = client.post(path, json=dict(body, mutation_id="background-create", select=False))
        assert background.status_code == 200
        assert pushes[-1][1] == {"activate": False, "claim_mutation_id": "background-create"}
        replay = client.post(path, json=keyed_body)
        assert replay.status_code == 200
        assert replay.json() == {"ok": True, "shared_tab": tab, "selection": None}
        assert S.get_shared_selection(redis, U, "conv") == selection_after_click
        assert len(selections) == 3 and len(metadata) == len(pushes) == 4
        assert len(S.list_shared_tabs(redis, U, "conv")) == 4
        assert S.delete_shared_tab(redis, U, tab["shared_tab_id"], tab["generation"])["ok"]
        assert client.post(path, json=keyed_body).status_code == 409
        assert len(S.list_shared_tabs(redis, U, "conv")) == 3


def test_concurrent_shared_create_returns_one_atomic_creation_marker(pytestconfig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from redis import Redis

    barrier = Barrier(2)
    store = S._store_shared_tab

    def concurrent_store(*args):
        store(*args)
        barrier.wait(timeout=5)

    monkeypatch.setattr(S, "_store_shared_tab", concurrent_store)
    with Redis(unix_socket_path=pytestconfig._flops_test_redis_socket) as redis:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda dev: S.create_shared_tab(redis, U, "create-race", dev, "https://example.test/", "same"),
                ("synthetic-mac", "synthetic-pc"),
            ))
        assert sorted(created for _, created in results) == [False, True]
        first, _ = results[0]
        second, _ = results[1]
        assert first == second and len(first["instances"]) == 1
        assert S.list_shared_tabs(redis, U, "create-race") == [first]


def test_real_navigate_handler_turns_a_neutral_newtab_into_one_local_instance_and_notifies_followers():
    """Exercise the production HTTP handler, not merely the store mutation.

    A device-neutral flops://newtab has no browser entity.  The first explicit
    navigation must preserve its shared identity, materialize only the source
    device, and invalidate the other renderer through the realtime inbox.
    """
    import ast
    import asyncio
    import typing
    from pathlib import Path

    redis = FakeRedis()
    neutral = S.open_shared_tab(redis, U, "neutral-conv", "synthetic-mac", S.NEW_TAB_URL, "newtab-click")
    assert neutral and neutral["instances"] == []
    changes, pushes = [], []

    async def changed(*args):
        changes.append(args)

    async def push(*args, **kwargs):
        pushes.append((args, kwargs))

    tree = ast.parse((Path(__file__).parents[2] / "server.py").read_text())
    handler = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "cobrowser_shared_tab_navigate")
    handler.decorator_list = []

    class HTTPError(Exception):
        def __init__(self, status_code, detail):
            self.status_code = status_code
            super().__init__(detail)

    namespace = {
        "asyncio": asyncio, "Dict": typing.Dict, "Any": typing.Any, "List": typing.List,
        "cast": typing.cast, "Depends": lambda _: None, "HTTPException": HTTPError,
        "get_current_user_id": None, "redis_client_user": redis, "cobrowser_store": S,
        "_require_shared_tab_v2_executor": lambda _user, device: device,
        "_cobrowser_push_shared_instance": push,
        "_inbox_sse_notify_cobrowser_shared_tabs_changed": changed,
    }
    exec(compile(ast.Module(body=[handler], type_ignores=[]), "server.py", "exec"), namespace)

    async def navigate():
        reply = await namespace["cobrowser_shared_tab_navigate"]({
            "shared_tab_id": neutral["shared_tab_id"], "generation": neutral["generation"],
            "base_revision": neutral["canonical_revision"], "url": "https://synthetic.example/landing",
            "source": "explicit", "device_id": "synthetic-mac",
        }, U)
        # Let create_task fanout run exactly once in this isolated event loop.
        await asyncio.sleep(0)
        return reply

    reply = asyncio.run(navigate())
    assert reply["ok"]
    tab = S.list_shared_tabs(redis, U, "neutral-conv")[0]
    assert tab["shared_tab_id"] == neutral["shared_tab_id"]
    assert tab["canonical_revision"] == neutral["canonical_revision"] + 1
    assert [row["device_id"] for row in tab["instances"]] == ["synthetic-mac"]
    assert changes == [(U, "neutral-conv")]
    assert len(pushes) == 1 and pushes[0][0][1] == "synthetic-mac"
    assert pushes[0][1] == {"activate": False}
