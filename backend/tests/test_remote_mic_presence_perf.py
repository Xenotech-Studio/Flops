"""Isolated Redis batching, parity, visibility, and event-loop tests for presence & remote_mic phone listing."""
from __future__ import annotations

import asyncio
import fnmatch
import importlib.util
import json
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest
import redis
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

from infra import redis_clients


def _load_modules(tmp_path: Path):
    """Import presence_system.api and asr_system.remote_mic even in clones without local config.py."""
    if "config" not in sys.modules and importlib.util.find_spec("config") is None:
        pem_path = tmp_path / "ephemeral_transport.pem"
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        cfg = types.ModuleType("config")
        cfg.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(pem_path)  # type: ignore[attr-defined]
        sys.modules["config"] = cfg
    from subsystems.asr_system import remote_mic
    from subsystems.auth_system.current_user import get_current_user_id
    from subsystems.presence_system import api as beacon

    return beacon, remote_mic, get_current_user_id


class _CountingFakeRedis:
    def __init__(
        self,
        *,
        rtt_s: float = 0.0,
        duplicate_first_scan: bool = False,
        extra_missing_keys: Optional[List[str]] = None,
        fail_mget: bool = False,
    ) -> None:
        self.rtt_s = rtt_s
        self.duplicate_first_scan = duplicate_first_scan
        self.extra_missing_keys = list(extra_missing_keys or [])
        self.fail_mget = fail_mget
        self.kv: Dict[str, bytes] = {}
        self.counts: Dict[str, int] = {"scan_iter": 0, "get": 0, "mget": 0, "delete": 0}
        self.deleted_keys: List[str] = []

    def _delay(self) -> None:
        if self.rtt_s > 0:
            time.sleep(self.rtt_s)

    def scan_iter(self, match: Optional[str] = None, count: Optional[int] = None) -> Iterator[bytes]:
        self.counts["scan_iter"] += 1
        self._delay()
        matched = [k for k in self.kv.keys() if match is None or fnmatch.fnmatch(k, match)]
        if self.duplicate_first_scan and matched:
            matched = [matched[0], *matched]
        for mk in self.extra_missing_keys:
            if match is None or fnmatch.fnmatch(mk, match):
                matched.append(mk)
        for k in matched:
            yield k.encode("utf-8")

    def get(self, key: Any) -> Optional[bytes]:
        self.counts["get"] += 1
        self._delay()
        k = key.decode("utf-8") if isinstance(key, bytes) else str(key)
        return self.kv.get(k)

    def mget(self, keys: List[Any]) -> List[Optional[bytes]]:
        self.counts["mget"] += 1
        self._delay()
        if self.fail_mget:
            raise RuntimeError("simulated mget error")
        return [
            self.kv.get(k.decode("utf-8") if isinstance(k, bytes) else str(k))
            for k in keys
        ]

    def delete(self, *names: Any) -> int:
        self.counts["delete"] += 1
        self._delay()
        removed = 0
        for name in names:
            k = name.decode("utf-8") if isinstance(name, bytes) else str(name)
            self.deleted_keys.append(k)
            if k in self.kv:
                del self.kv[k]
                removed += 1
        return removed


class _GetOnlyFakeRedis:
    """Minimal Redis double without mget."""

    def __init__(self, kv: Dict[str, bytes]) -> None:
        self.kv = dict(kv)
        self.get_calls = 0

    def scan_iter(self, match: Optional[str] = None, count: Optional[int] = None) -> Iterator[bytes]:
        for k in list(self.kv.keys()):
            if match is None or fnmatch.fnmatch(k, match):
                yield k.encode("utf-8")

    def get(self, key: Any) -> Optional[bytes]:
        self.get_calls += 1
        k = key.decode("utf-8") if isinstance(key, bytes) else str(key)
        return self.kv.get(k)

    def delete(self, *names: Any) -> int:
        return 0


