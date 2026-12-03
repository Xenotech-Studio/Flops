"""Differential parity, Redis batching & event-loop tests for Round 56 admin read-only lists:
- GET /api/admin/vision-test/catalog
- GET /api/admin/model-runtime-params
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from agent.llm_system import (
    context_window as cw,
    model_runtime_params as mrp,
    platform_context_windows as pcw,
    vision_caps,
)
from agent.llm_system.model_identity import market_id_of
from infra import redis_clients


class _CountingRedis:
    """Isolated synthetic Redis double supporting hget/hmget/hgetall/exists/get."""

    def __init__(self, *, rtt_s: float = 0.0, fail_hash: Optional[str] = None, support_hmget: bool = True):
        self.rtt_s = rtt_s
        self.fail_hash = fail_hash
        self.hashes: Dict[str, Dict[str, Any]] = {}
        self.kv: Dict[str, Any] = {}
        self.counts: Dict[str, int] = {"hget": 0, "hmget": 0, "hgetall": 0}
        if not support_hmget:
            self.hmget = None  # type: ignore[assignment]

    def __getattribute__(self, name: str) -> Any:
        val = super().__getattribute__(name)
        if name == "hmget" and val is None:
            raise AttributeError("hmget disabled")
        return val

    def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    def get(self, key: str) -> Any:
        return self.kv.get(key)

    def hget(self, name: str, key: str) -> Any:
        self.counts["hget"] += 1
        if self.rtt_s:
            time.sleep(self.rtt_s)
        if self.fail_hash == name:
            raise ConnectionError(f"synthetic redis error on {name}")
        return self.hashes.get(name, {}).get(key)

    def hmget(self, name: str, keys: List[str]) -> List[Any]:
        self.counts["hmget"] += 1
        if self.rtt_s:
            time.sleep(self.rtt_s)
        if self.fail_hash == name:
            raise ConnectionError(f"synthetic redis error on {name}")
        h = self.hashes.get(name, {})
        return [h.get(k) for k in keys]

    def hgetall(self, name: str) -> Dict[str, Any]:
        self.counts["hgetall"] += 1
        if self.rtt_s:
            time.sleep(self.rtt_s)
        if self.fail_hash == name:
            raise ConnectionError(f"synthetic redis error on {name}")
        return dict(self.hashes.get(name, {}))


def _build_synthetic_fixture(rtt_s: float = 0.0, **kwargs: Any) -> tuple[Dict[str, str], _CountingRedis]:
    catalog: Dict[str, str] = {}
    for i in range(50):
        catalog[f"Cloud {i:02d}"] = f"flops_official:openai/gpt-4o-{i}"
    # Add duplicate market_id with different owner prefix to verify deduplication & isolation
    catalog["Cloud Dup"] = "openai/gpt-4o-0"
    for i in range(15):
        catalog[f"Flops {i:02d}"] = f"flops/qwen3.5-{i}b"
    for i in range(10):
        catalog[f"SIWC {i:02d}"] = f"u_admin:siwc/gpt-5-{i}"
    for i in range(5):
        catalog[f"Codex {i:02d}"] = f"u_admin:codex/codex-{i}"

    r = _CountingRedis(rtt_s=rtt_s, **kwargs)
    r.kv["user:admin1"] = json.dumps({"id": "admin1", "username": "admin1"})

    vhash: Dict[str, Any] = {}
    for idx, mid in enumerate(catalog.values()):
        mkt = market_id_of(mid)
        if idx == 1:
            vhash[mkt] = "{bad-json"
        elif idx == 2:
            vhash[mkt] = json.dumps(["not-a-dict"])
        elif idx == 3:
            # legacy flat schema
            vhash[mkt] = json.dumps({"supports_image_understanding": True, "updated_at": "2026-01-01T00:00:00Z", "last_run_id": "leg1"})
        elif idx % 3 != 0:
            vhash[mkt] = json.dumps({
                "image_understanding": {"supports": idx % 2 == 0, "updated_at": "2026-12-01T00:00:00Z", "last_run_id": f"r{idx}"},
                "text_reading": {"supports": True, "updated_at": "2026-12-01T00:00:00Z", "last_run_id": f"r{idx}"},
                "thinking": {
                    "supports": idx % 4 == 0,
                    "updated_at": "2026-12-01T00:00:00Z",
                    "last_run_id": f"r{idx}",
                    "evidence": {"reasoning_summary_chars": 120, "encrypted_content_chars": 0},
                },
                "thinking_adaptive": {"supports": True, "updated_at": "2026-12-01T00:00:00Z", "last_run_id": f"r{idx}"},
                "thinking_disabled": {"supports": False, "updated_at": None, "last_run_id": None},
                "basic_text": {"supports": True, "updated_at": "2026-12-01T00:00:00Z", "last_run_id": f"r{idx}"},
            })
    r.hashes[vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH] = vhash

    mhash: Dict[str, Any] = {
        "flops/qwen3.5-0b": json.dumps({"num_ctx": 32768, "temperature": 0.6, "think_default": True}),
        "flops/qwen3.5-1b": "{corrupt",
        "openai/gpt-4o-0": json.dumps({"num_ctx": 65536, "temperature": None, "think_default": None}),
        "siwc/gpt-5-0": json.dumps({"num_ctx": 100000}),
        "codex/codex-0": json.dumps({"num_ctx": 150000}),
    }
    r.hashes[mrp.FLOPS_MODEL_RUNTIME_PARAMS_HASH] = mhash

    phash: Dict[str, Any] = {}
    for i in range(8):
        mkt = f"siwc/gpt-5-{i}"
        if i == 7:
            phash[mkt] = json.dumps({"market_id": mkt, "tokens": -5, "source": "platform_query", "queried_at": 1, "catalog_basis": pcw.CATALOG_BASIS})
        else:
            phash[mkt] = json.dumps({
                "market_id": mkt,
                "tokens": 272000 + i * 1000,
                "source": "platform_query",
                "is_fallback": True,
                "queried_at": 1764680000 + i,
                "catalog_basis": pcw.CATALOG_BASIS,
            })
    r.hashes[pcw.PLATFORM_CONTEXT_WINDOWS_HASH] = phash
    return catalog, r


def test_batch_helpers_differential_parity_and_error_semantics():
    catalog, r = _build_synthetic_fixture()
    mids = list(catalog.values()) + ["", "   "]

    with patch.object(redis_clients, "redis_client_user", r), \
         patch("agent.llm_system.siwc_tokens.model_input_window_info", return_value=None), \
         patch("agent.llm_system.codex_catalog.model_window_info", return_value=None), \
         patch("litellm.get_model_info", return_value={"max_input_tokens": 128000}):
        cw.MODEL_CONTEXT_CACHE.clear()
        expected_caps = {mid: vision_caps.get_model_vision_capabilities(mid) for mid in mids}
        expected_mrp = {mid: mrp.get_model_runtime_params(mid) for mid in mids}
        expected_pcw = {mid: pcw.get_platform_context_record(mid) for mid in mids}
        expected_cwi = {mid: cw.model_context_window_info(mid) for mid in mids}

        r.counts = {"hget": 0, "hmget": 0, "hgetall": 0}
        cw.MODEL_CONTEXT_CACHE.clear()
        caps_batch = vision_caps.get_model_vision_capabilities_batch(mids)
        mrp_batch = mrp.get_model_runtime_params_batch(mids)
        pcw_batch = pcw.get_platform_context_records_batch(mids)

        assert r.counts == {"hget": 0, "hmget": 3, "hgetall": 0}
        for mid in mids:
            mkt = market_id_of((mid or "").strip())
            assert caps_batch[mkt] == expected_caps[mid]
            if mkt:
                assert mrp_batch[mkt] == expected_mrp[mid]
            assert pcw_batch.get(market_id_of(mid)) == expected_pcw[mid]
            assert cw.model_context_window_info(
                mid, runtime_params_map=mrp_batch, platform_records_map=pcw_batch
            ) == expected_cwi[mid]
        # Zero additional Redis reads inside model_context_window_info when preloaded
        assert r.counts == {"hget": 0, "hmget": 3, "hgetall": 0}

    # Client without hmget falls back cleanly to hget with identical output
    _, r_no_hmget = _build_synthetic_fixture(support_hmget=False)
    with patch.object(redis_clients, "redis_client_user", r_no_hmget):
        assert vision_caps.get_model_vision_capabilities_batch(["flops_official:openai/gpt-4o-0"])["openai/gpt-4o-0"] == expected_caps["flops_official:openai/gpt-4o-0"]
        assert mrp.get_model_runtime_params_batch(["flops/qwen3.5-0b"])["flops/qwen3.5-0b"] == expected_mrp["flops/qwen3.5-0b"]
        assert pcw.get_platform_context_records_batch(["u_admin:siwc/gpt-5-1"])["siwc/gpt-5-1"] == expected_pcw["u_admin:siwc/gpt-5-1"]
        assert r_no_hmget.counts["hget"] == 3

    # Failure semantics: vision_caps raises on Redis connection error; mrp & pcw degrade safely
    _, r_fail_v = _build_synthetic_fixture(fail_hash=vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH)
    with patch.object(redis_clients, "redis_client_user", r_fail_v):
        with pytest.raises(ConnectionError):
            vision_caps.get_model_vision_capabilities_batch(["openai/gpt-4o-0"])

    _, r_fail_m = _build_synthetic_fixture(fail_hash=mrp.FLOPS_MODEL_RUNTIME_PARAMS_HASH)
    with patch.object(redis_clients, "redis_client_user", r_fail_m):
        res_m = mrp.get_model_runtime_params_batch(["flops/qwen3.5-0b"])
        assert res_m == {"flops/qwen3.5-0b": mrp.normalize_runtime_params({})}

    _, r_fail_p = _build_synthetic_fixture(fail_hash=pcw.PLATFORM_CONTEXT_WINDOWS_HASH)
    with patch.object(redis_clients, "redis_client_user", r_fail_p):
        res_p = pcw.get_platform_context_records_batch(["u_admin:siwc/gpt-5-1"])
        assert res_p == {"siwc/gpt-5-1": None}


def test_admin_vision_catalog_and_runtime_params_batch_and_event_loop():
    from subsystems.admin_system import api as admin_api

    catalog, r = _build_synthetic_fixture(rtt_s=0.01)

    class _FakeHub:
        def get_flops_model_union(self) -> List[str]:
            return [f"flops/qwen3.5-{i}b" for i in range(15)]

        def get_flops_model_context_length(self, market: str) -> Optional[int]:
            return 40960 if market.endswith("2b") else None

    async def _run() -> None:
        # Compute legacy expected model rows first (with 0 RTT)
        _, r_ref = _build_synthetic_fixture(rtt_s=0.0)
        with patch.object(redis_clients, "redis_client_user", r_ref), \
             patch("agent.llm_system.model_config._resource_node_hub", _FakeHub()), \
             patch("agent.llm_system.siwc_tokens.model_input_window_info", return_value=None), \
             patch("agent.llm_system.codex_catalog.model_window_info", return_value=None), \
             patch("litellm.get_model_info", return_value={"max_input_tokens": 128000}):
            cw.MODEL_CONTEXT_CACHE.clear()
            expected_models = []
            for lab, mid in sorted(catalog.items(), key=lambda x: (market_id_of(str(x[1])).lower(), str(x[0]).lower())):
                caps = vision_caps.get_model_vision_capabilities(mid)
                iu, tr, th, ta, td, bt = (
                    caps["image_understanding"], caps["text_reading"], caps["thinking"],
                    caps["thinking_adaptive"], caps["thinking_disabled"], caps["basic_text"],
                )
                expected_models.append({
                    "label": lab,
                    "model_id": mid,
                    "platform_context_window": pcw.get_platform_context_record(mid),
                    "context_window_info": cw.model_context_window_info(mid),
                    "supports_image_understanding": bool(iu.get("supports")),
                    "image_understanding_updated_at": iu.get("updated_at"),
                    "image_understanding_last_run_id": iu.get("last_run_id"),
                    "supports_text_reading": bool(tr.get("supports")),
                    "text_reading_updated_at": tr.get("updated_at"),
                    "text_reading_last_run_id": tr.get("last_run_id"),
                    "supports_thinking": bool(th.get("supports")),
                    "thinking_updated_at": th.get("updated_at"),
                    "thinking_last_run_id": th.get("last_run_id"),
                    "thinking_evidence": th.get("evidence"),
                    "supports_thinking_adaptive": bool(ta.get("supports")),
                    "thinking_adaptive_updated_at": ta.get("updated_at"),
                    "thinking_adaptive_last_run_id": ta.get("last_run_id"),
                    "thinking_adaptive_unsupported": bool(ta.get("unsupported")),
                    "supports_thinking_disabled": bool(td.get("supports")),
                    "thinking_disabled_updated_at": td.get("updated_at"),
                    "thinking_disabled_last_run_id": td.get("last_run_id"),
                    "supports_basic_text": bool(bt.get("supports")),
                    "basic_text_updated_at": bt.get("updated_at"),
                    "basic_text_last_run_id": bt.get("last_run_id"),
                    "supported_thinking_strengths": [],
                })
            expected_mrp_rows = [
                {
                    "market_id": mid,
                    "node_reported_context_length": 40960 if mid.endswith("2b") else None,
                    "effective_max_input_tokens": cw.model_context_window_info(mid)["tokens"],
                    "params": mrp.list_model_runtime_params().get(mid) or mrp.normalize_runtime_params({}),
                }
                for mid in _FakeHub().get_flops_model_union()
            ]

        # Wire minimal admin_api globals for isolated endpoint calls (no prod deps)
        injected = {
            "redis_client_user": r,
            "ADMIN_USER_IDS": {"admin1"},
            "resource_node_hub": _FakeHub(),
            "build_all_models_catalog_map": lambda: dict(catalog),
            "_admin_subscription_catalog": lambda _uid: {},
            "filter_ui_hidden_models": lambda c: c,
            "_get_model_vision_capabilities": vision_caps.get_model_vision_capabilities,
            "supported_strengths_for_model": lambda _mid: [],
            "_vision_test_source_block": lambda _uid: {},
            "FLOPS_ADMIN_VISION_TEST_IMAGE_URL": "http://img/1",
            "FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL": "http://img/2",
            "FLOPS_VISION_TEST_JUDGE_MODEL": "judge",
            "FLOPS_VISION_TEST_USER_PROMPT": "p1",
            "FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT": "p2",
            "FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT": "p3",
            "FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT": "p4",
            "FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT": "p5",
        }
        saved = {k: admin_api.__dict__.get(k, _SENTINEL) for k in injected}
        try:
            admin_api.__dict__.update(injected)
            with patch.object(redis_clients, "redis_client_user", r), \
                 patch("agent.llm_system.model_config._resource_node_hub", _FakeHub()), \
                 patch("agent.llm_system.siwc_tokens.model_input_window_info", return_value=None), \
                 patch("agent.llm_system.siwc_tokens.get_public_status", return_value={"connected": False}), \
                 patch("agent.llm_system.codex_catalog.model_window_info", return_value=None), \
                 patch("litellm.get_model_info", return_value={"max_input_tokens": 128000}):
                # 1) admin_vision_test_catalog: 3 HMGETs total + event loop remains responsive
                cw.MODEL_CONTEXT_CACHE.clear()
                r.counts = {"hget": 0, "hmget": 0, "hgetall": 0}
                ticks = 0

                async def ticker(stop: asyncio.Event) -> None:
                    nonlocal ticks
                    while not stop.is_set():
                        ticks += 1
                        await asyncio.sleep(0.005)

                stop_ev = asyncio.Event()
                t_task = asyncio.create_task(ticker(stop_ev))
                res_cat = await admin_api.admin_vision_test_catalog(user_id="admin1")
                stop_ev.set()
                await t_task

                assert res_cat["models"] == expected_models
                assert r.counts == {"hget": 0, "hmget": 3, "hgetall": 0}
                assert ticks >= 2, f"event loop blocked during admin_vision_test_catalog (ticks={ticks})"

                # 2) admin_list_model_runtime_params: 1 HGETALL + 0 HGETs + event loop responsive
                r.counts = {"hget": 0, "hmget": 0, "hgetall": 0}
                ticks2 = 0
                stop_ev2 = asyncio.Event()

                async def ticker2(stop: asyncio.Event) -> None:
                    nonlocal ticks2
                    while not stop.is_set():
                        ticks2 += 1
                        await asyncio.sleep(0.003)

                t_task2 = asyncio.create_task(ticker2(stop_ev2))
                res_mrp = await admin_api.admin_list_model_runtime_params(user_id="admin1")
                stop_ev2.set()
                await t_task2

                assert res_mrp["models"] == expected_mrp_rows
                assert r.counts == {"hget": 0, "hmget": 0, "hgetall": 1}
                assert ticks2 >= 1

                # 3) Custom injected _get_model_vision_capabilities test double still works
                custom_calls = 0

                def custom_caps(mid: str) -> Dict[str, Any]:
                    nonlocal custom_calls
                    custom_calls += 1
                    return vision_caps.get_model_vision_capabilities(mid)

                admin_api.__dict__["_get_model_vision_capabilities"] = custom_caps
                res_custom = await admin_api.admin_vision_test_catalog(user_id="admin1")
                assert custom_calls == len(catalog)
                assert res_custom["models"] == expected_models
        finally:
            for k, v in saved.items():
                if v is _SENTINEL:
                    admin_api.__dict__.pop(k, None)
                else:
                    admin_api.__dict__[k] = v

    asyncio.run(_run())


_SENTINEL = object()
