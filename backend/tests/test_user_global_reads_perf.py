"""Isolated differential parity, read-only guarantee, fallback, chunking, and Redis command-count tests for user_global."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import redis

from agent.skill_system import user_global


class _ReadOnlyCountingFakeRedis:
    """Fake Redis that counts get/mget and forbids any implicit write calls."""

    def __init__(
        self,
        *,
        fail_mget: bool = False,
        bad_mget_len: bool = False,
        mget_returns_none: bool = False,
        fail_get_keys: Optional[set[str]] = None,
    ) -> None:
        self.fail_mget = fail_mget
        self.bad_mget_len = bad_mget_len
        self.mget_returns_none = mget_returns_none
        self.fail_get_keys = set(fail_get_keys or ())
        self.kv: Dict[str, bytes] = {}
        self.counts: Dict[str, int] = {"get": 0, "mget": 0}

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        if key in self.fail_get_keys:
            raise RuntimeError(f"simulated get failure for {key}")
        return self.kv.get(key)

    def mget(self, keys: List[str]) -> Optional[List[Optional[bytes]]]:
        self.counts["mget"] += 1
        if self.fail_mget:
            raise RuntimeError("simulated mget failure")
        if self.mget_returns_none:
            return None
        res = [self.kv.get(k) for k in keys]
        if self.bad_mget_len and res:
            return res[:-1]
        return res

    def set(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list_global_skills must never perform implicit Redis writes (set)")

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list_global_skills must never perform implicit Redis writes (delete)")

    def srem(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("list_global_skills must never perform implicit Redis writes (srem)")


class _GetOnlyFakeRedis:
    def __init__(self, kv: Dict[str, bytes], *, fail_get_keys: Optional[set[str]] = None) -> None:
        self.kv = dict(kv)
        self.fail_get_keys = set(fail_get_keys or ())
        self.get_calls = 0

    def get(self, key: str) -> Optional[bytes]:
        self.get_calls += 1
        if key in self.fail_get_keys:
            raise RuntimeError(f"simulated get failure for {key}")
        return self.kv.get(key)


def _legacy_list_global_skills(r: Any, user_id: str) -> List[Dict[str, Any]]:
    """Exact pre-optimization per-key list_global_skills reference."""
    idx_key = user_global._index_key(user_id)
    try:
        idx_raw = r.get(idx_key)
        if not idx_raw:
            return []
        slugs_any: Any = json.loads(idx_raw)
        if not isinstance(slugs_any, list):
            return []
        out: List[Dict[str, Any]] = []
        for slug in slugs_any:
            rec = user_global.read_global_skill(r, user_id, slug)
            if rec:
                out.append(
                    {
                        "slug": slug,
                        "description": rec.get("description", ""),
                        "is_pure_prompt": rec.get("is_pure_prompt", True),
                        "purity_confidence": rec.get("purity_confidence", "high"),
                        "installed_at": rec.get("installed_at", ""),
                        "source": rec.get("source", {}),
                    }
                )
        return out
    except Exception:
        return []


def _seed_user_fixture(user_id: str = "u-nightly") -> Dict[str, bytes]:
    index: List[Any] = [
        "alpha-skill",
        "../evil-traversal",
        "",
        None,
        ["unhashable-list"],
        {"unhashable": "dict"},
        "missing-record",
        "corrupt-json",
        "empty-dict",
        "json-null",
        "json-empty-list",
        "beta-defaults",
        123,
        "123",
        "alpha-skill",  # duplicate slug in index
    ]
    kv: Dict[str, bytes] = {
        f"global_skill_index:{user_id}": json.dumps(index).encode("utf-8"),
        f"global_skill:{user_id}:alpha-skill": json.dumps(
            {
                "slug": "alpha-skill",
                "skill_md_body": "# Alpha\nHuge body excluded from summary",
                "description": "Alpha summary",
                "is_pure_prompt": True,
                "purity_confidence": "high",
                "installed_at": "2026-12-02T00:00:00Z",
                "source": {"registry": "flopshub", "slug": "alpha-skill"},
            }
        ).encode("utf-8"),
        f"global_skill:{user_id}:corrupt-json": b"{not-valid-json",
        f"global_skill:{user_id}:empty-dict": b"{}",
        f"global_skill:{user_id}:json-null": b"null",
        f"global_skill:{user_id}:json-empty-list": b"[]",
        f"global_skill:{user_id}:beta-defaults": json.dumps(
            {
                "slug": "beta-defaults",
                "skill_md_body": "# Beta",
            }
        ).encode("utf-8"),
        f"global_skill:{user_id}:123": json.dumps(
            {
                "slug": "123",
                "description": "Numeric slug skill",
                "is_pure_prompt": False,
                "purity_confidence": "medium",
                "installed_at": "2026-12-01T12:00:00Z",
                "source": {"registry": "local"},
            }
        ).encode("utf-8"),
        # Another user's skill must never bleed into u-nightly
        "global_skill_index:u-other": json.dumps(["other-skill"]).encode("utf-8"),
        "global_skill:u-other:other-skill": json.dumps(
            {"slug": "other-skill", "description": "Other user"}
        ).encode("utf-8"),
    }
    return kv


def test_list_global_skills_differential_parity_and_read_only():
    kv = _seed_user_fixture("u-nightly")
    legacy_out = _legacy_list_global_skills(_GetOnlyFakeRedis(kv), "u-nightly")

    fake = _ReadOnlyCountingFakeRedis()
    fake.kv.update(kv)
    actual_out = user_global.list_global_skills(fake, "u-nightly")

    assert actual_out == legacy_out
    assert [it["slug"] for it in actual_out] == ["alpha-skill", "beta-defaults", 123, "123", "alpha-skill"]
    assert all("skill_md_body" not in it for it in actual_out)
    # 1 GET for index + 1 MGET for the unique valid slugs (deduped alpha-skill and 123/"123")
    assert fake.counts == {"get": 1, "mget": 1}

    # Verify per-user isolation
    fake.counts = {"get": 0, "mget": 0}
    other_out = user_global.list_global_skills(fake, "u-other")
    assert other_out == _legacy_list_global_skills(_GetOnlyFakeRedis(kv), "u-other")
    assert [it["slug"] for it in other_out] == ["other-skill"]
    assert fake.counts == {"get": 1, "mget": 1}


def test_list_global_skills_empty_corrupt_index_and_non_dict_parity():
    # 1. Missing index -> [] with 1 GET, 0 MGET
    fake = _ReadOnlyCountingFakeRedis()
    assert user_global.list_global_skills(fake, "u-missing") == []
    assert fake.counts == {"get": 1, "mget": 0}

    # 2. Corrupt JSON index / non-list index / empty list / only-invalid slugs
    for idx_val in (b"", b"{bad-json", b'{"not": "list"}', b"[]", json.dumps(["../bad", "", None]).encode("utf-8")):
        fake = _ReadOnlyCountingFakeRedis()
        fake.kv["global_skill_index:u-edge"] = idx_val
        ref = _legacy_list_global_skills(_GetOnlyFakeRedis(fake.kv), "u-edge")
        assert user_global.list_global_skills(fake, "u-edge") == ref == []
        assert fake.counts == {"get": 1, "mget": 0}

    # 3. Truthy non-dict JSON in a record keeps exact legacy exception-handling semantics (-> [])
    non_dict_kv = {
        "global_skill_index:u-nd": json.dumps(["ok-1", "bad-list"]).encode("utf-8"),
        "global_skill:u-nd:ok-1": json.dumps({"slug": "ok-1", "description": "ok"}).encode("utf-8"),
        "global_skill:u-nd:bad-list": b'["truthy", "list"]',
    }
    fake_nd = _ReadOnlyCountingFakeRedis()
    fake_nd.kv.update(non_dict_kv)
    assert user_global.list_global_skills(fake_nd, "u-nd") == _legacy_list_global_skills(
        _GetOnlyFakeRedis(non_dict_kv), "u-nd"
    ) == []

    # 4. Index GET raises -> []
    err_fake = _ReadOnlyCountingFakeRedis(fail_get_keys={"global_skill_index:u-err"})
    assert user_global.list_global_skills(err_fake, "u-err") == []


def test_list_global_skills_fallbacks_and_chunked_mget():
    kv = _seed_user_fixture("u-nightly")
    ref = _legacy_list_global_skills(_GetOnlyFakeRedis(kv), "u-nightly")

    # 1. Get-only Redis without mget attribute
    get_only = _GetOnlyFakeRedis(kv)
    assert user_global.list_global_skills(get_only, "u-nightly") == ref
    assert get_only.get_calls > 1

    # 2. mget raises -> falls back per-chunk to read_global_skill (even with 1 bad key in get!)
    failing_mget = _ReadOnlyCountingFakeRedis(
        fail_mget=True,
        fail_get_keys={"global_skill:u-nightly:beta-defaults"},
    )
    failing_mget.kv.update(kv)
    ref_with_key_err = _legacy_list_global_skills(
        _GetOnlyFakeRedis(kv, fail_get_keys={"global_skill:u-nightly:beta-defaults"}),
        "u-nightly",
    )
    assert user_global.list_global_skills(failing_mget, "u-nightly") == ref_with_key_err
    assert [it["slug"] for it in ref_with_key_err] == ["alpha-skill", 123, "123", "alpha-skill"]
    assert failing_mget.counts["mget"] == 1
    assert failing_mget.counts["get"] > 1

    # 3. mget returns None or wrong length -> falls back cleanly
    for kwargs in ({"mget_returns_none": True}, {"bad_mget_len": True}):
        f = _ReadOnlyCountingFakeRedis(**kwargs)
        f.kv.update(kv)
        assert user_global.list_global_skills(f, "u-nightly") == ref
        assert f.counts["mget"] == 1
        assert f.counts["get"] > 1

    # 4. Chunking: 620 unique skills -> 1 GET + 2 MGET (chunk size 500)
    big = _ReadOnlyCountingFakeRedis()
    slugs = [f"skill-{i:04d}" for i in range(620)]
    big.kv["global_skill_index:u-big"] = json.dumps(slugs).encode("utf-8")
    for i, s in enumerate(slugs):
        big.kv[f"global_skill:u-big:{s}"] = json.dumps(
            {"slug": s, "description": f"desc-{i}", "skill_md_body": f"body-{i}"}
        ).encode("utf-8")
    res_big = user_global.list_global_skills(big, "u-big")
    assert len(res_big) == 620
    assert res_big[0]["slug"] == "skill-0000"
    assert res_big[-1]["slug"] == "skill-0619"
    assert res_big == _legacy_list_global_skills(_GetOnlyFakeRedis(big.kv), "u-big")
    assert big.counts == {"get": 1, "mget": 2}


def test_list_global_skills_real_isolated_redis_and_wrongtype():
    client = redis.Redis(host="localhost", port=6379, db=7)
    user_id = "u-isolated-r32"
    kv = _seed_user_fixture(user_id)
    wrongtype_key = f"global_skill:{user_id}:wrongtype-hash"
    # Add wrongtype slug into index
    idx_list = json.loads(kv[f"global_skill_index:{user_id}"].decode("utf-8"))
    idx_list.append("wrongtype-hash")
    kv[f"global_skill_index:{user_id}"] = json.dumps(idx_list).encode("utf-8")
    all_keys = list(kv.keys()) + [wrongtype_key]
    try:
        client.delete(*all_keys)
        for k, v in kv.items():
            client.set(k, v)
        client.hset(wrongtype_key, "k", "v")

        legacy_out = _legacy_list_global_skills(client, user_id)

        info0 = client.info("commandstats")
        actual_out = user_global.list_global_skills(client, user_id)
        info1 = client.info("commandstats")

        assert actual_out == legacy_out
        assert [it["slug"] for it in actual_out] == ["alpha-skill", "beta-defaults", 123, "123", "alpha-skill"]
        assert info1.get("cmdstat_get", {}).get("calls", 0) - info0.get("cmdstat_get", {}).get("calls", 0) == 1
        assert info1.get("cmdstat_mget", {}).get("calls", 0) - info0.get("cmdstat_mget", {}).get("calls", 0) == 1
        # Zero writes during read
        assert info1.get("cmdstat_set", {}).get("calls", 0) == info0.get("cmdstat_set", {}).get("calls", 0)
        assert info1.get("cmdstat_del", {}).get("calls", 0) == info0.get("cmdstat_del", {}).get("calls", 0)
    finally:
        client.delete(*all_keys)
        client.close()
