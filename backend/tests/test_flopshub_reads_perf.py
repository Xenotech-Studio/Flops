"""Isolated differential parity, fallback, chunking, and Redis command-count tests for FlopsHub read paths."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import redis

from agent.skill_system import flopshub


class _CountingFakeRedis:
    def __init__(self, *, fail_mget: bool = False) -> None:
        self.fail_mget = fail_mget
        self.kv: Dict[str, bytes] = {}
        self.counts: Dict[str, int] = {"get": 0, "mget": 0}

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        return self.kv.get(key)

    def mget(self, keys: List[str]) -> List[Optional[bytes]]:
        self.counts["mget"] += 1
        if self.fail_mget:
            raise RuntimeError("simulated mget failure")
        return [self.kv.get(k) for k in keys]


class _GetOnlyFakeRedis:
    def __init__(self, kv: Dict[str, bytes]) -> None:
        self.kv = dict(kv)
        self.get_calls = 0

    def get(self, key: str) -> Optional[bytes]:
        self.get_calls += 1
        return self.kv.get(key)


def _legacy_list_skills(r: Any, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
    """Reference pre-optimization per-key list_skills."""
    idx_raw = r.get(flopshub._INDEX_KEY)
    slugs = json.loads(idx_raw) if idx_raw else []
    if not isinstance(slugs, list):
        slugs = []
    total = len(slugs)
    page = slugs[offset : offset + limit]
    items: List[Dict[str, Any]] = []
    for slug in page:
        meta = flopshub.get_skill_meta(r, slug)
        if meta and isinstance(meta, dict):
            items.append(
                {
                    "slug": slug,
                    "name": meta.get("name", slug),
                    "description": meta.get("description", ""),
                    "version": meta.get("version", ""),
                    "is_pure_prompt": meta.get("is_pure_prompt", False),
                    "purity_confidence": meta.get("purity_confidence", ""),
                    "tags": meta.get("tags", []),
                    "published_at": meta.get("published_at", ""),
                    "has_skill_md": meta.get("has_skill_md", False),
                }
            )
    return {"success": True, "total": total, "items": items}


def _seed_fixture() -> Dict[str, bytes]:
    index = [
        "alpha-report",
        "../invalid-traversal",
        "missing-meta",
        "corrupt-json",
        "empty-dict",
        "non-dict-json",
        "beta-helper",
        "gamma-report",
        "delta-tag",
        "alpha-report",  # duplicate slug in index
    ]
    kv: Dict[str, bytes] = {
        "flopshub:index": json.dumps(index).encode("utf-8"),
        "flopshub:skill:alpha-report": json.dumps(
            {
                "slug": "alpha-report",
                "name": "Alpha Report",
                "description": "Generates weekly reports",
                "version": "1.2.0",
                "is_pure_prompt": True,
                "purity_confidence": "high",
                "tags": ["reporting", "weekly"],
                "published_at": "2026-12-02T00:00:00Z",
                "has_skill_md": True,
            }
        ).encode("utf-8"),
        "flopshub:skill:corrupt-json": b"{not-json",
        "flopshub:skill:empty-dict": b"{}",
        "flopshub:skill:non-dict-json": b'["not", "a", "dict"]',
        "flopshub:skill:beta-helper": json.dumps(
            {
                "slug": "beta-helper",
                "name": "Beta Helper",
                "description": "Utility helper",
                "version": "0.9.0",
                "is_pure_prompt": False,
                "purity_confidence": "medium",
                "tags": ["utils"],
                "published_at": "2026-12-01T00:00:00Z",
                "has_skill_md": False,
            }
        ).encode("utf-8"),
        "flopshub:skill:gamma-report": json.dumps(
            {
                "slug": "gamma-report",
                "name": "Gamma Summary",
                "description": "Daily Report digest",
                "version": "2.0.0",
                "is_pure_prompt": True,
                "purity_confidence": "high",
                "tags": ["digest"],
                "published_at": "2026-11-30T00:00:00Z",
                "has_skill_md": True,
            }
        ).encode("utf-8"),
        "flopshub:skill:delta-tag": json.dumps(
            {
                "slug": "delta-tag",
                "name": "Delta",
                "description": "No keyword here",
                "version": "1.0.0",
                "is_pure_prompt": False,
                "purity_confidence": "low",
                "tags": ["REPORT"],
                "published_at": "2026-11-29T00:00:00Z",
                "has_skill_md": False,
            }
        ).encode("utf-8"),
    }
    return kv


def test_flopshub_list_and_search_batch_parity_and_truncation():
    kv = _seed_fixture()
    fake = _CountingFakeRedis()
    fake.kv.update(kv)

    # Full page parity against legacy per-key implementation
    ref_full = _legacy_list_skills(_GetOnlyFakeRedis(kv), limit=50, offset=0)
    actual_full = flopshub.list_skills(fake, limit=50, offset=0)
    assert actual_full == ref_full
    assert actual_full["total"] == 10
    assert [it["slug"] for it in actual_full["items"]] == [
        "alpha-report",
        "beta-helper",
        "gamma-report",
        "delta-tag",
        "alpha-report",
    ]
    assert fake.counts == {"get": 1, "mget": 1}

    # Paginated slice parity
    fake.counts = {"get": 0, "mget": 0}
    ref_page = _legacy_list_skills(_GetOnlyFakeRedis(kv), limit=4, offset=5)
    actual_page = flopshub.list_skills(fake, limit=4, offset=5)
    assert actual_page == ref_page
    assert fake.counts == {"get": 1, "mget": 1}

    # Search keyword matching + case-insensitivity + limit truncation
    fake.counts = {"get": 0, "mget": 0}
    search_res = flopshub.search_skills(fake, "Report", limit=2)
    assert search_res["success"] is True
    assert search_res["registry"] == "flopshub"
    assert [it["slug"] for it in search_res["results"]] == ["alpha-report", "gamma-report"]
    assert fake.counts == {"get": 1, "mget": 1}

    # Empty query returns error with 0 Redis calls
    fake.counts = {"get": 0, "mget": 0}
    empty_res = flopshub.search_skills(fake, "   ", limit=10)
    assert empty_res == {"success": False, "error": "query is required"}
    assert fake.counts == {"get": 0, "mget": 0}


def test_flopshub_fallbacks_and_chunked_mget():
    kv = _seed_fixture()
    ref = _legacy_list_skills(_GetOnlyFakeRedis(kv), limit=50, offset=0)

    # 1. get-only fake without mget
    get_only = _GetOnlyFakeRedis(kv)
    assert flopshub.list_skills(get_only, limit=50, offset=0) == ref
    assert get_only.get_calls > 1

    # 2. mget raises -> gracefully falls back to per-slug get_skill_meta
    failing = _CountingFakeRedis(fail_mget=True)
    failing.kv.update(kv)
    assert flopshub.list_skills(failing, limit=50, offset=0) == ref
    assert failing.counts["mget"] == 1
    assert failing.counts["get"] > 1

    # 3. > 500 valid slugs chunks into ceil(505 / 500) = 2 MGET calls
    big = _CountingFakeRedis()
    slugs = [f"s-{i:04d}" for i in range(505)]
    big.kv["flopshub:index"] = json.dumps(slugs).encode("utf-8")
    for s in slugs:
        big.kv[f"flopshub:skill:{s}"] = json.dumps({"slug": s, "name": s}).encode("utf-8")
    res_big = flopshub.list_skills(big, limit=600, offset=0)
    assert res_big["success"] is True
    assert res_big["total"] == 505
    assert len(res_big["items"]) == 505
    assert res_big["items"][0]["slug"] == "s-0000"
    assert res_big["items"][-1]["slug"] == "s-0504"
    assert big.counts == {"get": 1, "mget": 2}


def test_flopshub_real_isolated_redis_command_counts():
    client = redis.Redis(host="localhost", port=6379, db=7)
    kv = _seed_fixture()
    try:
        client.delete(*kv.keys())
        for k, v in kv.items():
            client.set(k, v)

        info0 = client.info("commandstats")
        listed = flopshub.list_skills(client, limit=50, offset=0)
        info1 = client.info("commandstats")
        searched = flopshub.search_skills(client, "report", limit=3)
        info2 = client.info("commandstats")

        assert listed["success"] is True
        assert len(listed["items"]) == 5
        assert searched["success"] is True
        assert [it["slug"] for it in searched["results"]] == ["alpha-report", "gamma-report", "delta-tag"]

        assert info1.get("cmdstat_get", {}).get("calls", 0) - info0.get("cmdstat_get", {}).get("calls", 0) == 1
        assert info1.get("cmdstat_mget", {}).get("calls", 0) - info0.get("cmdstat_mget", {}).get("calls", 0) == 1
        assert info2.get("cmdstat_get", {}).get("calls", 0) - info1.get("cmdstat_get", {}).get("calls", 0) == 1
        assert info2.get("cmdstat_mget", {}).get("calls", 0) - info1.get("cmdstat_mget", {}).get("calls", 0) == 1
    finally:
        client.delete(*kv.keys())
        client.close()
