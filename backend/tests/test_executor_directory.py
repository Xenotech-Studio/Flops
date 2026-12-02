"""执行端目录单测 —— 归属校验只许有一个版本。

device_id 从 URL 路径里来，是纯用户输入。少查一次归属，一个用户就能对另一个用户的
机器改名、列任务、下发指令。所以这里的测试主线是**越权取不到**，其次才是排序体验。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from agent.tools.executor_directory import (  # noqa: E402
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


def test_redis_failure_denies_rather_than_raises():
    """Redis 挂了不该把 500 抛到端点 —— 拿不到就是拿不到，调用方一律 404。"""
    assert load(FakeRedis(explode=True), "u1", "d1") is None
    assert list_owned_devices(FakeRedis(explode=True), "u1", ONLINE) == []
    print("test_redis_failure_denies_rather_than_raises OK")


# ── 列表与排序 ───────────────────────────────────────────────────────────────


# ── 改名校验 ─────────────────────────────────────────────────────────────────


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]

if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} EXECUTOR-DIRECTORY TESTS PASSED")