def test_presence_list_devices_mget_parity_filtering_sorting_visibility_and_missing_keys(tmp_path: Path):
    beacon, _remote_mic, _get_uid = _load_modules(tmp_path)
    uid = "test_presence_user_a"
    now_ms = int(time.time() * 1000)
    stale_ts = now_ms - (35 * 24 * 3600 * 1000)

    fake = _CountingFakeRedis(
        duplicate_first_scan=True,
        extra_missing_keys=[f"flops:presence:{uid}:ios_expired_mid_scan"],
    )
    fake.kv = {
        # Active online iOS (newest)
        f"flops:presence:{uid}:ios_1": json.dumps(
            {
                "device_id": "ios_1",
                "platform": "ios",
                "device_name": "iPhone New",
                "state": "online",
                "last_seen_ts": now_ms - 5_000,
                "first_seen_ts": now_ms - 100_000,
            }
        ).encode(),
        # Half-zombie: state=online but last_seen older than _ONLINE_STALE_SECONDS
        f"flops:presence:{uid}:android_zombie": json.dumps(
            {
                "device_id": "android_zombie",
                "platform": "android",
                "device_name": "Pixel Zombie",
                "state": "online",
                "last_seen_ts": now_ms - 180_000,
                "first_seen_ts": now_ms - 300_000,
            }
        ).encode(),
        # Offline iOS with recent apns_token_ts (must NOT be pruned even though last_seen_ts is old)
        f"flops:presence:{uid}:ios_apns_only": json.dumps(
            {
                "device_id": "ios_apns_only",
                "platform": "ios",
                "device_name": "iPhone Wakeable",
                "state": "offline",
                "last_seen_ts": stale_ts,
                "apns_token": "a" * 64,
                "apns_token_ts": now_ms - 60_000,
            }
        ).encode(),
        # Online desktop (must be excluded when platforms={"ios", "android"})
        f"flops:presence:{uid}:desktop_1": json.dumps(
            {
                "device_id": "desktop_1",
                "platform": "desktop",
                "device_name": "MacBook",
                "state": "online",
                "last_seen_ts": now_ms - 2_000,
            }
        ).encode(),
        # Stale >30 days (should be pruned)
        f"flops:presence:{uid}:ios_stale": json.dumps(
            {
                "device_id": "ios_stale",
                "platform": "ios",
                "state": "offline",
                "last_seen_ts": stale_ts,
            }
        ).encode(),
        # Corrupted non-None value (should be pruned)
        f"flops:presence:{uid}:ios_corrupt": b"{not-valid-json",
        # Other user's device (must NEVER be visible)
        "flops:presence:other_user:ios_secret": json.dumps(
            {
                "device_id": "ios_secret",
                "platform": "ios",
                "state": "online",
                "last_seen_ts": now_ms,
            }
        ).encode(),
    }

    known_phones = beacon.list_known_devices(fake, uid, platforms={"ios", "android"})
    assert fake.counts == {"scan_iter": 1, "get": 0, "mget": 1, "delete": 1}
    assert [d["device_id"] for d in known_phones] == ["ios_1", "android_zombie", "ios_apns_only"]
    # Missing key (None) was NOT sent to DEL; only stale & corrupt keys were pruned.
    assert set(fake.deleted_keys) == {
        f"flops:presence:{uid}:ios_stale",
        f"flops:presence:{uid}:ios_corrupt",
    }

    fake.counts = {"scan_iter": 0, "get": 0, "mget": 0, "delete": 0}
    live_all = beacon.list_live_devices(fake, uid, platforms=None)
    assert fake.counts == {"scan_iter": 1, "get": 0, "mget": 1, "delete": 0}
    assert [d["device_id"] for d in live_all] == ["desktop_1", "ios_1"]


def test_presence_list_devices_fallbacks_and_batch_chunking(tmp_path: Path):
    beacon, _remote_mic, _get_uid = _load_modules(tmp_path)
    uid = "test_presence_fallback"
    now_ms = int(time.time() * 1000)
    kv = {
        f"flops:presence:{uid}:ios_{i}": json.dumps(
            {
                "device_id": f"ios_{i}",
                "platform": "ios",
                "state": "online",
                "last_seen_ts": now_ms - i * 100,
            }
        ).encode()
        for i in range(4)
    }

    # 1. get-only fake (no mget method)
    get_only = _GetOnlyFakeRedis(kv)
    res_get_only = beacon.list_known_devices(get_only, uid, {"ios"})
    assert [d["device_id"] for d in res_get_only] == ["ios_0", "ios_1", "ios_2", "ios_3"]
    assert get_only.get_calls == 4

    # 2. mget error gracefully falls back to per-key get
    fail_fake = _CountingFakeRedis(fail_mget=True)
    fail_fake.kv.update(kv)
    res_fail = beacon.list_known_devices(fail_fake, uid, {"ios"})
    assert [d["device_id"] for d in res_fail] == ["ios_0", "ios_1", "ios_2", "ios_3"]
    assert fail_fake.counts["mget"] == 1
    assert fail_fake.counts["get"] == 4

    # 3. Chunking > 500 keys uses ceil(505 / 500) = 2 MGET calls
    big_fake = _CountingFakeRedis()
    for i in range(505):
        big_fake.kv[f"flops:presence:{uid}:d_{i:04d}"] = json.dumps(
            {
                "device_id": f"d_{i:04d}",
                "platform": "ios",
                "state": "online",
                "last_seen_ts": now_ms - i,
            }
        ).encode()
    res_big = beacon.list_known_devices(big_fake, uid, {"ios"})
    assert len(res_big) == 505
    assert res_big[0]["device_id"] == "d_0000"
    assert res_big[-1]["device_id"] == "d_0504"
    assert big_fake.counts["mget"] == 2
    assert big_fake.counts["get"] == 0


