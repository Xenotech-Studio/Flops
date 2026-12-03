"""Isolated differential parity, ownership isolation, fallback, chunking, and command-count tests for executor_directory.list_owned_devices."""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional

import redis

from agent.tools import executor_directory as ed


class _ReadOnlyCountingFakeRedis:
    """Fake Redis tracking read commands and forbidding any implicit writes."""

    def __init__(
        self,
        *,
        fail_mget: bool = False,
        bad_mget_len: bool = False,
        mget_returns_none: bool = False,
        fail_all: bool = False,
    ) -> None:
        self.fail_mget = fail_mget
        self.bad_mget_len = bad_mget_len
        self.mget_returns_none = mget_returns_none
        self.fail_all = fail_all
        self.sets: Dict[str, List[Any]] = {}
        self.kv: Dict[str, bytes] = {}
        self.counts: Dict[str, int] = {"smembers": 0, "sismember": 0, "get": 0, "mget": 0}

    def smembers(self, key: str) -> List[Any]:
        self.counts["smembers"] += 1
        if self.fail_all:
            raise RuntimeError("simulated redis down")
        return list(self.sets.get(key, []))

    def sismember(self, key: str, member: str) -> bool:
        self.counts["sismember"] += 1
        if self.fail_all:
            raise RuntimeError("simulated redis down")
        members = self.sets.get(key, [])
        return any((m.decode("utf-8") if isinstance(m, bytes) else str(m)) == member for m in members)

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        if self.fail_all:
            raise RuntimeError("simulated redis down")
        return self.kv.get(key)

    def mget(self, keys: List[str]) -> Optional[List[Optional[bytes]]]:
        self.counts["mget"] += 1
        if self.fail_all or self.fail_mget:
            raise RuntimeError("simulated mget error")
        if self.mget_returns_none:
            return None
        res = [self.kv.get(k) for k in keys]
        if self.bad_mget_len and res:
            return res[:-1]
        return res

    def set(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list_owned_devices must never call set")

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list_owned_devices must never call delete")

    def srem(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list_owned_devices must never call srem")


class _LegacyOnlyFakeRedis:
    """Duck-typed client without mget (matches existing test_executor_directory.FakeRedis)."""

    def __init__(self, sets: Dict[str, List[Any]], kv: Dict[str, bytes]) -> None:
        self.sets = {k: list(v) for k, v in sets.items()}
        self.kv = dict(kv)
        self.counts: Dict[str, int] = {"smembers": 0, "sismember": 0, "get": 0}

    def smembers(self, key: str) -> List[Any]:
        self.counts["smembers"] += 1
        return list(self.sets.get(key, []))

    def sismember(self, key: str, member: str) -> bool:
        self.counts["sismember"] += 1
        members = self.sets.get(key, [])
        return any((m.decode("utf-8") if isinstance(m, bytes) else str(m)) == member for m in members)

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        return self.kv.get(key)


def _legacy_list_owned_devices(
    r: Any, user_id: str, online_state: Callable[[Dict[str, Any]], Dict[str, Any]]
) -> List[Dict[str, Any]]:
    if r is None or not user_id:
        return []
    try:
        members = r.smembers(ed.devices_set_key(user_id)) or ()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw_id in members:
        device_id = raw_id.decode("utf-8") if isinstance(raw_id, bytes) else str(raw_id)
        payload = ed.load_owned_device(r, user_id, device_id)
        if payload is None:
            continue
        merged = dict(payload)
        merged.update(online_state(payload))
        out.append(merged)
    return ed.sort_devices(out)


def _online_state(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"online": bool(payload.get("_on")), "status_tag": "up" if payload.get("_on") else "down"}


def _seed_fixture(user_id: str = "u-owner"):
    members: List[Any] = [
        b"dev-online-new",
        "dev-online-old",
        b"dev-offline-hb",
        "dev-offline-upd",
        b"dev-expired",
        b"dev-corrupt-json",
        b"dev-non-dict",
        b"dev-empty-str",
        b"",
        "",
    ]
    kv: Dict[str, bytes] = {
        ed.device_key(user_id, "dev-online-new"): json.dumps(
            {"device_id": "dev-online-new", "device_name": "MacBook", "_on": True, "last_heartbeat_at": "2026-12-02T20:00:00Z"}
        ).encode("utf-8"),
        ed.device_key(user_id, "dev-online-old"): json.dumps(
            {"device_id": "dev-online-old", "device_name": "Workstation", "_on": True, "last_heartbeat_at": "2026-12-02T18:00:00Z"}
        ).encode("utf-8"),
        ed.device_key(user_id, "dev-offline-hb"): json.dumps(
            {"device_id": "dev-offline-hb", "device_name": "Lab1", "_on": False, "last_heartbeat_at": "2026-12-02T19:00:00Z"}
        ).encode("utf-8"),
        ed.device_key(user_id, "dev-offline-upd"): json.dumps(
            {"device_id": "dev-offline-upd", "device_name": "Lab2", "_on": False, "updated_at": "2026-12-01T10:00:00Z"}
        ).encode("utf-8"),
        ed.device_key(user_id, "dev-corrupt-json"): b"{bad-json",
        ed.device_key(user_id, "dev-non-dict"): b'["not", "dict"]',
        ed.device_key(user_id, "dev-empty-str"): b"",
        # Victim device must never leak to u-owner
        ed.device_key("u-other", "secret-dev"): json.dumps(
            {"device_id": "secret-dev", "device_name": "Victim", "_on": True}
        ).encode("utf-8"),
    }
    sets = {
        ed.devices_set_key(user_id): members,
        ed.devices_set_key("u-other"): [b"secret-dev"],
    }
    return sets, kv


def test_list_owned_devices_parity_isolation_and_command_counts():
    sets, kv = _seed_fixture("u-owner")
    ref = _legacy_list_owned_devices(_LegacyOnlyFakeRedis(sets, kv), "u-owner", _online_state)

    fake = _ReadOnlyCountingFakeRedis()
    fake.sets.update(sets)
    fake.kv.update(kv)

    actual = ed.list_owned_devices(fake, "u-owner", _online_state)
    assert actual == ref
    assert [d["device_id"] for d in actual] == [
        "dev-online-new",
        "dev-online-old",
        "dev-offline-hb",
        "dev-offline-upd",
    ]
    # 1 SMEMBERS + 1 MGET, zero SISMEMBER, zero GET
    assert fake.counts == {"smembers": 1, "sismember": 0, "get": 0, "mget": 1}

    # Other user isolation
    fake.counts = {k: 0 for k in fake.counts}
    other = ed.list_owned_devices(fake, "u-other", _online_state)
    assert [d["device_id"] for d in other] == ["secret-dev"]
    assert fake.counts == {"smembers": 1, "sismember": 0, "get": 0, "mget": 1}

    # load_owned_device remains untouched and still enforces sismember + get
    fake.counts = {k: 0 for k in fake.counts}
    assert ed.load_owned_device(fake, "u-owner", "secret-dev") is None
    assert fake.counts["sismember"] == 1 and fake.counts["get"] == 0 and fake.counts["mget"] == 0


def test_list_owned_devices_fallbacks_empty_and_chunking():
    sets, kv = _seed_fixture("u-owner")
    ref = _legacy_list_owned_devices(_LegacyOnlyFakeRedis(sets, kv), "u-owner", _online_state)

    # 1. Empty / None / blank user / all-empty members -> 0 MGET
    assert ed.list_owned_devices(None, "u-owner", _online_state) == []
    assert ed.list_owned_devices(_ReadOnlyCountingFakeRedis(), "", _online_state) == []
    empty_fake = _ReadOnlyCountingFakeRedis()
    assert ed.list_owned_devices(empty_fake, "u-empty", _online_state) == []
    assert empty_fake.counts == {"smembers": 1, "sismember": 0, "get": 0, "mget": 0}

    # 2. Client without mget falls back cleanly
    legacy_only = _LegacyOnlyFakeRedis(sets, kv)
    assert ed.list_owned_devices(legacy_only, "u-owner", _online_state) == ref
    assert legacy_only.counts["get"] > 0 and legacy_only.counts["sismember"] > 0

    # 3. mget fails / returns None / wrong length -> falls back per-chunk
    for kwargs in ({"fail_mget": True}, {"bad_mget_len": True}, {"mget_returns_none": True}):
        f = _ReadOnlyCountingFakeRedis(**kwargs)
        f.sets.update(sets)
        f.kv.update(kv)
        assert ed.list_owned_devices(f, "u-owner", _online_state) == ref
        assert f.counts["mget"] == 1 and f.counts["sismember"] > 0

    # 4. Complete Redis outage denies cleanly without raising
    down = _ReadOnlyCountingFakeRedis(fail_all=True)
    assert ed.list_owned_devices(down, "u-owner", _online_state) == []

    # 5. Chunking > 500 devices -> 1 SMEMBERS + 2 MGET
    big = _ReadOnlyCountingFakeRedis()
    ids = [f"dev-{i:04d}" for i in range(620)]
    big.sets[ed.devices_set_key("u-big")] = [d.encode("utf-8") for d in ids]
    for i, d in enumerate(ids):
        big.kv[ed.device_key("u-big", d)] = json.dumps(
            {
                "device_id": d,
                "device_name": f"Node {i}",
                "_on": (i % 3 == 0),
                "last_heartbeat_at": f"2026-12-02T{i % 24:02d}:{i % 60:02d}:00Z",
            }
        ).encode("utf-8")
    res_big = ed.list_owned_devices(big, "u-big", _online_state)
    assert len(res_big) == 620
    assert big.counts == {"smembers": 1, "sismember": 0, "get": 0, "mget": 2}
    assert res_big == _legacy_list_owned_devices(_LegacyOnlyFakeRedis(big.sets, big.kv), "u-big", _online_state)


def test_list_owned_devices_real_isolated_redis_and_wrongtype():
    client = redis.Redis(host="localhost", port=6379, db=7)
    user_id = "u-r39-iso"
    sets, kv = _seed_fixture(user_id)
    wrongtype_id = "dev-wrongtype-hash"
    wrongtype_key = ed.device_key(user_id, wrongtype_id)
    all_keys = [ed.devices_set_key(user_id), wrongtype_key, *kv.keys()]
    try:
        client.delete(*all_keys)
        client.sadd(ed.devices_set_key(user_id), *[m for m in sets[ed.devices_set_key(user_id)] if m], wrongtype_id)
        for k, v in kv.items():
            if k.startswith(f"local_executor:{user_id}:"):
                client.set(k, v)
        client.hset(wrongtype_key, "k", "v")

        legacy_out = _legacy_list_owned_devices(client, user_id, _online_state)

        i0 = client.info("commandstats")
        actual_out = ed.list_owned_devices(client, user_id, _online_state)
        i1 = client.info("commandstats")

        assert actual_out == legacy_out
        assert [d["device_id"] for d in actual_out] == [
            "dev-online-new",
            "dev-online-old",
            "dev-offline-hb",
            "dev-offline-upd",
        ]
        assert i1.get("cmdstat_smembers", {}).get("calls", 0) - i0.get("cmdstat_smembers", {}).get("calls", 0) == 1
        assert i1.get("cmdstat_mget", {}).get("calls", 0) - i0.get("cmdstat_mget", {}).get("calls", 0) == 1
        assert i1.get("cmdstat_sismember", {}).get("calls", 0) == i0.get("cmdstat_sismember", {}).get("calls", 0)
        assert i1.get("cmdstat_get", {}).get("calls", 0) == i0.get("cmdstat_get", {}).get("calls", 0)
        assert i1.get("cmdstat_set", {}).get("calls", 0) == i0.get("cmdstat_set", {}).get("calls", 0)
        assert i1.get("cmdstat_srem", {}).get("calls", 0) == i0.get("cmdstat_srem", {}).get("calls", 0)
    finally:
        client.delete(*all_keys)
        client.close()
