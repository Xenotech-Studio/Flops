"""OpenAI 官方 API 纯 BYOK 端到端隔离回归测试（不发起真实网络/付费请求）。"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncGenerator, Dict, List
from unittest.mock import MagicMock

import pytest
import redis
from fastapi import HTTPException

from agent.conversation_system import (
    flops_runner,
    reply_recommendations,
    smart_summary,
    title_agent,
)
from agent.llm_system import (
    api,
    auxiliary_model as aux,
    data as credential_data,
    model_config as catalog,
    official_subscription,
    openai_responses,
    reasoning_wire,
    responses_backend,
    responses_metadata,
    stream_chunks,
    user_provider_keys,
    vision_caps,
    wire_prep,
)
from agent.llm_system.model_identity import OFFICIAL_OWNER, market_id_of
from agent.llm_system.proxy_config import llm_model_needs_proxy, llm_proxy_env_for_model
from agent.llm_system.thinking_config import (
    _detect_thinking_profile,
    _thinking_kwargs,
    default_thinking_strength_for_model,
    supported_strengths_for_model,
    thinking_kwargs_smart,
)
from agent.tools import memory_recall
from agent.tools.sensitive import review as sensitive_review
from agent.usage_system.metering import stream_extra_kwargs_for_usage
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)
from subsystems.admin_system import llm_probe

OPENAI_MODELS = [
    (
        "OpenAI · GPT-6.3 Astra",
        "gpt-6.3-astra",
        {"input": 8.00, "output": 40.00},
        922_000,
        ["low", "medium", "high", "xhigh", "max"],
    ),
    (
        "OpenAI · GPT-6.2 Sol",
        "gpt-6.2-sol",
        {"input": 2.00, "output": 10.00},
        922_000,
        ["low", "medium", "high", "xhigh", "max"],
    ),
    (
        "OpenAI · GPT-6.1 Terra",
        "gpt-6.1-terra",
        {"input": 1.00, "output": 5.00},
        922_000,
        ["disabled", "low", "medium", "high", "xhigh", "max"],
    ),
    (
        "OpenAI · GPT-6 Luna",
        "gpt-6-luna",
        {"input": 0.10, "output": 0.50},
        922_000,
        ["disabled", "low", "medium", "high", "xhigh", "max"],
    ),
]


@pytest.fixture(autouse=True)
def isolated_user_redis(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    sock = getattr(pytestconfig, "_flops_test_redis_socket", None)
    assert sock, "root conftest must provide isolated test Redis socket"
    client = redis.Redis(unix_socket_path=sock, db=7)
    monkeypatch.setattr(user_provider_keys.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(credential_data.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(catalog.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(official_subscription.redis_clients, "redis_client_user", client)
    monkeypatch.setattr(vision_caps.redis_clients, "redis_client_user", client)
    yield client
    client.close()


@pytest.mark.parametrize("label,slug,price,window,strengths", OPENAI_MODELS)
def test_openai_catalog_routing_window_pricing_and_thinking(
    label: str, slug: str, price: Dict[str, float], window: int, strengths: List[str]
):
    uid = "test-openai-catalog"
    market = f"openai/{slug}"
    owned = f"{uid}:{market}"
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-test-openai-only")
    try:
        assert catalog.AVAILABLE_LITELLM_MODEL_MAP[label] == market
        assert market_id_of(owned) == market
        assert aux._route_segment(market) == "openai"
        assert aux.get_provider_from_model(owned) == "openai"
        assert catalog._get_allowlist_provider_key(owned) == "openai"
        assert catalog._get_allowlist_provider_key(f"{OFFICIAL_OWNER}:{market}") == "official"
        assert catalog.MODEL_PRICE_REFERENCE[market] == price
        assert catalog.manual_context_window(owned) == window
        assert market not in catalog.DEFAULT_MODEL_ALLOWLIST_IDS
        assert market not in official_subscription.SHAREHOLDER_PACKAGE_MARKET_IDS
        assert market not in official_subscription.FOUNDER_PACKAGE_MARKET_IDS

        # Routing is strictly OpenAI Responses-only; proxy is handled by httpx(use_proxy=True, trust_env=False)
        # without mutating process-wide HTTP(S)_PROXY env.
        lm_model, kwargs = aux.get_litellm_model_and_kwargs(owned)
        assert lm_model == market
        assert kwargs == {
            "api_key": "sk-test-openai-only",
            "api_base": openai_responses.OPENAI_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: openai_responses.OPENAI_BACKEND,
        }
        assert openai_responses.OPENAI_BACKEND_CONFIG.use_proxy is True
        assert openai_responses.OPENAI_BACKEND_CONFIG.chat_fallback_ok is False
        assert openai_responses.OPENAI_BACKEND_CONFIG.preserve_response_items is True
        assert llm_model_needs_proxy(owned) is False
        with llm_proxy_env_for_model(owned):
            assert os.environ.get("HTTPS_PROXY") in (None, "")
        assert not wire_prep._model_requires_base64_image(owned)
        assert reasoning_wire.reasoning_history_policy_for_model(owned) == "omit"
        assert stream_extra_kwargs_for_usage(owned) == {"stream_options": {"include_usage": True}}
        assert aux.temperature_kwargs(lm_model, 0) == {}

        # Thinking profiles match official capabilities and Web/Desktop picker strengths.
        assert _detect_thinking_profile(owned) == "openai_direct_effort"
        assert supported_strengths_for_model(owned) == strengths
        assert supported_strengths_for_model(market) == strengths
        assert "minimal" not in strengths
        assert default_thinking_strength_for_model(owned) == "medium"
        assert thinking_kwargs_smart(owned, user_strength="high") == {
            "reasoning_effort": "high",
            "drop_params": True,
        }
        if "disabled" in strengths:
            assert thinking_kwargs_smart(owned, user_strength="disabled") == {"reasoning_effort": "none"}
        else:
            # Models that reject effort=none must safely fall back to default medium.
            assert thinking_kwargs_smart(owned, user_strength="disabled") == {
                "reasoning_effort": "medium",
                "drop_params": True,
            }
        # OpenRouter OpenAI path stays distinct and untouched.
        assert catalog._get_allowlist_provider_key(f"{uid}:openrouter/openai/gpt-5.4") == "openrouter"
        assert _thinking_kwargs("openrouter/openai/gpt-5.4", "effort:high") == {
            "extra_body": {"reasoning": {"effort": "high"}}
        }
    finally:
        user_provider_keys.delete_user_provider_key(uid, "openai")


def test_openai_zero_shared_key_encrypted_storage_and_isolation(
    monkeypatch: pytest.MonkeyPatch, isolated_user_redis: redis.Redis
):
    monkeypatch.setattr(aux, "_LITELLM_OPENROUTER_API_KEY", "sk-openrouter-server-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-must-never-be-read")
    market = "openai/gpt-6.2-sol"

    # Never falls back to OpenRouter key or OPENAI_API_KEY env.
    assert aux._server_config_key_for_market(market) == ""
    assert aux.get_litellm_api_key(market) == ""
    assert aux.get_litellm_api_key(f"{OFFICIAL_OWNER}:{market}") == ""

    # Responses backend fails closed with 401 when token is missing (never reads OPENAI_API_KEY env).
    with pytest.raises(responses_backend.ResponsesUpstreamError) as exc_info:
        asyncio.run(
            responses_backend.collect_chat_completion(
                {"model": "openai/gpt-6-luna", "messages": [{"role": "user", "content": "hi"}]},
                "",
                openai_responses.OPENAI_BACKEND_CONFIG,
            )
        )
    assert exc_info.value.status_code == 401

    # Invalid key characters / oversized keys are rejected at BOTH set_provider_key and test_provider_key.
    with pytest.raises(HTTPException) as bad_nl:
        asyncio.run(api.set_provider_key({"provider": "openai", "api_key": "sk-bad\nkey"}, "test-openai-bad"))
    assert bad_nl.value.status_code == 400
    with pytest.raises(HTTPException) as bad_len:
        asyncio.run(api.set_provider_key({"provider": "openai", "api_key": "sk-" + "a" * 4100}, "test-openai-bad"))
    assert bad_len.value.status_code == 400
    with pytest.raises(HTTPException) as bad_test_nl:
        asyncio.run(api.test_provider_key({"provider": "openai", "api_key": "sk-bad\r\nkey"}, "test-openai-bad"))
    assert bad_test_nl.value.status_code == 400
    with pytest.raises(HTTPException) as bad_test_len:
        asyncio.run(api.test_provider_key({"provider": "openai", "api_key": "sk-" + "b" * 4100}, "test-openai-bad"))
    assert bad_test_len.value.status_code == 400

    uid_a = "test-openai-alice"
    uid_b = "test-openai-bob"
    secret_a = "sk-alice-openai-9999"
    user_provider_keys.set_user_provider_key(uid_a, "openai", secret_a)
    user_provider_keys.set_user_provider_key(uid_b, "openrouter", "sk-bob-openrouter-8888")
    try:
        # Stored in AES-GCM encrypted slot, NEVER in plaintext user_provider_keys:{uid}.
        assert isolated_user_redis.get(f"user_provider_keys:{uid_a}") is None
        enc_raw = isolated_user_redis.get(f"user_provider_key_encrypted:{uid_a}:openai")
        assert enc_raw is not None
        assert secret_a.encode() not in enc_raw
        enc_obj = json.loads(enc_raw)
        assert enc_obj["v"] == 1
        assert enc_obj["hint"] == "••••9999"

        assert aux.get_litellm_api_key(f"{uid_a}:{market}") == secret_a
        # Cross-user and cross-provider isolation:
        assert aux.get_litellm_api_key(f"{uid_b}:{market}") == ""
        assert aux.get_litellm_api_key(f"{uid_a}:openrouter/openai/gpt-5.4") == ""
        assert aux.get_litellm_api_key(f"{OFFICIAL_OWNER}:{market}", byok_fallback_user_id=uid_a) == ""
        assert aux.get_litellm_api_key(market, byok_fallback_user_id=uid_a) == secret_a
        assert aux.get_litellm_api_key(market, byok_fallback_user_id=uid_b) == ""
    finally:
        user_provider_keys.delete_user_provider_key(uid_a, "openai")
        user_provider_keys.delete_user_provider_key(uid_b, "openrouter")


def test_openai_byok_settings_lifecycle_probe_and_existing_allowlist(
    monkeypatch: pytest.MonkeyPatch, isolated_user_redis: redis.Redis
):
    uid = "test-openai-settings-api"
    assert "openai" in api._BYOK_PROVIDERS
    assert any(
        entry["key"] == "openai" and entry["label"] == "OpenAI 官方 API"
        for entry in catalog.PROVIDER_ALLOWLIST_CATALOG
    )

    # Simulate an existing user who previously saved custom provider & model allowlists (deepseek only).
    user_provider_keys.set_user_provider_key(uid, "deepseek", "sk-ds-existing")
    catalog.set_user_provider_allowlist(uid, ["deepseek"])
    catalog.set_user_allowlist(uid, [f"{uid}:deepseek/deepseek-v4-pro"])
    try:
        before = catalog.get_model_config_payload(uid)
        assert "openai" not in before["provider_key_status"]
        assert not any(mid.startswith(f"{uid}:openai/") for mid in before["available_models"].values())
        assert any(mid == f"{uid}:openai/gpt-6.2-sol" for mid in before["all_models"].values())

        # First-time OpenAI key bind automatically appends openai + its 4 models to saved allowlists.
        saved = asyncio.run(api.set_provider_key({"provider": "openai", "api_key": "sk-proj-testkey1234"}, uid))
        assert saved["provider_key_status"]["openai"] == {"configured": True, "hint": "••••1234"}
        assert "sk-proj-testkey1234" not in str(saved)
        assert "openai" in saved["allowlist_provider_keys"]
        avail_openai = sorted(mid for mid in saved["available_models"].values() if mid.startswith(f"{uid}:openai/"))
        assert len(avail_openai) == len(OPENAI_MODELS)

        # User intentionally unchecks gpt-6.3-astra, then rotates their OpenAI key -> uncheck preserved!
        remaining = [mid for mid in saved["allowlist_ids"] if mid != f"{uid}:openai/gpt-6.3-astra"]
        catalog.set_user_allowlist(uid, remaining)
        rotated = asyncio.run(api.set_provider_key({"provider": "openai", "api_key": "sk-proj-rotated5678"}, uid))
        assert rotated["provider_key_status"]["openai"] == {"configured": True, "hint": "••••5678"}
        assert f"{uid}:openai/gpt-6.3-astra" not in rotated["allowlist_ids"]
        assert f"{uid}:openai/gpt-6.2-sol" in rotated["available_models"].values()

        # Mock Responses probe: verifies endpoint, proxy, payload, and user key (no real network).
        captured: List[Dict[str, Any]] = []

        async def fake_collect(body: Dict[str, Any], token: str, cfg: responses_backend.ResponsesBackendConfig):
            payload, dropped = responses_backend.build_responses_payload(body, cfg)
            captured.append({
                "payload": payload,
                "dropped": dropped,
                "token": token,
                "endpoint": cfg.endpoint,
                "use_proxy": cfg.use_proxy,
                "read_timeout": cfg.read_timeout,
            })
            return {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}

        monkeypatch.setattr(responses_backend, "collect_chat_completion", fake_collect)

        res_saved = asyncio.run(api.test_provider_key({"provider": "openai"}, uid))
        assert res_saved == {"ok": True, "message": "连接成功"}
        assert captured[-1]["token"] == "sk-proj-rotated5678"
        assert captured[-1]["endpoint"] == f"{openai_responses.OPENAI_API_BASE}/responses"
        assert captured[-1]["use_proxy"] is True
        assert captured[-1]["payload"]["model"] == "gpt-6-luna"
        assert captured[-1]["payload"]["store"] is False
        assert captured[-1]["payload"]["reasoning"] == {"effort": "none"}
        assert "include" not in captured[-1]["payload"]
        assert captured[-1]["payload"]["max_output_tokens"] == 16

        # Test unsaved candidate key (does not overwrite saved key):
        res_unsaved = asyncio.run(api.test_provider_key({"provider": "openai", "api_key": "sk-unsaved-9999"}, uid))
        assert res_unsaved == {"ok": True, "message": "连接成功"}
        assert captured[-1]["token"] == "sk-unsaved-9999"
        assert user_provider_keys.get_user_provider_key(uid, "openai") == "sk-proj-rotated5678"

        # Upstream error propagates cleanly without leaking key:
        async def fake_fail(body: Dict[str, Any], token: str, cfg: responses_backend.ResponsesBackendConfig):
            raise responses_backend.ResponsesUpstreamError(401, "Incorrect API key provided")

        monkeypatch.setattr(responses_backend, "collect_chat_completion", fake_fail)
        res_err = asyncio.run(api.test_provider_key({"provider": "openai", "api_key": "sk-bad-secret"}, uid))
        assert res_err["ok"] is False
        assert "401" in res_err["message"]
        assert "sk-bad-secret" not in res_err["message"]

        # Delete key clears status and disables models immediately:
        cleared = asyncio.run(api.set_provider_key({"provider": "openai", "api_key": ""}, uid))
        assert "openai" not in cleared["provider_key_status"]
        assert not any(mid.startswith(f"{uid}:openai/") for mid in cleared["available_models"].values())
        assert user_provider_keys.get_user_provider_key(uid, "openai") is None
    finally:
        user_provider_keys.delete_user_provider_key(uid, "openai")
        user_provider_keys.delete_user_provider_key(uid, "deepseek")
        isolated_user_redis.delete(
            f"user_model_allowlist:{uid}",
            f"user_provider_allowlist:{uid}",
        )


def test_openai_responses_payload_summary_opt_in_max_tokens_and_stream(monkeypatch: pytest.MonkeyPatch):
    cfg = openai_responses.OPENAI_BACKEND_CONFIG
    monkeypatch.delenv("FLOPS_OPENAI_REASONING_SUMMARY", raising=False)

    # 1) Default chat payload: OMITS reasoning.summary (unverified orgs must not 400!),
    #    INCLUDES reasoning.encrypted_content, and falls through explicit max_output_tokens=None.
    chat_body: Dict[str, Any] = {
        "model": "gpt-6.3-astra",
        "messages": [
            {"role": "system", "content": "You are concise."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image and call ping."},
                    {"type": "image_url", "image_url": {"url": "https://example.com/pic.png"}},
                ],
            },
            {"role": "system", "content": "Mid-turn reminder."},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ping",
                    "description": "Ping service",
                    "parameters": {"type": "object", "properties": {"host": {"type": "string"}}},
                },
            }
        ],
        "tool_choice": "auto",
        "reasoning_effort": "high",
        "temperature": 0.2,
        "top_p": 0.9,
        "max_output_tokens": None,
        "max_tokens": 8,
        "drop_params": True,
    }
    payload, dropped = responses_backend.build_responses_payload(chat_body, cfg)
    assert dropped == []
    assert payload["model"] == "gpt-6.3-astra"
    assert payload["store"] is False
    assert payload["instructions"] == "You are concise."
    assert payload["reasoning"] == {"effort": "high"}  # no summary by default!
    assert "summary" not in payload["reasoning"]
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["max_output_tokens"] == 16
    assert "temperature" not in payload
    assert "top_p" not in payload
    assert payload["tools"] == [
        {
            "type": "function",
            "name": "ping",
            "description": "Ping service",
            "parameters": {"type": "object", "properties": {"host": {"type": "string"}}},
        }
    ]
    assert payload["input"][0]["content"][1] == {"type": "input_image", "image_url": "https://example.com/pic.png"}
    assert payload["input"][1] == {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "Mid-turn reminder."}],
    }

    # 2) Explicit reasoning_summary parameter or opt-in env attaches summary:
    opt_in_payload, _ = responses_backend.build_responses_payload(
        {**chat_body, "reasoning_summary": "concise"}, cfg
    )
    assert opt_in_payload["reasoning"] == {"effort": "high", "summary": "concise"}

    monkeypatch.setenv("FLOPS_OPENAI_REASONING_SUMMARY", "auto")
    env_payload, _ = responses_backend.build_responses_payload(chat_body, cfg)
    assert env_payload["reasoning"] == {"effort": "high", "summary": "auto"}
    monkeypatch.delenv("FLOPS_OPENAI_REASONING_SUMMARY", raising=False)

    # 3) Reasoning effort=none allows temperature/top_p and omits encrypted_content & summary:
    none_body: Dict[str, Any] = {
        "model": "gpt-6-luna",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "none",
        "reasoning_summary": "auto",
        "temperature": 0.3,
        "top_p": 0.8,
    }
    none_payload, _ = responses_backend.build_responses_payload(none_body, cfg)
    assert none_payload["reasoning"] == {"effort": "none"}
    assert "include" not in none_payload
    assert none_payload["temperature"] == 0.3
    assert none_payload["top_p"] == 0.8

    # 4) Simulated Responses SSE stream -> StreamChunks + preserved encrypted_content output_items:
    async def fake_events(
        _payload: Dict[str, Any], _token: str, _cfg: responses_backend.ResponsesBackendConfig
    ) -> AsyncGenerator[Dict[str, Any], None]:
        events = [
            {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "Checking host."},
            {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "Calling ping."},
            {
                "type": "response.output_item.added",
                "output_index": 2,
                "item": {"id": "fc_1", "type": "function_call", "call_id": "call_abc", "name": "ping", "arguments": ""},
            },
            {"type": "response.function_call_arguments.delta", "output_index": 2, "item_id": "fc_1", "delta": '{"host":"1.1.1.1"}'},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "id": "rs_1",
                            "type": "reasoning",
                            "status": "completed",
                            "encrypted_content": "enc_blob_xyz",
                            "summary": [{"type": "summary_text", "text": "Checking host."}],
                        },
                        {
                            "id": "fc_1",
                            "type": "function_call",
                            "call_id": "call_abc",
                            "name": "ping",
                            "arguments": '{"host":"1.1.1.1"}',
                        },
                    ],
                    "usage": {
                        "input_tokens": 120,
                        "output_tokens": 45,
                        "total_tokens": 165,
                        "input_tokens_details": {"cached_tokens": 80},
                        "output_tokens_details": {"reasoning_tokens": 15},
                    },
                },
            },
        ]
        for ev in events:
            yield ev

    monkeypatch.setattr(responses_backend, "iter_responses_events", fake_events)

    async def collect_typed() -> List[Any]:
        typed: List[Any] = []
        stream = await responses_backend.open_responses_stream(
            cfg,
            api_key="sk-fake",
            **chat_body,
        )
        async for chunk in stream:
            typed.append(chunk)
        return typed

    typed_chunks = asyncio.run(collect_typed())
    assert any(isinstance(c, ReasoningStreamChunk) and c.text == "Checking host." for c in typed_chunks)
    assert any(isinstance(c, TextStreamChunk) and c.text == "Calling ping." for c in typed_chunks)
    assert any(isinstance(c, ToolCallStreamChunk) and c.name == "ping" and c.id == "call_abc" for c in typed_chunks)
    assert any(isinstance(c, ToolCallStreamChunk) and c.arguments_delta == '{"host":"1.1.1.1"}' for c in typed_chunks)
    finishes = [c for c in typed_chunks if isinstance(c, FinishStreamChunk)]
    assert any(f.reason == "tool_calls" for f in finishes)
    usage_finish = next(f for f in finishes if f.usage is not None)
    assert usage_finish.usage is not None
    assert usage_finish.usage["prompt_tokens"] == 120
    assert usage_finish.usage["completion_tokens"] == 45
    assert usage_finish.usage["prompt_tokens_details"] == {"cached_tokens": 80}
    assert usage_finish.usage["completion_tokens_details"] == {"reasoning_tokens": 15}
    state_finish = next(f for f in finishes if isinstance(f, stream_chunks.ResponsesStateFinishChunk))
    assert state_finish.encrypted_content_chars == len("enc_blob_xyz")
    assert any(item.get("type") == "reasoning" and item.get("encrypted_content") == "enc_blob_xyz" for item in state_finish.output_items)


def test_openai_vision_gate_declared_default_and_measured_override(isolated_user_redis: redis.Redis):
    uid = "test-openai-vision"
    isolated_user_redis.delete(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH)

    img_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "What is in this screenshot?"},
            {"type": "image_url", "image_url": {"url": "https://example.com/screen.png"}},
        ],
    }

    # With empty Redis: all 4 declared multimodal OpenAI models keep image_url intact.
    for _, slug, _, _, _ in OPENAI_MODELS:
        owned = f"{uid}:openai/{slug}"
        out_msgs = wire_prep.strip_image_url_parts_for_nonvision_model([img_msg], owned)
        assert out_msgs[0]["content"][1]["type"] == "image_url"

    # Settings payload exposes declared image_understanding default (without fabricating last_run_id),
    # keeps text_reading (OCR) honestly unmeasured (False), and marks thinking_adaptive unsupported.
    cfg_payload = catalog.get_model_config_payload(uid)
    caps_map = cfg_payload["model_capabilities"]
    for _, slug, _, _, _ in OPENAI_MODELS:
        entry = caps_map[f"openai/{slug}"]
        assert entry["image_understanding"]["supports"] is True
        assert entry["image_understanding"]["last_run_id"] is None
        assert entry["text_reading"]["supports"] is False
        assert entry["text_reading"]["last_run_id"] is None
        assert entry["thinking_adaptive"]["unsupported"] is True
        assert entry["thinking_adaptive"]["supports"] is False

    try:
        # Measuring ONLY text_reading=False (OCR failure) must NOT disable unmeasured image_understanding!
        vision_caps.persist_vision_capability(
            "openai/gpt-6-luna", "text_reading", False, vision_test_run_id="run_ocr_false"
        )
        out_msgs_after_ocr = wire_prep.strip_image_url_parts_for_nonvision_model([img_msg], f"{uid}:openai/gpt-6-luna")
        assert out_msgs_after_ocr[0]["content"][1]["type"] == "image_url"
        ocr_caps = catalog.get_model_config_payload(uid)["model_capabilities"]["openai/gpt-6-luna"]
        assert ocr_caps["image_understanding"]["supports"] is True
        assert ocr_caps["image_understanding"]["last_run_id"] is None
        assert ocr_caps["text_reading"]["supports"] is False
        assert ocr_caps["text_reading"]["last_run_id"] == "run_ocr_false"

        # Measured image_understanding=False ALWAYS overrides the declared default and strips images.
        vision_caps.persist_vision_capability(
            "openai/gpt-6-luna", "image_understanding", False, vision_test_run_id="run_measured_false"
        )
        out_msgs = wire_prep.strip_image_url_parts_for_nonvision_model([img_msg], f"{uid}:openai/gpt-6-luna")
        assert all(p.get("type") != "image_url" for p in out_msgs[0]["content"])
        updated_caps = catalog.get_model_config_payload(uid)["model_capabilities"]["openai/gpt-6-luna"]
        assert updated_caps["image_understanding"]["supports"] is False
        assert updated_caps["image_understanding"]["last_run_id"] == "run_measured_false"
    finally:
        isolated_user_redis.delete(vision_caps.FLOPS_MODEL_IMAGE_UNDERSTANDING_HASH)


def test_openai_auxiliary_tasks_e2e_routing_and_key_isolation(monkeypatch: pytest.MonkeyPatch):
    """OpenAI-only BYOK user: all auxiliary tasks stay on user's OpenAI key via Responses API,
    never routing to DashScope or leaking env keys."""
    uid = "test-openai-aux-only"
    main_model = f"{uid}:openai/gpt-6.2-sol"
    user_key = "sk-openai-aux-user-only"
    user_provider_keys.set_user_provider_key(uid, "openai", user_key)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai-trap")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-env-dashscope-trap")

    import litellm

    def forbid_litellm(*_a: Any, **_kw: Any):
        raise AssertionError("OpenAI auxiliary tasks must never call litellm.completion directly")

    monkeypatch.setattr(litellm, "completion", forbid_litellm)

    # All 4 auxiliary purposes map to openai/gpt-6-luna with user owner preserved.
    for purpose in ("web_read", "recall", "title", "sensitive"):
        assert aux.get_auxiliary_model_id(main_model, purpose) == "openai/gpt-6-luna"  # type: ignore[arg-type]
        assert aux.auxiliary_task_model_id(main_model, purpose) == f"{uid}:openai/gpt-6-luna"  # type: ignore[arg-type]

    seen_calls: List[Dict[str, Any]] = []

    async def fake_collect(body: Dict[str, Any], token: str, cfg: responses_backend.ResponsesBackendConfig):
        payload, dropped = responses_backend.build_responses_payload(body, cfg)
        seen_calls.append({
            "payload": payload,
            "dropped": dropped,
            "token": token,
            "backend": cfg.name,
            "read_timeout": cfg.read_timeout,
        })
        tools = body.get("tools") or []
        tool_names = [t.get("function", {}).get("name") for t in tools if isinstance(t, dict)]
        if "suggest_conversation_title" in tool_names:
            return {
                "id": "resp_title",
                "model": "gpt-6-luna",
                "choices": [{
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_title_1",
                            "type": "function",
                            "function": {
                                "name": "suggest_conversation_title",
                                "arguments": json.dumps({"need_update": True, "new_title": "OpenAI 接入回归"}, ensure_ascii=False),
                            },
                        }],
                    },
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            }
        if "safety_decision" in tool_names:
            return {
                "id": "resp_safety",
                "model": "gpt-6-luna",
                "choices": [{
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_safe_1",
                            "type": "function",
                            "function": {
                                "name": "safety_decision",
                                "arguments": json.dumps({
                                    "thinking": "checked",
                                    "decision": "need_confirm_after_warning",
                                    "reason": "删除文件需确认。",
                                    "advice": "先查看目标目录。",
                                }, ensure_ascii=False),
                            },
                        }],
                    },
                }],
            }
        first_sys = str((body.get("messages") or [{}])[0].get("content") or "")
        if "对话列表摘要助手" in first_sys:
            content = json.dumps({"summary_overall": "配置 OpenAI BYOK", "summary_latest": "验证辅助任务路由"}, ensure_ascii=False)
        elif "检索关键词提取器" in first_sys:
            content = json.dumps(["OpenAI", "BYOK", "Responses"], ensure_ascii=False)
        else:
            content = "ok"
        return {
            "id": "resp_text",
            "model": "gpt-6-luna",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 15, "completion_tokens": 8, "total_tokens": 23},
        }

    monkeypatch.setattr(responses_backend, "collect_chat_completion", fake_collect)
    monkeypatch.setattr(title_agent, "get_time_offset", lambda _t: "+0.0s")
    monkeypatch.setattr(sensitive_review, "get_user_selected_model", lambda _uid: main_model, raising=False)
    monkeypatch.setattr(catalog, "get_user_selected_model", lambda _uid: main_model)

    try:
        # 1) Title agent
        need_update, new_title, usage = title_agent._suggest_conversation_title_sync(
            "新对话",
            [{"role": "user", "content": "帮我接入 OpenAI 官方 API"}],
            "req_t",
            0.0,
            main_model,
        )
        assert need_update is True
        assert new_title == "OpenAI 接入回归"
        assert usage and usage["total_tokens"] == 30
        assert seen_calls[-1]["token"] == user_key
        assert seen_calls[-1]["backend"] == "openai"
        assert seen_calls[-1]["payload"]["model"] == "gpt-6-luna"
        assert seen_calls[-1]["payload"]["reasoning"] == {"effort": "none"}

        # 2) Smart summary (verifies timeout propagation to ResponsesBackendConfig.read_timeout)
        summary = smart_summary.suggest_conversation_summary_sync(
            {},
            [
                {"role": "user", "content": "帮我把 OpenAI 官方 API 接成 BYOK 供应商并跑测试"},
                {"role": "assistant", "content": "已完成接入与回归测试"},
            ],
            main_model,
            "req_s",
        )
        assert summary == {"summary_overall": "配置 OpenAI BYOK", "summary_latest": "验证辅助任务路由"}
        assert seen_calls[-1]["token"] == user_key
        assert seen_calls[-1]["payload"]["model"] == "gpt-6-luna"
        assert seen_calls[-1]["payload"]["reasoning"] == {"effort": "none"}
        assert seen_calls[-1]["read_timeout"] == float(smart_summary._LLM_TIMEOUT_SECONDS)
        assert seen_calls[-1]["dropped"] == []

        # 3) Memory recall keyword extraction
        kws = asyncio.run(memory_recall._extract_keywords_llm("之前 OpenAI BYOK 怎么配的", main_model))
        assert kws == ["OpenAI", "BYOK", "Responses"]
        assert seen_calls[-1]["token"] == user_key
        assert seen_calls[-1]["payload"]["model"] == "gpt-6-luna"
        assert seen_calls[-1]["payload"]["reasoning"] == {"effort": "none"}

        # 4) Sensitive command review
        rev = sensitive_review.review_sensitive_local_command(
            "rm -rf /tmp/demo",
            "/tmp",
            [{"role": "user", "content": "清理临时目录"}],
            matched_rules=[{"rule": "rm_rf", "risk": "high"}],
            user_id=uid,
        )
        assert rev["decision"] == "need_confirm_after_warning"
        assert "删除文件需确认" in rev["reason"]
        assert seen_calls[-1]["token"] == user_key
        assert seen_calls[-1]["payload"]["model"] == "gpt-6-luna"
        assert seen_calls[-1]["payload"]["reasoning"] == {"effort": "none"}

        # 5) auxiliary_completion on gpt-6.2-sol (no effort=none support) safely defaults to effort=low
        aux.auxiliary_completion(main_model, messages=[{"role": "user", "content": "ping"}])
        assert seen_calls[-1]["payload"]["model"] == "gpt-6.2-sol"
        assert seen_calls[-1]["payload"]["reasoning"] == {"effort": "low"}
    finally:
        user_provider_keys.delete_user_provider_key(uid, "openai")


def test_openai_reasoning_kind_summary_and_multiturn_encrypted_history_e2e():
    uid = "test-openai-history"
    openai_model = f"{uid}:openai/gpt-6.2-sol"
    deepseek_model = f"{uid}:deepseek/deepseek-v4-pro"
    long_call_id = "call_" + "x" * 80

    # 1) FlopsRunner._mark_reasoning_kind tags OpenAI display summaries as reasoning_kind="summary".
    runner_stub = MagicMock()
    runner_stub.model_for_user = openai_model
    assistant_msg: Dict[str, Any] = {
        "role": "assistant",
        "content": "Checking status.",
        "reasoning_content": "OpenAI display summary only",
        "tool_calls": [{
            "id": long_call_id,
            "type": "function",
            "function": {"name": "ping", "arguments": '{"host":"1.1.1.1"}'},
        }],
    }
    flops_runner.FlopsRunner._mark_reasoning_kind(runner_stub, assistant_msg)
    assert assistant_msg["metadata"]["reasoning_kind"] == "summary"

    # 2) Pack native Responses items (including encrypted_content) onto the canonical assistant message.
    raw_items = [
        {
            "id": "rs_item_1",
            "type": "reasoning",
            "status": "completed",
            "encrypted_content": "enc_reasoning_payload_001",
            "summary": [{"type": "summary_text", "text": "OpenAI display summary only"}],
        },
        {
            "id": "fc_item_1",
            "type": "function_call",
            "call_id": long_call_id,
            "name": "ping",
            "arguments": '{"host":"1.1.1.1"}',
        },
    ]
    assistant_msg["metadata"]["responses_history"] = responses_metadata.pack_history(
        assistant_msg,
        raw_items,
        user_id=uid,
        model=openai_model,
        encrypted=False,
        k_conv=None,
        extra_tokens=42,
    )

    canonical_tail = [
        {"role": "user", "content": "Ping 1.1.1.1"},
        assistant_msg,
        {"role": "tool", "tool_call_id": long_call_id, "content": "pong"},
    ]
    projected_base = [
        {"role": "user", "content": "Ping 1.1.1.1"},
        {
            "role": "assistant",
            "content": "Checking status.",
            "reasoning_content": "OpenAI display summary only",
            "tool_calls": assistant_msg["tool_calls"],
        },
        {"role": "tool", "tool_call_id": long_call_id, "content": "pong"},
    ]

    # 3) Cross-provider switch to DeepSeek: summary MUST be stripped even with has_tools=True,
    #    while native DeepSeek reasoning (without reasoning_kind="summary") IS preserved on the same call.
    ds_projected = responses_metadata.add_projection_markers(projected_base, canonical_tail, deepseek_model)
    assert "reasoning_content" not in ds_projected[1]
    assert "_responses_history_key" not in ds_projected[1]
    ds_wired = reasoning_wire.wire_assistant_messages_for_model(deepseek_model, ds_projected, has_tools=True)
    assert isinstance(ds_wired, list) and len(ds_wired) == 3
    assert isinstance(ds_wired[1], dict) and ds_wired[1]["role"] == "assistant"
    assert "reasoning_content" not in ds_wired[1]

    # Contrast control: non-summary DeepSeek reasoning survives wire_assistant_messages_for_model(has_tools=True).
    ds_native_msg = [
        {"role": "user", "content": "Check"},
        {
            "role": "assistant",
            "content": "Checking",
            "reasoning_content": "Native DeepSeek chain of thought",
            "tool_calls": assistant_msg["tool_calls"],
        },
        {"role": "tool", "tool_call_id": long_call_id, "content": "ok"},
    ]
    ds_native_wired = reasoning_wire.wire_assistant_messages_for_model(deepseek_model, ds_native_msg, has_tools=True)
    assert ds_native_wired[1]["reasoning_content"] == "Native DeepSeek chain of thought"

    # 4) Same-model OpenAI multi-turn: marker attaches, unpacks, and replays encrypted reasoning without id/status.
    oa_projected = responses_metadata.add_projection_markers(projected_base, canonical_tail, openai_model)
    assert "reasoning_content" not in oa_projected[1]
    assert oa_projected[1].get("_responses_history_key")
    assert oa_projected[1].get("_responses_history_extra_tokens") == 42

    native = responses_metadata.unpack_history(
        {**oa_projected[1], "metadata": assistant_msg["metadata"]},
        user_id=uid,
        model=openai_model,
        k_conv=None,
    )
    assert native is not None
    history_map = {str(oa_projected[1]["_responses_history_key"]): native}
    wire_msgs = [dict(m) for m in oa_projected]
    for m in wire_msgs:
        wire_prep.attach_wire_native_history(m, history_map)

    payload, dropped = responses_backend.build_responses_payload(
        {
            "model": "gpt-6.2-sol",
            "messages": [{"role": "system", "content": "Be helpful."}] + wire_msgs,
            "reasoning_effort": "medium",
        },
        openai_responses.OPENAI_BACKEND_CONFIG,
    )
    assert dropped == []
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    reasoning_items = [it for it in payload["input"] if it.get("type") == "reasoning"]
    assert len(reasoning_items) == 1
    assert reasoning_items[0]["encrypted_content"] == "enc_reasoning_payload_001"
    assert "id" not in reasoning_items[0]
    assert "status" not in reasoning_items[0]
    fn_calls = [it for it in payload["input"] if it.get("type") == "function_call"]
    fn_outputs = [it for it in payload["input"] if it.get("type") == "function_call_output"]
    assert len(fn_calls) == 1 and len(fn_outputs) == 1
    assert len(fn_calls[0]["call_id"]) == 64
    assert fn_calls[0]["call_id"] == fn_outputs[0]["call_id"]

    # 5) Editing assistant content invalidates fingerprint -> never resurrects stale encrypted items.
    edited = dict(oa_projected[1], content="Edited content")
    assert responses_metadata.unpack_history(
        {**edited, "metadata": assistant_msg["metadata"]},
        user_id=uid,
        model=openai_model,
        k_conv=None,
    ) is None


def test_openai_admin_probe_and_recommendation_params():
    safe = llm_probe.safe_parameters({
        "flops_backend": "openai",
        "reasoning_effort": "max",
        "reasoning_summary": "auto",
        "max_output_tokens": 512,
        "api_key": "sk-must-not-leak",
    })
    assert safe == {
        "flops_backend": "openai",
        "reasoning_effort": "max",
        "reasoning_summary": "auto",
        "max_output_tokens": 512,
    }
    assert "api_key" not in safe

    rec_params = reply_recommendations._call_params(
        {"tools": [], "reasoning_effort": "max", "max_output_tokens": 1024},
        "alice:openai/gpt-6.3-astra",
    )
    assert rec_params["thinking"] == {"reasoning_effort": "max"}
    assert rec_params["max_tokens"] == 1024


def test_openai_stage_safety_review_inside_running_event_loop_e2e(
    monkeypatch: pytest.MonkeyPatch, isolated_user_redis: redis.Redis
):
    """Real running asyncio event-loop E2E regression:
    1) `await flops_runner.stage_safety_review(...)` runs OpenAI safety review off-loop without crashing/degrading;
    2) Direct sync `review_sensitive_local_command(...)` and `auxiliary_completion(...)` called inside a running
       event loop ALSO succeed without RuntimeError or unawaited coroutine warnings."""
    import threading
    import warnings

    uid = "test-openai-safety-loop"
    main_model = f"{uid}:openai/gpt-6.2-sol"
    user_key = "sk-openai-safety-loop-key"
    user_provider_keys.set_user_provider_key(uid, "openai", user_key)
    monkeypatch.setattr(catalog, "get_user_selected_model", lambda _uid: main_model)
    monkeypatch.setattr(flops_runner.redis_clients, "redis_client_user", isolated_user_redis)

    seen_threads: List[int] = []
    seen_payloads: List[Dict[str, Any]] = []

    async def fake_collect(body: Dict[str, Any], token: str, cfg: responses_backend.ResponsesBackendConfig):
        seen_threads.append(threading.get_ident())
        payload, dropped = responses_backend.build_responses_payload(body, cfg)
        seen_payloads.append({"payload": payload, "dropped": dropped, "token": token})
        return {
            "id": "resp_safety_allow",
            "model": "gpt-6-luna",
            "choices": [{
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_safe_allow",
                        "type": "function",
                        "function": {
                            "name": "safety_decision",
                            "arguments": json.dumps({
                                "thinking": "User explicitly asked for harmless demo command.",
                                "decision": "allow",
                                "reason": "用户明确授权的只读演示命令。",
                                "advice": "",
                            }, ensure_ascii=False),
                        },
                    }],
                },
            }],
        }

    monkeypatch.setattr(responses_backend, "collect_chat_completion", fake_collect)

    async def run_inside_real_event_loop() -> None:
        loop_tid = threading.get_ident()
        runner = MagicMock()
        runner.user_id = uid
        runner.conversation_id = "conv_safety_loop"

        # 1) Real production async path: stage_safety_review -> asyncio.to_thread -> review_sensitive_local_command
        await flops_runner.stage_safety_review(
            runner=runner,
            tool_index=0,
            tool_calls_dict=[{"id": "tc_1", "function": {"name": "local_exec", "arguments": '{"command":"ls /tmp"}'}}],
            tool_name="local_exec",
            parsed_tool_args={"command": "ls /tmp"},
            command_text="ls /tmp",
            cwd_text="/tmp",
            matched_rules=[{"rule": "demo_rule", "risk": "medium"}],
            local_decision="need_confirm_after_warning",
            local_reason="demo",
            local_advice="",
            executor_ctx=None,
            recent_messages=[{"role": "user", "content": "请查看 /tmp 目录内容"}],
        )
        assert runner.safety_review is not None
        assert runner.safety_review["decision"] == "allow"
        assert "用户明确授权" in runner.safety_review["reason"]
        assert "检察员调用失败" not in runner.safety_review["reason"]
        assert runner.safety_autoapproved is True
        assert runner.safety_suspend is False
        assert len(runner.safety_review_events) == 1
        assert seen_threads[-1] != loop_tid  # ran off the main event-loop thread
        assert seen_payloads[-1]["token"] == user_key
        assert seen_payloads[-1]["payload"]["model"] == "gpt-6-luna"
        assert seen_payloads[-1]["payload"]["reasoning"] == {"effort": "none"}

        # 2) Direct sync call inside a running event loop (defense-in-depth via _run_coro_sync)
        direct_rev = sensitive_review.review_sensitive_local_command(
            "ls /tmp",
            "/tmp",
            [{"role": "user", "content": "请查看 /tmp 目录内容"}],
            matched_rules=[{"rule": "demo_rule", "risk": "medium"}],
            user_id=uid,
        )
        assert direct_rev["decision"] == "allow"
        assert "检察员调用失败" not in direct_rev["reason"]
        assert seen_threads[-1] != loop_tid

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            asyncio.run(run_inside_real_event_loop())
        unawaited = [w for w in caught if "was never awaited" in str(w.message)]
        assert unawaited == [], f"Unexpected unawaited coroutine warnings: {unawaited}"
    finally:
        user_provider_keys.delete_user_provider_key(uid, "openai")
