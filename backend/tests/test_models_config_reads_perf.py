"""Differential parity, Redis HMGET batching & concurrent-update tests for Rounds 63–64:
- get_model_config_payload (backend/agent/llm_system/model_config.py)
- GET /api/models/config (backend/agent/llm_system/api.py — kept on original synchronous boundary)
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from agent.llm_system import (
    api as llm_api,
    context_window as cw,
    model_config as mc,
    model_runtime_params as mrp,
    platform_context_windows as pcw,
    vision_caps,
)
from infra import redis_clients


class _SynthRedis:
    def __init__(self, *, rtt_s: float = 0.0, fail_hash: Optional[str] = None):
        self.rtt_s = rtt_s
        self.fail_hash = fail_hash
        self.kv: Dict[str, Any] = {}
        self.hashes: Dict[str, Dict[str, Any]] = {}
        self.counts: Dict[str, int] = {"get": 0, "exists": 0, "hget": 0, "hmget": 0, "hgetall": 0}

    def _tick(self, op: str) -> None:
        self.counts[op] += 1
        if self.rtt_s:
            time.sleep(self.rtt_s)

    def exists(self, key: str) -> int:
        self._tick("exists")
        return 1 if key in self.kv else 0

    def get(self, key: str) -> Any:
        self._tick("get")
        return self.kv.get(key)

    def hget(self, name: str, key: str) -> Any:
        self._tick("hget")
        if self.fail_hash == name:
            raise ConnectionError(f"synthetic redis error on {name}")
        return self.hashes.get(name, {}).get(key)

    def hmget(self, name: str, keys: List[str]) -> List[Any]:
        self._tick("hmget")
        if self.fail_hash == name:
            raise ConnectionError(f"synthetic redis error on {name}")
        h = self.hashes.get(name, {})
        return [h.get(k) for k in keys]

    def hgetall(self, name: str) -> Dict[str, Any]:
        self._tick("hgetall")
        if self.fail_hash == name:
            raise ConnectionError(f"synthetic redis error on {name}")
        return dict(self.hashes.get(name, {}))


def _make_catalog_and_redis(*, include_siwc: bool = True, rtt_s: float = 0.0, fail_hash: Optional[str] = None) -> tuple[Dict[str, str], _SynthRedis]:
    catalog: Dict[str, str] = {}
    for i in range(50):
        catalog[f"Cloud {i:02d}"] = f"flops_official:openai/gpt-4o-{i}"
    catalog["Cloud Alias"] = "openai/gpt-4o-0"
    for i in range(15):
        catalog[f"Flops {i:02d}"] = f"flops/qwen3.5-{i}b"
    if include_siwc:
        for i in range(10):
            catalog[f"SIWC {i:02d}"] = f"u_synth:siwc/gpt-5-{i}"
    for i in range(5):
        catalog[f"Codex {i:02d}"] = f"u_synth:codex/codex-{i}"

    r = _SynthRedis(rtt_s=rtt_s, fail_hash=fail_hash)
    r.hashes[mrp.FLOPS_MODEL_RUNTIME_PARAMS_HASH] = {
        "flops/qwen3.5-0b": json.dumps({"num_ctx": 32768, "temperature": 0.6}),
        "flops/qwen3.5-1b": "{bad-json",
        "openai/gpt-4o-0": json.dumps({"num_ctx": 65536}),
        "siwc/gpt-5-0": json.dumps({"num_ctx": 110000}),
        "codex/codex-0": json.dumps({"num_ctx": 150000}),
    }
    r.hashes[pcw.PLATFORM_CONTEXT_WINDOWS_HASH] = {
        f"siwc/gpt-5-{i}": json.dumps({
            "market_id": f"siwc/gpt-5-{i}",
            "tokens": 272000 + i * 1000,
            "source": "platform_query",
            "is_fallback": True,
            "queried_at": 1764680000 + i,
            "catalog_basis": pcw.CATALOG_BASIS,
        })
        for i in range(8)
    }
    r.hashes[vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH] = {
        "openai/gpt-4o-0": json.dumps({"basic_text": {"supports": True}}),
    }
    return catalog, r


def _patch_env(catalog: Dict[str, str], r: _SynthRedis):
    return (
        patch.object(redis_clients, "redis_client_user", r),
        patch.object(mc, "build_user_catalog_map", return_value=dict(catalog)),
        patch.object(mc, "get_flops_online_model_ids", return_value=[f"flops/qwen3.5-{i}b" for i in range(15)]),
        patch.object(mc, "_supported_thinking_strengths", return_value=[]),
        patch.object(mc.user_provider_keys, "get_provider_key_status", return_value={}),
        patch.object(mc.user_provider_keys, "get_configured_providers", return_value=[]),
        patch.object(mc.siwc_tokens, "get_public_status", return_value={"connected": True}),
        patch.object(mc.siwc_tokens, "has_user_siwc", return_value=True),
        patch.object(mc.siwc_tokens, "model_input_window_info", return_value=None),
        patch.object(mc.codex_catalog, "has_connection", return_value=True),
        patch.object(mc.codex_catalog, "model_window_info", return_value=None),
        patch.object(mc.official_subscription, "get_user_tier", return_value=mc.official_subscription.TIER_NONE),
        patch.object(mc.official_subscription, "is_subscribed", return_value=False),
        patch.object(mc.official_subscription, "get_user_package_market_ids", return_value=[]),
        patch.object(mc.x_research, "get_config", return_value={}),
        patch("litellm.get_model_info", return_value={"max_input_tokens": 128000}),
    )


def test_models_config_payload_differential_parity_and_hmget_batching():
    catalog, r = _make_catalog_and_redis(include_siwc=True)
    with patch.object(redis_clients, "redis_client_user", r), \
         patch.object(mc.siwc_tokens, "model_input_window_info", return_value=None), \
         patch.object(mc.codex_catalog, "model_window_info", return_value=None), \
         patch("litellm.get_model_info", return_value={"max_input_tokens": 128000}):
        cw.MODEL_CONTEXT_CACHE.clear()
        expected_cwi = {mid: cw.model_context_window_info(mid) for mid in set(catalog.values())}

    r.counts = {"get": 0, "exists": 0, "hget": 0, "hmget": 0, "hgetall": 0}
    cw.MODEL_CONTEXT_CACHE.clear()
    patches = _patch_env(catalog, r)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6], patches[7], \
         patches[8], patches[9], patches[10], patches[11], patches[12], patches[13], patches[14], patches[15]:
        payload = mc.get_model_config_payload("u_synth")

    assert payload["model_context_window_info"] == expected_cwi
    # Zero per-model HGETs; exactly 2 batched HMGETs (runtime_params + platform_context_queries)
    assert r.counts["hget"] == 0
    assert r.counts["hmget"] == 2
    assert r.counts["hgetall"] == 1
    assert payload["model_context_windows"]["siwc/gpt-5-0"] == 110000
    assert payload["model_context_windows"]["siwc/gpt-5-1"] == 273000

    # Without SIWC models: only 1 HMGET (skips platform_context_queries completely)
    cat_no_siwc, r2 = _make_catalog_and_redis(include_siwc=False)
    cw.MODEL_CONTEXT_CACHE.clear()
    p2 = _patch_env(cat_no_siwc, r2)
    with p2[0], p2[1], p2[2], p2[3], p2[4], p2[5], p2[6], p2[7], \
         p2[8], p2[9], p2[10], p2[11], p2[12], p2[13], p2[14], p2[15]:
        payload2 = mc.get_model_config_payload("u_synth")
    assert r2.counts["hget"] == 0
    assert r2.counts["hmget"] == 1
    assert payload2["model_context_windows"] == {}


def test_models_config_updates_errors_monkeypatch_and_boundary():
    catalog, r = _make_catalog_and_redis(include_siwc=True, rtt_s=0.0)

    async def _run() -> None:
        p = _patch_env(catalog, r)
        with p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], \
             p[8], p[9], p[10], p[11], p[12], p[13], p[14], p[15]:
            # 1) GET /api/models/config stays on the caller's thread (no thread-boundary shift for credential helpers)
            import threading
            caller_tid = threading.get_ident()
            observed_tids: List[int] = []
            orig_build = mc.build_user_catalog_map

            def _record_tid(uid: str) -> Dict[str, str]:
                observed_tids.append(threading.get_ident())
                return orig_build(uid)

            cw.MODEL_CONTEXT_CACHE.clear()
            with patch.object(mc, "build_user_catalog_map", side_effect=_record_tid):
                res1 = await llm_api.get_model_config(user_id="u_synth")
            assert observed_tids and all(tid == caller_tid for tid in observed_tids)
            assert res1["model_context_window_info"]["flops/qwen3.5-0b"]["tokens"] == 32768
            assert res1["model_context_window_info"]["u_synth:siwc/gpt-5-1"]["tokens"] == 273000

            # 2) Live config updates are immediately visible on next request (zero stale cache)
            r.hashes[mrp.FLOPS_MODEL_RUNTIME_PARAMS_HASH]["flops/qwen3.5-0b"] = json.dumps({"num_ctx": 49152})
            r.hashes[pcw.PLATFORM_CONTEXT_WINDOWS_HASH]["siwc/gpt-5-1"] = json.dumps({
                "market_id": "siwc/gpt-5-1", "tokens": 400000, "source": "platform_query",
                "queried_at": 1764680999, "catalog_basis": pcw.CATALOG_BASIS,
            })
            res2 = await llm_api.get_model_config(user_id="u_synth")
            assert res2["model_context_window_info"]["flops/qwen3.5-0b"]["tokens"] == 49152
            assert res2["model_context_window_info"]["u_synth:siwc/gpt-5-1"]["tokens"] == 400000
            # Shared single-model call agrees verbatim
            assert res2["model_context_window_info"]["flops/qwen3.5-0b"] == cw.model_context_window_info("flops/qwen3.5-0b")
            assert res2["model_context_window_info"]["u_synth:siwc/gpt-5-1"] == cw.model_context_window_info("u_synth:siwc/gpt-5-1")

            # 3) Monkeypatched 1-arg model_context_window_info stays compatible
            calls = 0

            def fake_cwi(mid: str) -> cw.ContextWindowInfo:
                nonlocal calls
                calls += 1
                return cw.window_info(99999, "manual")

            with patch.object(mc, "model_context_window_info", side_effect=fake_cwi):
                res_mp = await llm_api.get_model_config(user_id="u_synth")
            assert calls == len(set(catalog.values()))
            assert res_mp["model_context_window_info"]["flops/qwen3.5-0b"]["tokens"] == 99999

    asyncio.run(_run())

    # 4) Redis failure on runtime_params/platform_context degrades cleanly to fallback
    cat_f, rf = _make_catalog_and_redis(include_siwc=True, fail_hash=mrp.FLOPS_MODEL_RUNTIME_PARAMS_HASH)
    cw.MODEL_CONTEXT_CACHE.clear()
    pf = _patch_env(cat_f, rf)
    with pf[0], pf[1], pf[2], pf[3], pf[4], pf[5], pf[6], pf[7], \
         pf[8], pf[9], pf[10], pf[11], pf[12], pf[13], pf[14], pf[15]:
        res_fail = mc.get_model_config_payload("u_synth")
    assert res_fail["model_context_window_info"]["flops/qwen3.5-0b"]["source"] != "admin"
    assert res_fail["model_context_window_info"]["u_synth:siwc/gpt-5-1"]["tokens"] == 273000
