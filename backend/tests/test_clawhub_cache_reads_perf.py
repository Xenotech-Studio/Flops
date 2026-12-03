"""Isolated differential parity, read-only, fallback, chunking, and command-count tests for ClawHub read-only cache paths."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import redis

from agent.skill_system.clawhub import hot_cache, skill_detail_cache as sdc


class _ReadOnlyCountingFakeRedis:
    """Fake Redis that tracks read commands and forbids any implicit write."""

    def __init__(
        self,
        *,
        fail_mget: bool = False,
        bad_mget_len: bool = False,
        fail_hmget: bool = False,
        bad_hmget_len: bool = False,
        fail_smembers: bool = False,
    ) -> None:
        self.fail_mget = fail_mget
        self.bad_mget_len = bad_mget_len
        self.fail_hmget = fail_hmget
        self.bad_hmget_len = bad_hmget_len
        self.fail_smembers = fail_smembers
        self.kv: Dict[str, bytes] = {}
        self.sets: Dict[str, List[bytes]] = {}
        self.hashes: Dict[str, Dict[str, bytes]] = {}
        self.counts: Dict[str, int] = {"get": 0, "mget": 0, "hget": 0, "hmget": 0, "smembers": 0, "exists": 0}

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        return self.kv.get(key)

    def mget(self, keys: List[str]) -> Optional[List[Optional[bytes]]]:
        self.counts["mget"] += 1
        if self.fail_mget:
            raise RuntimeError("simulated mget error")
        res = [self.kv.get(k) for k in keys]
        if self.bad_mget_len and res:
            return res[:-1]
        return res

    def hget(self, key: str, field: str) -> Optional[bytes]:
        self.counts["hget"] += 1
        return self.hashes.get(key, {}).get(field)

    def hmget(self, key: str, fields: List[str]) -> Optional[List[Optional[bytes]]]:
        self.counts["hmget"] += 1
        if self.fail_hmget:
            raise RuntimeError("simulated hmget error")
        h = self.hashes.get(key, {})
        res = [h.get(f) for f in fields]
        if self.bad_hmget_len and res:
            return res[:-1]
        return res

    def smembers(self, key: str) -> List[bytes]:
        self.counts["smembers"] += 1
        if self.fail_smembers:
            raise RuntimeError("simulated smembers error")
        return list(self.sets.get(key, []))

    def exists(self, key: str) -> int:
        self.counts["exists"] += 1
        return 1 if key in self.kv else 0

    def set(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read-only cache path must not call set")

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read-only cache path must not call delete")

    def sadd(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read-only cache path must not call sadd")

    def hincrby(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read-only cache path must not call hincrby")


class _BasicOnlyFakeRedis:
    """Fake Redis supporting only single-key get/hget/smembers/exists (no mget/hmget)."""

    def __init__(self, kv: Dict[str, bytes], sets: Dict[str, List[bytes]], hashes: Dict[str, Dict[str, bytes]]) -> None:
        self.kv = dict(kv)
        self.sets = {k: list(v) for k, v in sets.items()}
        self.hashes = {k: dict(v) for k, v in hashes.items()}
        self.counts: Dict[str, int] = {"get": 0, "hget": 0, "smembers": 0, "exists": 0}

    def get(self, key: str) -> Optional[bytes]:
        self.counts["get"] += 1
        return self.kv.get(key)

    def hget(self, key: str, field: str) -> Optional[bytes]:
        self.counts["hget"] += 1
        return self.hashes.get(key, {}).get(field)

    def smembers(self, key: str) -> List[bytes]:
        self.counts["smembers"] += 1
        return list(self.sets.get(key, []))

    def exists(self, key: str) -> int:
        self.counts["exists"] += 1
        return 1 if key in self.kv else 0


def _load_entry_meta(
    redis_client: Any,
    *,
    site_key: str,
    auth: str,
    slug: str,
    slot: str,
) -> Optional[Tuple[float, bool]]:
    """Returns (age_days, success_payload) or None if missing."""
    info = sdc._decode_entry_info(redis_client.get(sdc._data_key(site_key, auth, slug, slot)))
    if info is None:
        return None
    return info[0], info[1]


def _legacy_select_scheduled_refresh_members(
    redis_client: Any,
    *,
    site_key: str,
    max_age_days: float = sdc.MAX_AGE_DAYS,
    top_frac: float = sdc.TOP_FRAC,
    max_refresh: int = sdc.SCHEDULE_MAX_REFRESH,
) -> List[str]:
    if not redis_client:
        return []
    members = sdc.list_index_members(redis_client, site_key=site_key)
    if not members:
        return []
    rows: List[Dict[str, Any]] = []
    for m in members:
        parsed = sdc.parse_index_member(m)
        if not parsed:
            continue
        auth, slug, slot, _iv, _vl = parsed
        meta = _load_entry_meta(redis_client, site_key=site_key, auth=auth, slug=slug, slot=slot)
        if meta is None:
            continue
        age_days, ok = meta
        if not ok:
            continue
        hits = sdc.read_hit_count(redis_client, site_key=site_key, slug=slug)
        rows.append({"member": m, "age_days": age_days, "hits": hits})
    n = len(rows)
    if n == 0:
        return []
    rows.sort(key=lambda r: (-int(r["hits"]), -float(r["age_days"]), str(r["member"])))
    top_k = max(1, int(math.ceil(n * max(0.01, min(1.0, top_frac)))))
    top_members = {r["member"] for r in rows[:top_k]}
    need: List[str] = []
    for r in rows:
        if r["age_days"] >= max_age_days or r["member"] in top_members:
            need.append(str(r["member"]))
    need.sort(key=lambda mem: next((float(x["age_days"]) for x in rows if x["member"] == mem), 0), reverse=True)
    seen: Set[str] = set()
    ordered: List[str] = []
    for m in need:
        if m not in seen:
            seen.add(m)
            ordered.append(m)
    return ordered[: max(1, max_refresh)]


def _legacy_admin_summary_payload(redis_client: Any, *, site: Optional[str] = None, sample_limit: int = 40) -> Dict[str, Any]:
    site_resolved = (site or "").strip() or "https://clawhub.ai"
    site_key = sdc.normalize_site_key(site_resolved)
    members = sdc.list_index_members(redis_client, site_key=site_key) if redis_client else []
    rows: List[Dict[str, Any]] = []
    for m in members:
        parsed = sdc.parse_index_member(m)
        if not parsed:
            continue
        auth, slug, slot, iv, vl = parsed
        meta = _load_entry_meta(redis_client, site_key=site_key, auth=auth, slug=slug, slot=slot) if redis_client else None
        if meta is None:
            continue
        age_days, ok = meta
        hits = sdc.read_hit_count(redis_client, site_key=site_key, slug=slug) if redis_client else 0
        raw = sdc._redis_decode(redis_client.get(sdc._data_key(site_key, auth, slug, slot))) if redis_client else None
        refreshed_iso = ""
        if raw:
            try:
                env_any: Any = json.loads(raw)
                if isinstance(env_any, dict):
                    refreshed_iso = str(env_any.get("refreshed_at_iso") or "")
            except Exception:
                pass
        rows.append(
            {
                "index_member": m,
                "auth": auth,
                "slug": slug,
                "slot": slot,
                "include_versions": iv,
                "versions_limit": vl,
                "hits": hits,
                "age_days": round(age_days, 3),
                "ok": ok,
                "refreshed_at_iso": refreshed_iso,
            }
        )
    rows.sort(key=lambda r: (-int(r["hits"]), str(r["slug"]), str(r["slot"])))
    return {
        "site": site_resolved,
        "site_key": site_key,
        "max_age_days": sdc.MAX_AGE_DAYS,
        "top_frac": sdc.TOP_FRAC,
        "schedule_max_refresh": sdc.SCHEDULE_MAX_REFRESH,
        "total_cached_entries": len(rows),
        "sample": rows[: max(1, min(200, sample_limit))],
    }


def _seed_detail_fixture(site: str = "https://clawhub.ai"):
    site_key = sdc.normalize_site_key(site)
    now = datetime.now(timezone.utc)
    # Offset by half an hour so round(age_days, 3) is far from rounding boundaries
    def iso_days_ago(days: float) -> str:
        return (now - timedelta(days=days, minutes=17)).isoformat()

    members = [
        "a|alpha|m",
        "a|alpha|v:25",
        "h|beta|m",
        "a|stale-old|m",
        "a|failed-payload|m",
        "a|missing-key|m",
        "a|corrupt-json|m",
        "a|non-dict|m",
        "malformed-member",
        "a|bad-slot|v:notnum",
        "a|fresh-low|m",
        "a|neg-hit|m",
        "a|bad-hit|m",
    ]
    kv: Dict[str, bytes] = {
        sdc._data_key(site_key, "a", "alpha", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(2), "payload": {"success": True, "slug": "alpha"}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "a", "alpha", "v:25"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(1), "payload": {"success": True, "slug": "alpha", "versions": []}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "h", "beta", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(3), "payload": {"success": True, "slug": "beta"}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "a", "stale-old", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(10), "payload": {"success": True, "slug": "stale-old"}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "a", "failed-payload", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(12), "payload": {"success": False}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "a", "corrupt-json", "m"): b"{bad-json",
        sdc._data_key(site_key, "a", "non-dict", "m"): b'["not", "dict"]',
        sdc._data_key(site_key, "a", "fresh-low", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(0.5), "payload": {"success": True}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "a", "neg-hit", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(4), "payload": {"success": True}}
        ).encode("utf-8"),
        sdc._data_key(site_key, "a", "bad-hit", "m"): json.dumps(
            {"refreshed_at_iso": iso_days_ago(5), "payload": {"success": True}}
        ).encode("utf-8"),
    }
    sets = {sdc._index_key(site_key): [m.encode("utf-8") for m in members]}
    hashes = {
        sdc._hits_key(site_key): {
            "alpha": b"50",
            "beta": b"20",
            "stale-old": b"1",
            "failed-payload": b"99",
            "fresh-low": b"2",
            "neg-hit": b"-5",
            "bad-hit": b"not-an-int",
        }
    }
    return site, site_key, kv, sets, hashes


def test_skill_detail_cache_differential_parity_and_command_counts():
    site, site_key, kv, sets, hashes = _seed_detail_fixture()

    ref_select = _legacy_select_scheduled_refresh_members(_BasicOnlyFakeRedis(kv, sets, hashes), site_key=site_key)
    ref_summary = _legacy_admin_summary_payload(_BasicOnlyFakeRedis(kv, sets, hashes), site=site, sample_limit=40)

    fake = _ReadOnlyCountingFakeRedis()
    fake.kv.update(kv)
    fake.sets.update(sets)
    fake.hashes.update(hashes)

    actual_select = sdc.select_scheduled_refresh_members(fake, site_key=site_key)
    assert actual_select == ref_select
    assert "a|stale-old|m" in actual_select
    assert "a|alpha|m" in actual_select
    assert "a|failed-payload|m" not in actual_select
    assert fake.counts == {"get": 0, "mget": 1, "hget": 0, "hmget": 1, "smembers": 1, "exists": 0}

    fake.counts = {k: 0 for k in fake.counts}
    actual_summary = sdc.admin_summary_payload(fake, site=site, sample_limit=40)
    assert actual_summary == ref_summary
    assert actual_summary["total_cached_entries"] == 8
    assert fake.counts == {"get": 0, "mget": 1, "hget": 0, "hmget": 1, "smembers": 1, "exists": 0}


def test_skill_detail_cache_fallbacks_empty_and_chunking():
    site, site_key, kv, sets, hashes = _seed_detail_fixture()
    ref_select = _legacy_select_scheduled_refresh_members(_BasicOnlyFakeRedis(kv, sets, hashes), site_key=site_key)
    ref_summary = _legacy_admin_summary_payload(_BasicOnlyFakeRedis(kv, sets, hashes), site=site)

    # 1. Basic-only client without mget/hmget
    basic = _BasicOnlyFakeRedis(kv, sets, hashes)
    assert sdc.select_scheduled_refresh_members(basic, site_key=site_key) == ref_select
    assert sdc.admin_summary_payload(_BasicOnlyFakeRedis(kv, sets, hashes), site=site) == ref_summary

    # 2. mget / hmget failure or bad length -> graceful fallback
    for kwargs in (
        {"fail_mget": True},
        {"bad_mget_len": True},
        {"fail_hmget": True},
        {"bad_hmget_len": True},
    ):
        f = _ReadOnlyCountingFakeRedis(**kwargs)
        f.kv.update(kv)
        f.sets.update(sets)
        f.hashes.update(hashes)
        assert sdc.select_scheduled_refresh_members(f, site_key=site_key) == ref_select
        assert sdc.admin_summary_payload(f, site=site) == ref_summary

    # 3. Empty / None / smembers error
    assert sdc.select_scheduled_refresh_members(None, site_key=site_key) == []
    assert sdc.admin_summary_payload(None, site=site)["total_cached_entries"] == 0
    err_fake = _ReadOnlyCountingFakeRedis(fail_smembers=True)
    assert sdc.select_scheduled_refresh_members(err_fake, site_key=site_key) == []
    assert err_fake.counts["mget"] == 0 and err_fake.counts["hmget"] == 0

    # 4. Chunking > 500 entries (620 entries -> 1 SMEMBERS + 2 MGET + 2 HMGET)
    big = _ReadOnlyCountingFakeRedis()
    now = datetime.now(timezone.utc)
    big_members: List[bytes] = []
    big_hits: Dict[str, bytes] = {}
    for i in range(620):
        slug = f"skill-{i:04d}"
        m = f"a|{slug}|m"
        big_members.append(m.encode("utf-8"))
        big.kv[sdc._data_key(site_key, "a", slug, "m")] = json.dumps(
            {
                "refreshed_at_iso": (now - timedelta(days=1 + (i % 10), minutes=13)).isoformat(),
                "payload": {"success": True, "slug": slug},
            }
        ).encode("utf-8")
        big_hits[slug] = str(i % 50).encode("utf-8")
    big.sets[sdc._index_key(site_key)] = big_members
    big.hashes[sdc._hits_key(site_key)] = big_hits

    big_select = sdc.select_scheduled_refresh_members(big, site_key=site_key)
    assert len(big_select) == 320
    assert big.counts == {"get": 0, "mget": 2, "hget": 0, "hmget": 2, "smembers": 1, "exists": 0}
    assert big_select == _legacy_select_scheduled_refresh_members(
        _BasicOnlyFakeRedis(big.kv, big.sets, big.hashes), site_key=site_key
    )
    assert len(sdc.select_scheduled_refresh_members(big, site_key=site_key, max_refresh=100)) == 100

    big.counts = {k: 0 for k in big.counts}
    big_summary = sdc.admin_summary_payload(big, site=site, sample_limit=20)
    assert big_summary["total_cached_entries"] == 620
    assert len(big_summary["sample"]) == 20
    assert big.counts == {"get": 0, "mget": 2, "hget": 0, "hmget": 2, "smembers": 1, "exists": 0}


def test_hot_cache_admin_status_payload_batch_and_fallback():
    site = "https://clawhub.ai"
    site_key = hot_cache.normalize_site_key(site)
    kv: Dict[str, bytes] = {
        hot_cache._meta_key(site_key): json.dumps({"beijing_date": "2026-12-02", "trigger": "schedule"}).encode("utf-8"),
        hot_cache._sort_key(site_key, "trending"): json.dumps(
            {
                "success": True,
                "items": [{"slug": f"top-{i}"} for i in range(15)],
                "beijing_date": "2026-12-02",
                "scraped_at_iso": "2026-12-02T01:00:00Z",
                "url": "https://clawhub.ai/skills?sort=trending",
                "error": None,
            }
        ).encode("utf-8"),
        hot_cache._sort_key(site_key, "newest"): b"{corrupt",
        hot_cache._sort_key(site_key, "downloads"): b'["not-dict"]',
        hot_cache._lock_key(site_key): b"schedule:abc",
    }

    basic = _BasicOnlyFakeRedis(kv, {}, {})
    expected = hot_cache.admin_status_payload(basic, site=site)
    assert basic.counts["get"] == 1 + len(hot_cache.CANONICAL_SORTS)
    assert basic.counts["exists"] == 1

    fake = _ReadOnlyCountingFakeRedis()
    fake.kv.update(kv)
    actual = hot_cache.admin_status_payload(fake, site=site)
    assert actual == expected
    assert actual["crawl_in_progress"] is True
    assert actual["sorts"][0]["cached"] is True
    assert len(actual["sorts"][0]["preview_slugs"]) == 12
    assert actual["sorts"][1] == {"sort": "newest", "cached": False}
    assert actual["sorts"][2] == {"sort": "downloads", "cached": False}
    # 1 MGET (meta + 6 sorts) + 1 EXISTS (lock)
    assert fake.counts == {"get": 0, "mget": 1, "hget": 0, "hmget": 0, "smembers": 0, "exists": 1}

    # Fallback when mget fails or returns wrong length
    for kwargs in ({"fail_mget": True}, {"bad_mget_len": True}):
        f = _ReadOnlyCountingFakeRedis(**kwargs)
        f.kv.update(kv)
        assert hot_cache.admin_status_payload(f, site=site) == expected

    # None client
    none_res = hot_cache.admin_status_payload(None, site=site)
    assert none_res["meta"] is None
    assert none_res["crawl_in_progress"] is False
    assert all(not s["cached"] for s in none_res["sorts"])


def test_clawhub_caches_real_isolated_redis_command_counts():
    client = redis.Redis(host="localhost", port=6379, db=7)
    site = "https://clawhub-r33.example.test"
    site_key = sdc.normalize_site_key(site)
    _, _, kv, sets, hashes = _seed_detail_fixture(site)
    hot_keys = [hot_cache._meta_key(site_key), hot_cache._sort_key(site_key, "trending")]
    all_keys = list(kv.keys()) + list(sets.keys()) + list(hashes.keys()) + hot_keys
    try:
        client.delete(*all_keys)
        for k, v in kv.items():
            client.set(k, v)
        for k, members in sets.items():
            client.sadd(k, *members)
        for k, mapping in hashes.items():
            client.hset(k, mapping=mapping)
        client.set(hot_cache._meta_key(site_key), json.dumps({"beijing_date": "2026-12-02"}))
        client.set(
            hot_cache._sort_key(site_key, "trending"),
            json.dumps({"success": True, "items": [{"slug": "s1"}], "beijing_date": "2026-12-02"}),
        )

        # Verify skill_detail_cache.admin_summary_payload: 1 SMEMBERS + 1 MGET + 1 HMGET, 0 GET/HGET/writes
        i0 = client.info("commandstats")
        summary = sdc.admin_summary_payload(client, site=site)
        i1 = client.info("commandstats")
        assert summary["total_cached_entries"] == 8
        assert i1.get("cmdstat_smembers", {}).get("calls", 0) - i0.get("cmdstat_smembers", {}).get("calls", 0) == 1
        assert i1.get("cmdstat_mget", {}).get("calls", 0) - i0.get("cmdstat_mget", {}).get("calls", 0) == 1
        assert i1.get("cmdstat_hmget", {}).get("calls", 0) - i0.get("cmdstat_hmget", {}).get("calls", 0) == 1
        assert i1.get("cmdstat_get", {}).get("calls", 0) == i0.get("cmdstat_get", {}).get("calls", 0)
        assert i1.get("cmdstat_hget", {}).get("calls", 0) == i0.get("cmdstat_hget", {}).get("calls", 0)
        assert i1.get("cmdstat_set", {}).get("calls", 0) == i0.get("cmdstat_set", {}).get("calls", 0)

        # Verify hot_cache.admin_status_payload: 1 MGET + 1 EXISTS, 0 GET/writes
        h0 = client.info("commandstats")
        status = hot_cache.admin_status_payload(client, site=site)
        h1 = client.info("commandstats")
        assert status["sorts"][0]["cached"] is True
        assert h1.get("cmdstat_mget", {}).get("calls", 0) - h0.get("cmdstat_mget", {}).get("calls", 0) == 1
        assert h1.get("cmdstat_exists", {}).get("calls", 0) - h0.get("cmdstat_exists", {}).get("calls", 0) == 1
        assert h1.get("cmdstat_get", {}).get("calls", 0) == h0.get("cmdstat_get", {}).get("calls", 0)
        assert h1.get("cmdstat_set", {}).get("calls", 0) == h0.get("cmdstat_set", {}).get("calls", 0)
    finally:
        client.delete(*all_keys)
        client.close()
