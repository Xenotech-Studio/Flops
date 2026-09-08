"""执行端目录单测 —— 归属校验只许有一个版本。

device_id 从 URL 路径里来，是纯用户输入。少查一次归属，一个用户就能对另一个用户的
机器改名、列任务、下发指令。所以这里的测试主线是**越权取不到**，其次才是排序体验。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tool_system.executor_directory import (  # noqa: E402
    device_display_name as display,
    device_key,
    devices_set_key,
    list_owned_devices,
    load_owned_device as load,
    sort_devices,
    validate_device_name as valid_name,
)


class FakeRedis:
    """够用的假 Redis：一个 set + 一堆 string。"""

    def __init__(self, sets=None, strings=None, explode=False):
        self.sets = sets or {}
        self.strings = strings or {}
        self.explode = explode

    def sismember(self, key, member):
        if self.explode:
            raise RuntimeError("redis down")
        return member in self.sets.get(key, set())

    def smembers(self, key):
        if self.explode:
            raise RuntimeError("redis down")
        return set(self.sets.get(key, set()))

    def get(self, key):
        if self.explode:
            raise RuntimeError("redis down")
        return self.strings.get(key)


def make(user="u1", devices=("d1",), payloads=None):
    payloads = payloads or {d: {"device_name": f"name-{d}"} for d in devices}
    return FakeRedis(
        sets={devices_set_key(user): set(devices)},
        strings={device_key(user, d): json.dumps(p) for d, p in payloads.items()},
    )


ONLINE = lambda p: {"online": bool(p.get("_on"))}  # noqa: E731


# ── 归属 ─────────────────────────────────────────────────────────────────────

def test_owned_device_loads():
    assert load(make(), "u1", "d1")["device_name"] == "name-d1"
    print("test_owned_device_loads OK")


def test_other_users_device_is_invisible():
    """核心：device_id 猜对了也没用 —— 不在你的集合里就是不存在。"""
    r = make(user="victim", devices=("d1",))
    assert load(r, "attacker", "d1") is None
    print("test_other_users_device_is_invisible OK")


def test_membership_alone_is_not_enough():
    """集合里有、注册信息已过期（集合无 TTL、注册信息有）—— 视同不存在。"""
    r = FakeRedis(sets={devices_set_key("u1"): {"d1"}}, strings={})
    assert load(r, "u1", "d1") is None
    print("test_membership_alone_is_not_enough OK")


def test_corrupt_payload_is_indistinguishable_from_missing():
    """坏数据与不存在都返回 None —— 分别暴露等于告诉越权者这个 id 到底存不存在。"""
    for bad in ["{not json", "[]", '"a string"', "null", ""]:
        r = FakeRedis(sets={devices_set_key("u1"): {"d1"}},
                      strings={device_key("u1", "d1"): bad})
        assert load(r, "u1", "d1") is None, bad
    print("test_corrupt_payload_is_indistinguishable_from_missing OK")


def test_redis_failure_denies_rather_than_raises():
    """Redis 挂了不该把 500 抛到端点 —— 拿不到就是拿不到，调用方一律 404。"""
    assert load(FakeRedis(explode=True), "u1", "d1") is None
    assert list_owned_devices(FakeRedis(explode=True), "u1", ONLINE) == []
    print("test_redis_failure_denies_rather_than_raises OK")


def test_blank_identifiers_load_nothing():
    r = make()
    for uid, did in [("", "d1"), ("u1", ""), ("", "")]:
        assert load(r, uid, did) is None
    assert load(None, "u1", "d1") is None
    print("test_blank_identifiers_load_nothing OK")


def test_key_namespacing_includes_user():
    """key 里带 user_id —— 这是越权取不到的物理原因，不是靠上面那层判断。"""
    assert device_key("a", "d") != device_key("b", "d")
    assert "a" in devices_set_key("a")
    print("test_key_namespacing_includes_user OK")


# ── 列表与排序 ───────────────────────────────────────────────────────────────

def test_listing_merges_online_state():
    r = make(payloads={"d1": {"device_name": "x", "_on": True}})
    got = list_owned_devices(r, "u1", ONLINE)
    assert len(got) == 1 and got[0]["online"] is True and got[0]["device_name"] == "x"
    print("test_listing_merges_online_state OK")


def test_listing_skips_expired_entries_instead_of_failing():
    """集合与注册信息本就会漂移（一个有 TTL 一个没有）—— 是正常态，不是错误。"""
    r = FakeRedis(
        sets={devices_set_key("u1"): {"d1", "gone"}},
        strings={device_key("u1", "d1"): json.dumps({"device_name": "x"})},
    )
    assert [d["device_name"] for d in list_owned_devices(r, "u1", ONLINE)] == ["x"]
    print("test_listing_skips_expired_entries_instead_of_failing OK")


def test_online_devices_sort_first():
    got = sort_devices([
        {"id": "off-recent", "online": False, "last_heartbeat_at": "2026-07-22"},
        {"id": "on-old", "online": True, "last_heartbeat_at": "2020-01-01"},
    ])
    assert [d["id"] for d in got] == ["on-old", "off-recent"], "在线永远排在离线前面"
    print("test_online_devices_sort_first OK")


def test_recent_first_within_a_group():
    got = sort_devices([
        {"id": "old", "online": True, "last_heartbeat_at": "2020-01-01"},
        {"id": "new", "online": True, "last_heartbeat_at": "2026-07-22"},
    ])
    assert [d["id"] for d in got] == ["new", "old"]
    print("test_recent_first_within_a_group OK")


def test_devices_without_heartbeat_fall_back_to_updated_at():
    """刚注册 / 老版本 core 没心跳字段 —— 不能因为空串被挤到最末尾像消失了。"""
    got = sort_devices([
        {"id": "no-hb-recent", "online": True, "updated_at": "2026-07-22"},
        {"id": "hb-old", "online": True, "last_heartbeat_at": "2020-01-01"},
    ])
    assert got[0]["id"] == "no-hb-recent"
    print("test_devices_without_heartbeat_fall_back_to_updated_at OK")


def test_sorting_tolerates_missing_timestamps():
    sort_devices([{"online": True}, {"online": False}, {}])       # 不该抛
    print("test_sorting_tolerates_missing_timestamps OK")


# ── 改名校验 ─────────────────────────────────────────────────────────────────

def test_device_name_is_trimmed():
    assert valid_name("  MacBook  ") == "MacBook"
    print("test_device_name_is_trimmed OK")


def test_blank_name_refused():
    for bad in ["", "   ", None, "\t\n"]:
        try:
            valid_name(bad)
            assert False, f"应当拒绝 {bad!r}"
        except ValueError:
            pass
    print("test_blank_name_refused OK")


def test_overlong_name_refused_with_the_limit_in_the_message():
    try:
        valid_name("x" * 129)
        assert False
    except ValueError as e:
        assert "128" in str(e), "错误消息要告诉用户上限是多少"
    assert valid_name("x" * 128)
    print("test_overlong_name_refused_with_the_limit_in_the_message OK")


def test_display_name_never_blank():
    """界面上不能出现一台没有名字的机器。"""
    assert display({"device_name": "  "}, "d1") == "d1"
    assert display({}, "d1") == "d1"
    assert display({"device_name": "Mac"}, "d1") == "Mac"
    print("test_display_name_never_blank OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-DIRECTORY TESTS PASSED")