def test_presence_list_devices_with_isolated_real_redis(tmp_path: Path):
    beacon, _remote_mic, _get_uid = _load_modules(tmp_path)
    client = redis.Redis(host="localhost", port=6379, db=7)
    uid = "test_presence_real_user"
    now_ms = int(time.time() * 1000)
    created_keys: List[str] = []
    try:
        pipe = client.pipeline()
        for i in range(30):
            k = f"flops:presence:{uid}:ios_{i:02d}"
            created_keys.append(k)
            pipe.set(
                k,
                json.dumps(
                    {
                        "device_id": f"ios_{i:02d}",
                        "platform": "ios" if i % 2 == 0 else "android",
                        "state": "online" if i % 3 == 0 else "offline",
                        "last_seen_ts": now_ms - i * 1000,
                    }
                ),
            )
        for j in range(20):
            k = f"flops:presence:other_real_user:ios_{j:02d}"
            created_keys.append(k)
            pipe.set(
                k,
                json.dumps(
                    {
                        "device_id": f"ios_{j:02d}",
                        "platform": "ios",
                        "state": "online",
                        "last_seen_ts": now_ms,
                    }
                ),
            )
        pipe.execute()

        info0 = client.info("commandstats")
        devices = beacon.list_known_devices(client, uid, {"ios", "android"})
        info1 = client.info("commandstats")

        assert len(devices) == 30
        assert devices[0]["device_id"] == "ios_00"
        assert devices[-1]["device_id"] == "ios_29"
        get_delta = info1.get("cmdstat_get", {}).get("calls", 0) - info0.get("cmdstat_get", {}).get("calls", 0)
        mget_delta = info1.get("cmdstat_mget", {}).get("calls", 0) - info0.get("cmdstat_mget", {}).get("calls", 0)
        scan_delta = info1.get("cmdstat_scan", {}).get("calls", 0) - info0.get("cmdstat_scan", {}).get("calls", 0)
        assert get_delta == 0
        assert mget_delta == 1
        assert scan_delta >= 1
    finally:
        if created_keys:
            client.delete(*created_keys)
        client.close()


