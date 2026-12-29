"""Isolated differential, command-count, fallback, and event-loop heartbeat tests
for Resource Node read-only listing (list_user_resource_nodes & GET /api/resource-node/mine).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import redis
from fastapi import FastAPI

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.resource_node_system import api as rn_api
from subsystems.resource_node_system import events as rn_events
from subsystems.resource_node_system import manager as rn_manager


def test_watch_resync_loads_off_loop_and_reuses_conversation_lookup(monkeypatch: Any) -> None:
    loop_thread = threading.get_ident()
    redis_user = object()
    conn = SimpleNamespace(user_id="test-user", node_id="test-node")
    lookups: list[tuple[str, str]] = []
    sent: list[dict[str, Any]] = []

    def list_watches(client: Any, user_id: str, *, node_id: str) -> list[dict[str, Any]]:
        assert threading.get_ident() != loop_thread
        assert (client, user_id, node_id) == (redis_user, conn.user_id, conn.node_id)
        return [
            {"watch_id": "first", "conversation_id": "test-conversation"},
            {"watch_id": "second", "conversation_id": "test-conversation", "read_body": False},
        ]

    def load_blobs(user_id: str, conversation_id: str) -> tuple[str, str]:
        assert threading.get_ident() != loop_thread
        lookups.append((user_id, conversation_id))
        return "conversation-blob", "agent-blob"

    async def invoke(node: Any, *, capability: str, action: str, args: Any, timeout_sec: float) -> dict[str, Any]:
        assert threading.get_ident() == loop_thread
        assert (node, capability, action, timeout_sec) == (conn, "resource.wechat", "sync_watches", 30.0)
        sent.extend(args["watches"])
        return {}

    monkeypatch.setattr(rn_events, "list_watches", list_watches)
    monkeypatch.setattr(rn_events, "_key_blob_provider", load_blobs)
    monkeypatch.setattr(rn_manager, "invoke_via_resource_node", invoke)
    asyncio.run(rn_events.resync_node_watches(conn, redis_user))

    assert lookups == [(conn.user_id, "test-conversation")]
    assert [(row["watch_id"], row["read_body"]) for row in sent] == [("first", True), ("second", False)]
    assert [(row["k_conv_blob"], row["k_agent_blob"]) for row in sent] == [("conversation-blob", "agent-blob")] * 2


def _legacy_list_user_resource_nodes(redis_user: Any, user_id: str) -> List[Dict[str, Any]]:
    """Exact pre-optimization reference implementation (1 SMEMBERS + N sequential GET)."""
    if redis_user is None or not user_id:
        return []
    rows: List[Dict[str, Any]] = []
    try:
        members: List[Any] = redis_user.smembers(rn_manager._rn_set_key(user_id)) or []
    except Exception:
        members = []
    for m in members:
        node_id = m.decode("utf-8") if isinstance(m, (bytes, bytearray)) else str(m)
        try:
            raw = redis_user.get(rn_manager._rn_key(user_id, node_id))
            if not raw:
                rows.append({"node_id": node_id, "user_id": user_id, "status": "unknown", "ws_connected": False})
                continue
            data = json.loads(raw)
            if isinstance(data, dict):
                rows.append(data)
        except Exception:
            continue
    rows.sort(key=lambda r: str(r.get("node_id") or ""))
    return rows


class _CountingRedisProxy:
    """Wraps a real isolated test Redis client to count commands and optionally inject RTT delay."""

    def __init__(self, inner: Any, *, delay_sec: float = 0.0, expose_mget: bool = True) -> None:
        self._inner = inner
        self._delay_sec = delay_sec
        self._expose_mget = expose_mget
        self.counts: Dict[str, int] = {"smembers": 0, "get": 0, "mget": 0, "writes": 0}

    def reset_counts(self) -> None:
        for k in self.counts:
            self.counts[k] = 0

    @property
    def total_reads(self) -> int:
        return self.counts["smembers"] + self.counts["get"] + self.counts["mget"]

    def _sleep(self) -> None:
        if self._delay_sec > 0:
            time.sleep(self._delay_sec)

    def smembers(self, key: str) -> Any:
        self.counts["smembers"] += 1
        self._sleep()
        return self._inner.smembers(key)

    def get(self, key: str) -> Any:
        self.counts["get"] += 1
        self._sleep()
        return self._inner.get(key)

    def __getattr__(self, name: str) -> Any:
        if name == "mget":
            if not self._expose_mget:
                raise AttributeError("mget disabled")

            def _mget(keys: List[str]) -> Any:
                self.counts["mget"] += 1
                self._sleep()
                return self._inner.mget(keys)

            return _mget
        raise AttributeError(name)


def _seed_user_nodes(r: redis.Redis, user_id: str, count: int) -> None:
    set_key = rn_manager._rn_set_key(user_id)
    pipe = r.pipeline()
    for i in range(count):
        nid = f"node-{i:04d}"
        rec = {
            "node_id": nid,
            "node_name": f"GPU-Node-{i}",
            "user_id": user_id,
            "capabilities": ["llm", "shell"] if i % 2 == 0 else ["llm"],
            "models": [f"qwen3:{8 + (i % 3)}b"],
            "model_context_lengths": {f"qwen3:{8 + (i % 3)}b": 32768},
            "status": "online" if i % 3 == 0 else "offline",
            "ws_connected": (i % 3 == 0),
            "last_seen": "2026-12-02T19:00:00+00:00",
            "updated_at": "2026-12-02T19:00:00+00:00",
            "registered_at": "2026-12-01T10:00:00+00:00",
        }
        pipe.sadd(set_key, nid)
        pipe.set(rn_manager._rn_key(user_id, nid), json.dumps(rec, ensure_ascii=False))
    pipe.execute()


def test_list_user_resource_nodes_differential_and_command_counts() -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()

    # User A: 60 normal nodes + edge cases (missing key, empty string, bad JSON, non-dict JSON, missing node_id field)
    user_a = "user-rn-a"
    _seed_user_nodes(r, user_a, 60)
    set_a = rn_manager._rn_set_key(user_a)
    r.sadd(set_a, "node-missing")  # no primary key -> unknown placeholder
    r.sadd(set_a, "node-empty")
    r.set(rn_manager._rn_key(user_a, "node-empty"), "")  # falsy raw -> unknown placeholder
    r.sadd(set_a, "node-bad-json")
    r.set(rn_manager._rn_key(user_a, "node-bad-json"), "{not-valid-json")  # skipped
    r.sadd(set_a, "node-list-json")
    r.set(rn_manager._rn_key(user_a, "node-list-json"), "[1, 2, 3]")  # non-dict -> skipped
    r.sadd(set_a, "node-null-json")
    r.set(rn_manager._rn_key(user_a, "node-null-json"), "null")  # non-dict -> skipped
    r.sadd(set_a, "node-no-id-field")
    r.set(rn_manager._rn_key(user_a, "node-no-id-field"), json.dumps({"user_id": user_a, "status": "offline"}))

    # User B: distinct user for strict visibility isolation
    user_b = "user-rn-b"
    _seed_user_nodes(r, user_b, 5)

    legacy_proxy = _CountingRedisProxy(r)
    fast_proxy = _CountingRedisProxy(r)
    no_mget_proxy = _CountingRedisProxy(r, expose_mget=False)

    expected_a = _legacy_list_user_resource_nodes(legacy_proxy, user_a)
    actual_a = rn_manager.list_user_resource_nodes(fast_proxy, user_a)
    fallback_a = rn_manager.list_user_resource_nodes(no_mget_proxy, user_a)

    assert actual_a == expected_a
    assert fallback_a == expected_a
    # 60 normal + 2 unknown placeholders + 1 dict without node_id = 63 rows
    assert len(actual_a) == 63
    # Verify exact unknown placeholders and no leakage of user_b
    by_id = {row.get("node_id"): row for row in actual_a}
    assert by_id["node-missing"] == {
        "node_id": "node-missing",
        "user_id": user_a,
        "status": "unknown",
        "ws_connected": False,
    }
    assert by_id["node-empty"] == {
        "node_id": "node-empty",
        "user_id": user_a,
        "status": "unknown",
        "ws_connected": False,
    }
    assert all(row.get("user_id") == user_a for row in actual_a)
    assert [str(row.get("node_id") or "") for row in actual_a] == sorted(
        str(row.get("node_id") or "") for row in actual_a
    )

    # Command counts: legacy = 1 SMEMBERS + 66 GET (67 total); fast = 1 SMEMBERS + 1 MGET (2 total)
    assert legacy_proxy.counts == {"smembers": 1, "get": 66, "mget": 0, "writes": 0}
    assert fast_proxy.counts == {"smembers": 1, "get": 0, "mget": 1, "writes": 0}
    assert no_mget_proxy.counts == {"smembers": 1, "get": 66, "mget": 0, "writes": 0}

    # Visibility check: user B sees only its 5 nodes
    fast_proxy.reset_counts()
    actual_b = rn_manager.list_user_resource_nodes(fast_proxy, user_b)
    assert actual_b == _legacy_list_user_resource_nodes(r, user_b)
    assert len(actual_b) == 5
    assert all(row["user_id"] == user_b for row in actual_b)
    assert fast_proxy.counts == {"smembers": 1, "get": 0, "mget": 1, "writes": 0}

    # Empty user: 1 SMEMBERS, 0 MGET, 0 GET
    fast_proxy.reset_counts()
    assert rn_manager.list_user_resource_nodes(fast_proxy, "user-empty") == []
    assert fast_proxy.counts == {"smembers": 1, "get": 0, "mget": 0, "writes": 0}


def test_list_user_resource_nodes_multichunk_and_bytes_parity() -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()

    user_big = "user-rn-big"
    _seed_user_nodes(r, user_big, 620)  # > _MGET_CHUNK_SIZE (500) -> 2 MGET chunks

    fast_proxy = _CountingRedisProxy(r)
    actual = rn_manager.list_user_resource_nodes(fast_proxy, user_big)
    expected = _legacy_list_user_resource_nodes(r, user_big)

    assert actual == expected
    assert len(actual) == 620
    assert fast_proxy.counts == {"smembers": 1, "get": 0, "mget": 2, "writes": 0}

    # Verify decode_responses=False (bytes members + bytes values) parity
    r_bytes = redis.Redis(db=7, decode_responses=False)
    bytes_proxy = _CountingRedisProxy(r_bytes)
    assert rn_manager.list_user_resource_nodes(bytes_proxy, user_big) == expected
    assert bytes_proxy.counts == {"smembers": 1, "get": 0, "mget": 2, "writes": 0}


def test_list_user_resource_nodes_error_and_mget_fallback_contracts() -> None:
    assert rn_manager.list_user_resource_nodes(None, "u1") == []
    assert rn_manager.list_user_resource_nodes(object(), "") == []

    class _SmembersFail:
        def smembers(self, _k: str) -> Any:
            raise RuntimeError("redis down")

    assert rn_manager.list_user_resource_nodes(_SmembersFail(), "u1") == []

    class _FlakyMgetClient:
        """mget raises, one key raises on get (must be skipped, NOT unknown!), one key is missing (must be unknown)."""

        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.data = {
                rn_manager._rn_key("u1", "a-ok"): json.dumps({"node_id": "a-ok", "user_id": "u1", "status": "online"}),
                rn_manager._rn_key("u1", "b-missing"): None,
            }

        def smembers(self, _k: str) -> List[bytes]:
            return [b"c-err", b"b-missing", b"a-ok"]

        def mget(self, keys: List[str]) -> Any:
            if self.mode == "raise":
                raise RuntimeError("mget unsupported")
            # Wrong length response -> must trigger safe per-key fallback
            return []

        def get(self, key: str) -> Optional[str]:
            if key.endswith(":c-err"):
                raise RuntimeError("WRONGTYPE or transient read failure")
            return self.data.get(key)

    for mode in ("raise", "bad_len"):
        client = _FlakyMgetClient(mode)
        expected = _legacy_list_user_resource_nodes(client, "u1")
        actual = rn_manager.list_user_resource_nodes(client, "u1")
        assert actual == expected
        assert actual == [
            {"node_id": "a-ok", "user_id": "u1", "status": "online"},
            {"node_id": "b-missing", "user_id": "u1", "status": "unknown", "ws_connected": False},
        ]


def test_api_resource_node_mine_contract_and_slow_redis_heartbeat(monkeypatch: Any) -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()
    _seed_user_nodes(r, "u-alice", 60)
    _seed_user_nodes(r, "u-bob", 3)

    # 3ms simulated Redis RTT per command:
    # legacy in-loop: 61 * 3ms ~= 183ms blocking event loop
    # optimized offloaded: 2 * 3ms ~= 6ms in worker thread, ~0ms event loop stall
    slow_proxy = _CountingRedisProxy(r, delay_sec=0.003)
    monkeypatch.setattr(redis_clients, "redis_client_user", slow_proxy)

    current_uid = {"v": "u-alice"}
    app = FastAPI()
    app.include_router(rn_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: current_uid["v"]

    async def _run() -> Dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Contract & per-user visibility check
            slow_proxy.reset_counts()
            resp_a = await client.get("/api/resource-node/mine")
            assert resp_a.status_code == 200
            body_a = resp_a.json()
            assert body_a["user_id"] == "u-alice"
            assert body_a["nodes"] == _legacy_list_user_resource_nodes(r, "u-alice")
            assert len(body_a["nodes"]) == 60
            assert slow_proxy.counts == {"smembers": 1, "get": 0, "mget": 1, "writes": 0}

            current_uid["v"] = "u-bob"
            slow_proxy.reset_counts()
            resp_b = await client.get("/api/resource-node/mine")
            assert resp_b.status_code == 200
            assert resp_b.json()["user_id"] == "u-bob"
            assert len(resp_b.json()["nodes"]) == 3
            assert all(n["user_id"] == "u-bob" for n in resp_b.json()["nodes"])

            # 2. Event-loop heartbeat concurrency test under heavier slow Redis (40ms per RTT = 80ms total)
            heavier_proxy = _CountingRedisProxy(r, delay_sec=0.04)
            monkeypatch.setattr(redis_clients, "redis_client_user", heavier_proxy)
            current_uid["v"] = "u-alice"

            ticks: List[float] = []
            stop = asyncio.Event()

            async def _ticker() -> None:
                while not stop.is_set():
                    ticks.append(time.perf_counter())
                    await asyncio.sleep(0.005)

            ticker_task = asyncio.create_task(_ticker())
            await asyncio.sleep(0.015)

            t0 = time.perf_counter()
            r1, r2 = await asyncio.gather(
                client.get("/api/resource-node/mine"),
                client.get("/api/resource-node/mine"),
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            await asyncio.sleep(0.015)
            stop.set()
            await ticker_task

            assert r1.status_code == 200 and r2.status_code == 200
            assert len(r1.json()["nodes"]) == 60 and len(r2.json()["nodes"]) == 60
            assert heavier_proxy.counts == {"smembers": 2, "get": 0, "mget": 2, "writes": 0}

            gaps_ms = [(ticks[i] - ticks[i - 1]) * 1000.0 for i in range(1, len(ticks))]
            max_gap_ms = max(gaps_ms) if gaps_ms else 0.0
            return {"elapsed_ms": elapsed_ms, "max_gap_ms": max_gap_ms, "ticks": len(ticks)}

    stats = asyncio.run(_run())
    # Two concurrent 80ms Redis reads run in parallel in worker threads without stalling the 5ms ticker.
    assert stats["ticks"] >= 8
    assert stats["max_gap_ms"] < 35.0, f"Event loop stalled for {stats['max_gap_ms']:.2f}ms"
