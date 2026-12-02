"""Isolated differential, RTT/pipeline-count, fault-isolation, and event-loop heartbeat tests
for FlowTask project read routes (GET /api/flowtask/projects & /api/flowtask/projects/{project_id}).
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

import httpx
import redis
from fastapi import FastAPI

from agent.conversation_system.store import (
    count_conversations_in_flowtask_project,
    flowtask_project_conversations_key,
)
from agent.tools.flowtask import api as flowtask_api
from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id


class _CountingRedisProxy:
    """Wraps an isolated test Redis handle to count network RTTs (scard + pipeline.execute)."""

    def __init__(self, inner: Any, *, delay_sec: float = 0.0, expose_pipeline: bool = True) -> None:
        self._inner = inner
        self._delay_sec = delay_sec
        self._expose_pipeline = expose_pipeline
        self.rtts: Dict[str, int] = {"scard": 0, "pipeline_exec": 0}

    def reset(self) -> None:
        self.rtts["scard"] = 0
        self.rtts["pipeline_exec"] = 0

    @property
    def total_rtts(self) -> int:
        return self.rtts["scard"] + self.rtts["pipeline_exec"]

    def _sleep(self) -> None:
        if self._delay_sec > 0:
            time.sleep(self._delay_sec)

    def scard(self, key: str) -> Any:
        self.rtts["scard"] += 1
        self._sleep()
        return self._inner.scard(key)

    def __getattr__(self, name: str) -> Any:
        if name == "pipeline":
            if not self._expose_pipeline:
                raise AttributeError("pipeline disabled")

            def _pipeline(transaction: bool = True) -> Any:
                inner_pipe = self._inner.pipeline(transaction=transaction)
                proxy = self

                class _PipeWrap:
                    def scard(self, key: str) -> "_PipeWrap":
                        inner_pipe.scard(key)
                        return self

                    def execute(self) -> Any:
                        proxy.rtts["pipeline_exec"] += 1
                        proxy._sleep()
                        return inner_pipe.execute()

                return _PipeWrap()

            return _pipeline
        raise AttributeError(name)


def _legacy_augment_all(r: Any, user_id: str, projects: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for p in (projects if isinstance(projects, list) else []):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        row = dict(p)
        row["conversation_count"] = (
            count_conversations_in_flowtask_project(r, user_id, pid) if pid else 0
        )
        out.append(row)
    return out


def _seed_project_counts(r: redis.Redis, user_id: str, count: int) -> List[Dict[str, Any]]:
    pipe = r.pipeline()
    projects: List[Dict[str, Any]] = []
    for i in range(count):
        pid = f"proj-{i:04d}"
        n_convs = i % 7
        if n_convs > 0:
            pipe.sadd(
                flowtask_project_conversations_key(user_id, pid),
                *[f"conv-{i}-{j}" for j in range(n_convs)],
            )
        projects.append(
            {
                "id": pid,
                "name": f"Project {i}",
                "archived": (i % 5 == 0),
                "users": [user_id],
                "default_handler": user_id,
            }
        )
    pipe.execute()
    return projects


def test_augment_projects_differential_rtts_and_multichunk() -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()

    user_a = "u-ft-a"
    user_b = "u-ft-b"
    projects_a = _seed_project_counts(r, user_a, 50)
    _seed_project_counts(r, user_b, 5)

    # Mix edge cases: duplicate id, blank id, missing id, non-dict entries
    mixed_input: List[Any] = [
        *projects_a,
        {"id": "proj-0003", "name": "Dup of 3"},
        {"id": "   ", "name": "Blank ID"},
        {"name": "Missing ID"},
        "not-a-dict",
        None,
    ]

    legacy_proxy = _CountingRedisProxy(r)
    fast_proxy = _CountingRedisProxy(r)
    no_pipe_proxy = _CountingRedisProxy(r, expose_pipeline=False)

    expected = _legacy_augment_all(legacy_proxy, user_a, mixed_input)
    actual = flowtask_api._augment_projects_with_conversation_counts(fast_proxy, user_a, mixed_input)
    fallback = flowtask_api._augment_projects_with_conversation_counts(no_pipe_proxy, user_a, mixed_input)

    assert actual == expected
    assert fallback == expected
    # Legacy issued 51 sequential SCARDs (50 + dup); fast issued 1 pipelined RTT (deduplicated 50 unique pids)
    assert legacy_proxy.rtts == {"scard": 51, "pipeline_exec": 0}
    assert fast_proxy.rtts == {"scard": 0, "pipeline_exec": 1}
    assert no_pipe_proxy.rtts == {"scard": 50, "pipeline_exec": 0}

    # N = 0 and non-list -> 0 Redis calls
    fast_proxy.reset()
    assert flowtask_api._augment_projects_with_conversation_counts(fast_proxy, user_a, []) == []
    assert flowtask_api._augment_projects_with_conversation_counts(fast_proxy, user_a, None) == []
    assert fast_proxy.total_rtts == 0

    # N = 1 -> direct 1 SCARD (0 pipeline overhead)
    fast_proxy.reset()
    one = flowtask_api._augment_projects_with_conversation_counts(fast_proxy, user_a, [projects_a[4]])
    assert one == _legacy_augment_all(r, user_a, [projects_a[4]])
    assert fast_proxy.rtts == {"scard": 1, "pipeline_exec": 0}

    # N = 620 (> _SCARD_CHUNK_SIZE=500) -> 2 pipelined RTTs, exact parity
    big_projects = _seed_project_counts(r, "u-ft-big", 620)
    fast_proxy.reset()
    actual_big = flowtask_api._augment_projects_with_conversation_counts(fast_proxy, "u-ft-big", big_projects)
    assert actual_big == _legacy_augment_all(r, "u-ft-big", big_projects)
    assert fast_proxy.rtts == {"scard": 0, "pipeline_exec": 2}


def test_augment_projects_wrongtype_and_fault_isolation() -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()

    uid = "u-ft-fault"
    projects = _seed_project_counts(r, uid, 10)
    # Corrupt one key to a string (WRONGTYPE for SCARD) -> pipeline fails, per-key fallback isolates fault!
    r.delete(flowtask_project_conversations_key(uid, "proj-0004"))
    r.set(flowtask_project_conversations_key(uid, "proj-0004"), "wrong-type-value")

    expected = _legacy_augment_all(r, uid, projects)
    actual = flowtask_api._augment_projects_with_conversation_counts(r, uid, projects)
    assert actual == expected
    by_id = {p["id"]: p["conversation_count"] for p in actual}
    assert by_id["proj-0004"] == 0
    assert by_id["proj-0003"] == 3
    assert by_id["proj-0005"] == 5

    # None Redis handle -> all counts 0
    none_res = flowtask_api._augment_projects_with_conversation_counts(None, uid, projects)
    assert all(p["conversation_count"] == 0 for p in none_res)

    # Bad-length pipeline response -> clean fallback
    class _BadPipeClient:
        def pipeline(self, transaction: bool = True) -> Any:
            class _P:
                def scard(self, _k: str) -> "_P":
                    return self

                def execute(self) -> List[int]:
                    return []  # wrong length

            return _P()

        def scard(self, key: str) -> int:
            return r.scard(key)

    assert flowtask_api._augment_projects_with_conversation_counts(_BadPipeClient(), uid, projects) == expected


def test_flowtask_project_routes_contract_and_slow_redis_heartbeat(monkeypatch: Any) -> None:
    r = redis.Redis(db=7, decode_responses=True)
    r.flushdb()
    uid = "u-ft-http"
    projects = _seed_project_counts(r, uid, 40)

    slow_proxy = _CountingRedisProxy(r, delay_sec=0.04)  # 40ms simulated RTT per Redis round-trip
    monkeypatch.setattr(redis_clients, "redis_client_user", slow_proxy)
    monkeypatch.setattr(flowtask_api, "get_user_access_token", lambda u: f"tok-{u}" if u != "no-tok" else None)

    async def _fake_get_projects(_uid: str, _tok: str, include_archived: bool = False) -> List[Dict[str, Any]]:
        if include_archived:
            return list(projects)
        return [p for p in projects if not p["archived"]]

    async def _fake_get_project(pid: str, access_token: str = "") -> Dict[str, Any]:
        for p in projects:
            if p["id"] == pid:
                return dict(p)
        return {}

    monkeypatch.setattr(flowtask_api, "get_projects_from_flowtask", _fake_get_projects)
    monkeypatch.setattr(flowtask_api, "get_project_from_flowtask", _fake_get_project)

    current_uid = {"v": uid}
    app = FastAPI()
    app.include_router(flowtask_api.router)
    app.dependency_overrides[get_current_user_id] = lambda: current_uid["v"]

    async def _run() -> Dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Parity & RTT count on GET /api/flowtask/projects?include_archived=1
            slow_proxy.reset()
            resp = await client.get("/api/flowtask/projects?include_archived=1")
            assert resp.status_code == 200
            body = resp.json()
            assert body["projects"] == _legacy_augment_all(r, uid, projects)
            assert slow_proxy.rtts == {"scard": 0, "pipeline_exec": 1}

            # 2. Error contracts preserved (404 missing project, 401 missing token)
            assert (await client.get("/api/flowtask/projects/nonexistent")).status_code == 404
            current_uid["v"] = "no-tok"
            assert (await client.get("/api/flowtask/projects")).status_code == 401
            current_uid["v"] = uid

            # 3. Concurrent slow-Redis heartbeat test covering BOTH list & detail routes
            slow_proxy.reset()
            ticks: List[float] = []
            stop = asyncio.Event()

            async def _ticker() -> None:
                while not stop.is_set():
                    ticks.append(time.perf_counter())
                    await asyncio.sleep(0.005)

            tt = asyncio.create_task(_ticker())
            await asyncio.sleep(0.015)
            r_list, r_detail = await asyncio.gather(
                client.get("/api/flowtask/projects?include_archived=1"),
                client.get("/api/flowtask/projects/proj-0005"),
            )
            await asyncio.sleep(0.015)
            stop.set()
            await tt

            assert r_list.status_code == 200 and len(r_list.json()["projects"]) == 40
            assert r_detail.status_code == 200 and r_detail.json()["project"]["conversation_count"] == 5
            assert slow_proxy.rtts == {"scard": 1, "pipeline_exec": 1}

            gaps_ms = [(ticks[i] - ticks[i - 1]) * 1000.0 for i in range(1, len(ticks))]
            return {"max_gap_ms": max(gaps_ms) if gaps_ms else 0.0, "ticks": len(ticks)}

    stats = asyncio.run(_run())
    assert stats["ticks"] >= 6
    assert stats["max_gap_ms"] < 35.0, f"Event loop stalled for {stats['max_gap_ms']:.2f}ms"
