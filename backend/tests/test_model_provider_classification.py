"""Tests for server-authoritative model -> provider classification (`model_provider_keys`)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict

import pytest
import redis

from agent.llm_system import (
    api as llm_api,
    codex_catalog,
    data as credential_data,
    model_config as mc,
    official_subscription,
    siwc_tokens,
    user_provider_keys,
)
from agent.llm_system.model_identity import OFFICIAL_OWNER


@pytest.fixture(autouse=True)
def isolated_user_redis(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    sock = getattr(pytestconfig, "_flops_test_redis_socket", None)
    assert sock, "root conftest must provide isolated test Redis socket"
    client = redis.Redis(unix_socket_path=sock, db=7)
    monkeypatch.setattr(user_provider_keys.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(credential_data.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(mc.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(official_subscription.redis_clients, "redis_client_user", client)
    yield client
    client.close()


def test_get_model_provider_key_preserves_owner_resource_dynamic_and_legacy_semantics(
    monkeypatch: pytest.MonkeyPatch,
):
    # Resource nodes always map to flops (regardless of owner)
    assert mc.get_model_provider_key("flops/qwen3.5:35b") == "flops"
    assert mc.get_model_provider_key(f"{OFFICIAL_OWNER}:flops/qwen3.5:35b") == "flops"
    assert mc.get_model_provider_key("alice:flops/qwen3.5:35b") == "flops"

    # Official owner maps to official even for BYOK / OAuth market prefixes
    assert mc.get_model_provider_key(f"{OFFICIAL_OWNER}:deepseek/deepseek-v4-pro") == "official"
    assert mc.get_model_provider_key(f"{OFFICIAL_OWNER}:openai/gpt-6.2-sol") == "official"
    assert mc.get_model_provider_key(f"{OFFICIAL_OWNER}:siwc/gpt-6.1-sol") == "official"
    assert mc.get_model_provider_key(f"{OFFICIAL_OWNER}:codex/gpt-6.2-astra") == "official"

    # User-owned BYOK & dynamic OAuth providers
    assert mc.get_model_provider_key("alice:deepseek/deepseek-v4-pro") == "deepseek"
    assert mc.get_model_provider_key("alice:openai/gpt-6.2-sol") == "openai"
    assert mc.get_model_provider_key("alice:openrouter/openai/gpt-5.4") == "openrouter"
    assert mc.get_model_provider_key("alice:bailianplan/qwen3.6-flash") == "bailianplan"
    assert mc.get_model_provider_key("alice:siwc/gpt-6.1-sol") == "siwc"
    assert mc.get_model_provider_key("alice:codex/gpt-6.2-astra") == "codex"

    # Synthetic / specialist / unknown / malformed IDs must never spoof official or chat providers
    assert mc.get_model_provider_key("alice:official/spoof") == "other"
    assert mc.get_model_provider_key("alice:other/spoof") == "other"
    assert mc.get_model_provider_key("alice:xai/grok-4.7") == "other"
    assert mc.get_model_provider_key("alice:unknown-future/model-1") == "other"
    assert mc.get_model_provider_key("") == "other"

    # Dynamic future specialist provider declaring `purposes` is excluded automatically (aligned with Web/Desktop)
    monkeypatch.setattr(mc, "_PROVIDER_ALLOWLIST_KEY_SET", mc._PROVIDER_ALLOWLIST_KEY_SET | {"voyage_spec"})
    monkeypatch.setattr(
        mc,
        "PROVIDER_ALLOWLIST_CATALOG",
        [*mc.PROVIDER_ALLOWLIST_CATALOG, {"key": "voyage_spec", "label": "Voyage", "purposes": ["embeddings"]}],
    )
    assert mc.get_model_provider_key("alice:voyage_spec/embed-1") == "other"


def test_payload_emits_authoritative_model_provider_keys_across_all_6_api_endpoints_and_isolates_users(
    monkeypatch: pytest.MonkeyPatch, isolated_user_redis: redis.Redis
):
    uid_a = "test-provider-map-alice"
    uid_b = "test-provider-map-bob"
    user_provider_keys.set_user_provider_key(uid_a, "openai", "sk-test-openai-alice")
    user_provider_keys.set_user_provider_key(uid_a, "boundlessai", "sk-test-boundless-alice")
    user_provider_keys.set_user_provider_key(uid_b, "deepseek", "sk-test-deepseek-bob")

    monkeypatch.setattr(official_subscription, "get_user_tier", lambda u: official_subscription.TIER_SHAREHOLDER if u == uid_a else official_subscription.TIER_NONE)
    monkeypatch.setattr(official_subscription, "is_subscribed", lambda u: u == uid_a)
    monkeypatch.setattr(
        official_subscription,
        "get_user_package_market_ids",
        lambda u: ["deepseek/deepseek-v4-pro"] if u == uid_a else [],
    )
    monkeypatch.setattr(mc, "get_flops_online_model_ids", lambda: ["flops/qwen3.5:35b"])
    monkeypatch.setattr(siwc_tokens, "has_user_siwc", lambda u: u == uid_a)
    monkeypatch.setattr(siwc_tokens, "get_public_status", lambda u: {"connected": u == uid_a})
    monkeypatch.setattr(
        siwc_tokens,
        "get_user_siwc_models",
        lambda u: [{"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol"}] if u == uid_a else [],
    )
    monkeypatch.setattr(codex_catalog, "has_connection", lambda u: u == uid_a)
    monkeypatch.setattr(
        codex_catalog,
        "cached_models",
        lambda u: [{"slug": "gpt-6.2-astra", "display_name": "Codex Astra"}] if u == uid_a else [],
    )

    conv_id = "conv-provider-map-1"
    isolated_user_redis.set(
        f"conversation:{uid_a}:{conv_id}",
        json.dumps({"id": conv_id, "user_id": uid_a, "model": f"{uid_a}:openai/gpt-6.2-sol"}),
    )

    try:
        # 1) GET /api/models/config
        cfg_a = asyncio.run(llm_api.get_model_config(user_id=uid_a))
        cfg_b = asyncio.run(llm_api.get_model_config(user_id=uid_b))
        map_a: Dict[str, str] = cfg_a["model_provider_keys"]
        map_b: Dict[str, str] = cfg_b["model_provider_keys"]

        for mid in (
            *cfg_a["all_models"].values(),
            *cfg_a["available_models"].values(),
            *cfg_a["allowlist_ids"],
            *cfg_a["new_package_models"],
            *cfg_a["flops_online_model_ids"],
        ):
            assert mid in map_a
        if cfg_a["selected_model"]:
            assert cfg_a["selected_model"] in map_a
        if cfg_a["default_model"]:
            assert cfg_a["default_model"] in map_a

        # Same market ID under official vs BYOK owner resolves distinctly without altering model identity.
        assert map_a[f"{OFFICIAL_OWNER}:deepseek/deepseek-v4-pro"] == "official"
        assert map_a[f"{uid_a}:deepseek/deepseek-v4-pro"] == "deepseek"
        assert map_a[f"{uid_a}:openai/gpt-6.2-sol"] == "openai"
        assert map_a["flops/qwen3.5:35b"] == "flops"
        assert map_a[f"{OFFICIAL_OWNER}:flops/qwen3.5:35b"] == "flops"
        assert map_a[f"{uid_a}:siwc/gpt-6.1-sol"] == "siwc"
        assert map_a[f"{uid_a}:codex/gpt-6.2-astra"] == "codex"

        # Two-user tenant isolation: alice never sees bob's models and vice versa.
        assert not any(k.startswith(f"{uid_b}:") for k in map_a)
        assert not any(k.startswith(f"{uid_a}:") for k in map_b)
        assert map_b[f"{uid_b}:deepseek/deepseek-v4-pro"] == "deepseek"

        # 2) POST /api/models/provider_allowlist
        pa_res = asyncio.run(llm_api.set_provider_allowlist({"providers": ["official", "openai", "boundlessai"]}, uid_a))
        assert pa_res["model_provider_keys"][f"{uid_a}:openai/gpt-6.2-sol"] == "openai"

        # 3) POST /api/models/allowlist (including historical/deprecated model still in saved allowlist)
        legacy_mid = f"{uid_a}:bailianplan/qwen3.6-flash"
        al_res = asyncio.run(
            llm_api.set_model_allowlist(
                {"model_ids": [f"{uid_a}:openai/gpt-6.2-sol", f"{uid_a}:boundlessai/minimax-m2"]},
                uid_a,
            )
        )
        assert al_res["model_provider_keys"][f"{uid_a}:openai/gpt-6.2-sol"] == "openai"
        # Simulate a legacy saved allowlist ID (bailianplan) preserved in Redis:
        isolated_user_redis.set(
            f"user_model_allowlist:{uid_a}",
            json.dumps([f"{uid_a}:openai/gpt-6.2-sol", legacy_mid]),
        )
        # Ensure bailianplan in allowlist is classified as 'bailianplan' when returned in allowlist_ids
        assert mc.build_model_provider_keys_map([legacy_mid])[legacy_mid] == "bailianplan"
        # Restore valid allowlist including boundlessai for conversation_id select test
        hidden_boundless = next(
            mid for mid in mc.build_user_catalog_map(uid_a).values() if mid.startswith(f"{uid_a}:boundlessai/")
        )
        asyncio.run(
            llm_api.set_model_allowlist(
                {"model_ids": [f"{uid_a}:openai/gpt-6.2-sol", hidden_boundless]},
                uid_a,
            )
        )

        # 4) POST /api/models/select (user default AND conversation_id with UI-hidden boundlessai model)
        sel_default = asyncio.run(llm_api.set_model_config({"model": f"{uid_a}:openai/gpt-6.2-sol"}, uid_a))
        assert sel_default["selected_model"] == f"{uid_a}:openai/gpt-6.2-sol"
        assert sel_default["model_provider_keys"][f"{uid_a}:openai/gpt-6.2-sol"] == "openai"

        sel_conv = asyncio.run(
            llm_api.set_model_config({"conversation_id": conv_id, "model": hidden_boundless}, uid_a)
        )
        assert sel_conv["conversation_model"] == hidden_boundless
        assert sel_conv["model_provider_keys"][hidden_boundless] == "boundlessai"

        # 5) POST /api/models/provider_key
        pk_res = asyncio.run(llm_api.set_provider_key({"provider": "deepseek", "api_key": "sk-ds-alice"}, uid_a))
        assert pk_res["model_provider_keys"][f"{uid_a}:deepseek/deepseek-v4-pro"] == "deepseek"

        # 6) POST /api/models/specialist_config
        spec_res = asyncio.run(llm_api.set_specialist_config({"purpose": "x_research", "enabled": False}, uid_a))
        assert spec_res["model_provider_keys"][f"{uid_a}:openai/gpt-6.2-sol"] == "openai"
    finally:
        for u in (uid_a, uid_b):
            for p in ("openai", "deepseek", "boundlessai"):
                user_provider_keys.delete_user_provider_key(u, p)
            isolated_user_redis.delete(
                f"user_model_allowlist:{u}",
                f"user_provider_allowlist:{u}",
                f"user_model_pref:{u}",
            )
        isolated_user_redis.delete(f"conversation:{uid_a}:{conv_id}")


def test_new_server_registered_provider_classifies_without_extra_client_prefixes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Adding a brand-new provider to the server catalog automatically classifies its models
    into `model_provider_keys` instead of falling back to `other`."""
    uid = "test-new-provider-user"
    new_key = "acmecloud"
    new_market = f"{new_key}/nova-9"
    new_owned = f"{uid}:{new_market}"
    new_official = f"{OFFICIAL_OWNER}:{new_market}"
    extra_pkg_model = f"{OFFICIAL_OWNER}:{new_key}/nova-mini"

    monkeypatch.setattr(mc, "_PROVIDER_ALLOWLIST_KEY_SET", mc._PROVIDER_ALLOWLIST_KEY_SET | {new_key})
    monkeypatch.setattr(
        mc,
        "PROVIDER_ALLOWLIST_CATALOG",
        [*mc.PROVIDER_ALLOWLIST_CATALOG[:-1], {"key": new_key, "label": "Acme Cloud"}, mc.PROVIDER_ALLOWLIST_CATALOG[-1]],
    )
    monkeypatch.setattr(
        mc,
        "build_user_catalog_map",
        lambda _u: {
            "订阅 · Acme Nova 9": new_official,
            "Acme Nova 9": new_owned,
            "本地节点 · Qwen": "flops/qwen3.5:35b",
        },
    )
    monkeypatch.setattr(mc, "get_new_package_models", lambda _u: [extra_pkg_model])
    monkeypatch.setattr(mc, "get_flops_online_model_ids", lambda: ["flops/qwen3.5:35b"])
    monkeypatch.setattr(official_subscription, "is_subscribed", lambda _u: False)
    monkeypatch.setattr(official_subscription, "get_user_tier", lambda _u: official_subscription.TIER_NONE)
    monkeypatch.setattr(official_subscription, "get_user_package_market_ids", lambda _u: [])

    payload: Dict[str, Any] = mc.get_model_config_payload(uid)
    assert payload["model_provider_keys"][new_owned] == new_key
    assert payload["model_provider_keys"][new_official] == "official"
    assert payload["model_provider_keys"][extra_pkg_model] == "official"
    assert payload["model_provider_keys"]["flops/qwen3.5:35b"] == "flops"
    assert any(entry["key"] == new_key and entry["label"] == "Acme Cloud" for entry in payload["allowlist_provider_catalog"])