def test_remote_mic_phones_ranking_dedup_visibility_and_nonblocking(tmp_path: Path):
    _beacon, remote_mic, get_current_user_id = _load_modules(tmp_path)
    uid = "test_rm_phones_user"
    now_ms = int(time.time() * 1000)

    # 50ms per Redis call -> 2 calls = ~100ms in worker thread; concurrent /_test_ping must stay responsive.
    fake = _CountingFakeRedis(rtt_s=0.05)
    fake.kv = {
        # Same identifier_for_vendor: newer ios_new must win over older ios_old
        f"flops:presence:{uid}:ios_new": json.dumps(
            {
                "device_id": "ios_new",
                "platform": "ios",
                "device_name": "iPhone Prod",
                "state": "offline",
                "last_seen_ts": now_ms - 200_000,
                "identifier_for_vendor": "VENDOR-1",
                "apns_token": "b" * 64,
                "apns_token_ts": now_ms - 10_000,
            }
        ).encode(),
        f"flops:presence:{uid}:ios_old": json.dumps(
            {
                "device_id": "ios_old",
                "platform": "ios",
                "device_name": "iPhone Dev",
                "state": "offline",
                "last_seen_ts": now_ms - 500_000,
                "identifier_for_vendor": "VENDOR-1",
                "apns_token": "c" * 64,
            }
        ).encode(),
        # Online android -> should rank first (online > wakeable > offline)
        f"flops:presence:{uid}:android_live": json.dumps(
            {
                "device_id": "android_live",
                "platform": "android",
                "device_name": "Pixel",
                "state": "online",
                "last_seen_ts": now_ms - 5_000,
            }
        ).encode(),
        # Offline android -> should rank last
        f"flops:presence:{uid}:android_off": json.dumps(
            {
                "device_id": "android_off",
                "platform": "android",
                "device_name": "Old Android",
                "state": "offline",
                "last_seen_ts": now_ms - 100_000,
            }
        ).encode(),
        # Desktop -> filtered out
        f"flops:presence:{uid}:desktop_1": json.dumps(
            {
                "device_id": "desktop_1",
                "platform": "desktop",
                "state": "online",
                "last_seen_ts": now_ms,
            }
        ).encode(),
        # Another user's phone -> invisible
        "flops:presence:other_user:android_other": json.dumps(
            {
                "device_id": "android_other",
                "platform": "android",
                "state": "online",
                "last_seen_ts": now_ms,
            }
        ).encode(),
    }

    app = FastAPI()
    app.include_router(remote_mic.router)
    app.dependency_overrides[get_current_user_id] = lambda: uid

    @app.get("/_test_ping")
    async def _test_ping() -> Dict[str, bool]:
        return {"ok": True}

    prev = redis_clients.redis_client_user
    redis_clients.redis_client_user = fake  # type: ignore[assignment]
    try:

        async def _run() -> tuple[Dict[str, Any], int, float]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                done = False
                pings = 0
                max_ping_ms = 0.0

                async def _ping_loop() -> None:
                    nonlocal pings, max_ping_ms
                    await asyncio.sleep(0.005)
                    while not done:
                        t0 = time.perf_counter()
                        r = await client.get("/_test_ping")
                        assert r.status_code == 200
                        max_ping_ms = max(max_ping_ms, (time.perf_counter() - t0) * 1000.0)
                        pings += 1
                        await asyncio.sleep(0.005)

                req_task = asyncio.create_task(client.get("/api/remote_mic/phones"))
                ping_task = asyncio.create_task(_ping_loop())
                resp = await req_task
                done = True
                await ping_task
                assert resp.status_code == 200
                return resp.json(), pings, max_ping_ms

        payload, pings, max_ping_ms = asyncio.run(_run())
        phones = payload["phones"]
        assert [(p["device_id"], p["availability"]) for p in phones] == [
            ("android_live", "online"),
            ("ios_new", "wakeable"),
            ("android_off", "offline"),
        ]
        assert phones[1]["token_hash"] != ""
        assert phones[0]["token_hash"] == ""
        assert fake.counts == {"scan_iter": 1, "get": 0, "mget": 1, "delete": 0}
        assert pings >= 4, f"event loop stalled: only {pings} concurrent pings finished"
        assert max_ping_ms < 50.0, f"concurrent ping stalled for {max_ping_ms:.1f}ms"
    finally:
        redis_clients.redis_client_user = prev


def test_presence_lazy_prune_does_not_clobber_concurrent_write_on_real_redis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Regression for concurrent lazy-prune race: if ping/APNs register updates a stale key
    between MGET and prune, WATCH + value comparison must keep the fresh write intact while
    still pruning genuinely untouched stale keys."""
    beacon, _remote_mic, _get_uid = _load_modules(tmp_path)
    client = redis.Redis(host="localhost", port=6379, db=7)
    uid = "test_presence_cas_prune_user"
    now_ms = int(time.time() * 1000)
    stale_ts = now_ms - (35 * 24 * 3600 * 1000)
    k_raced = f"flops:presence:{uid}:ios_raced"
    k_untouched = f"flops:presence:{uid}:ios_untouched_stale"

    try:
        client.delete(k_raced, k_untouched)
        client.set(
            k_raced,
            json.dumps(
                {
                    "device_id": "ios_raced",
                    "platform": "ios",
                    "state": "offline",
                    "last_seen_ts": stale_ts,
                }
            ),
        )
        client.set(
            k_untouched,
            json.dumps(
                {
                    "device_id": "ios_untouched_stale",
                    "platform": "ios",
                    "state": "offline",
                    "last_seen_ts": stale_ts,
                }
            ),
        )

        orig_mget = beacon._mget_device_values

        def _mget_then_concurrent_apns_register(r: Any, keys: List[Any]) -> List[Any]:
            vals = orig_mget(r, keys)
            # Simulate concurrent api_apns_register / beacon_ping refreshing k_raced after MGET
            beacon.merge_apns_fields(
                client,
                uid,
                "ios_raced",
                apns_token="f" * 64,
                apns_env="production",
            )
            return vals

        monkeypatch.setattr(beacon, "_mget_device_values", _mget_then_concurrent_apns_register)

        # Call list_known_devices (reads old snapshot via MGET, then attempts lazy prune)
        beacon.list_known_devices(client, uid, {"ios"})

        # Fresh APNs registration on k_raced MUST survive; genuinely untouched stale key MUST be pruned.
        survived = beacon.load_record(client, uid, "ios_raced")
        assert survived is not None
        assert survived.get("apns_token") == "f" * 64
        assert client.get(k_untouched) is None
    finally:
        client.delete(k_raced, k_untouched)
        client.close()
