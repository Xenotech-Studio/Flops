"""星驰 API（第三方中转，纯 BYOK Responses）隔离非付费端到端回归测试。

严格约束：
- 仅使用 root conftest 提供的隔离测试 Redis socket；
- 绝不发起真实外部网络或付费请求；
- 绝不使用任何真实或共享 token（全部使用合成占位符）。
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, AsyncGenerator, Dict, List
from unittest.mock import MagicMock

import httpx
import pytest
import redis
from fastapi import HTTPException

from agent.conversation_system import (
    context_usage,
    flops_runner,
    smart_summary,
    title_agent,
)
from agent.llm_system import (
    api,
    auxiliary_model as aux,
    codex_catalog,
    context_window,
    data as credential_data,
    model_config as catalog,
    official_subscription,
    openai_responses,
    reasoning_wire,
    responses_backend,
    responses_metadata,
    user_provider_keys,
    vision_caps,
    wire_prep,
    xingchiapi_responses,
)
from agent.llm_system.model_identity import OFFICIAL_OWNER, market_id_of
from agent.llm_system.proxy_config import llm_model_needs_proxy, llm_proxy_env_for_model
from agent.llm_system.thinking_config import (
    _detect_thinking_profile,
    default_thinking_strength_for_model,
    supported_strengths_for_model,
    thinking_kwargs_smart,
)
from agent.tools import memory_recall
from agent.tools.sensitive import review as sensitive_review
from agent.usage_system.metering import (
    ConversationUsageTracker,
    estimate_reference_cost_usd,
    has_known_price,
    merge_usage_stats,
    stream_extra_kwargs_for_usage,
)
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)
from subsystems.admin_system import llm_probe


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
    monkeypatch.setattr(xingchiapi_responses.redis_clients, "redis_client_user", client)
    yield client
    client.close()


def test_xingchiapi_baseline_honest_unknowns_and_routing():
    uid = "test-xingchi-baseline"
    market = "xingchiapi/gpt-6.1-sol"
    owned = f"{uid}:{market}"
    user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-synthetic-unit-key")
    try:
        # 静态保底至少支持 gpt-6.1-sol，且不冒称 OpenAI 官方
        assert catalog.AVAILABLE_LITELLM_MODEL_MAP["星驰 API · GPT-6.1 Sol"] == market
        assert market_id_of(owned) == market
        assert aux._route_segment(market) == "xingchiapi"
        assert aux.get_provider_from_model(owned) == "xingchiapi"
        assert catalog._get_allowlist_provider_key(owned) == "xingchiapi"
        assert catalog._get_allowlist_provider_key(f"{OFFICIAL_OWNER}:{market}") == "official"
        assert market not in catalog.DEFAULT_MODEL_ALLOWLIST_IDS
        assert market not in official_subscription.SHAREHOLDER_PACKAGE_MARKET_IDS
        assert market not in official_subscription.FOUNDER_PACKAGE_MARKET_IDS

        # 价格未知：既不伪造价目表，也不填 0（避免前端误显示“免费”）
        assert market not in catalog.MODEL_PRICE_REFERENCE
        assert estimate_reference_cost_usd(catalog.MODEL_PRICE_REFERENCE, owned, 10_000, 2_000) == 0.0

        # 视觉/图像工具能力未经验证：不得进入 DECLARED_VISION_MARKET_IDS，实测前保持 supports=False
        assert market not in vision_caps.DECLARED_VISION_MARKET_IDS
        caps = vision_caps.get_model_vision_capabilities(owned)
        assert caps["image_understanding"]["supports"] is False
        assert caps["text_reading"]["supports"] is False
        assert caps["thinking"]["supports"] is False

        # 上下文窗口未知：如实返回默认估算（source="default", is_fallback=True），不套用 OpenAI 922k 或 litellm
        assert market not in catalog.MODEL_CONTEXT_WINDOW
        win = context_window.model_context_window_info(owned)
        assert win["source"] == "default"
        assert win["is_fallback"] is True
        assert win["tokens"] != 922_000

        # 思考档位：已知 OpenAI Responses 模型 gpt-6.1-sol 开放官方公开档位（不含 none/minimal/ultra），
        # 未知自定义模型仍返回空列表（绝不编造旋钮）
        assert _detect_thinking_profile(owned) == "xingchiapi_catalog"
        assert supported_strengths_for_model(owned) == ["low", "medium", "high", "xhigh", "max"]
        assert default_thinking_strength_for_model(owned) == "medium"
        assert thinking_kwargs_smart(owned, user_strength="high") == {"reasoning_effort": "high"}
        assert thinking_kwargs_smart(owned, user_strength="xhigh") == {"reasoning_effort": "xhigh"}
        assert thinking_kwargs_smart(owned) == {"reasoning_effort": "medium"}
        # gpt-6.1-sol 不支持 disabled(none)/minimal/ultra：非法输入回落默认 medium，绝不下发 none/ultra
        assert thinking_kwargs_smart(owned, user_strength="disabled") == {"reasoning_effort": "medium"}
        assert thinking_kwargs_smart(owned, user_strength="ultra") == {"reasoning_effort": "medium"}

        unknown_owned = f"{uid}:xingchiapi/unknown-custom-model"
        assert supported_strengths_for_model(unknown_owned) == []
        assert default_thinking_strength_for_model(unknown_owned) is None
        assert thinking_kwargs_smart(unknown_owned, user_strength="high") == {}
        assert thinking_kwargs_smart(unknown_owned) == {}

        # 路由严格绑定 Responses-only，不静默回落 Chat/OpenAI/litellm
        lm_model, kwargs = aux.get_litellm_model_and_kwargs(owned)
        assert lm_model == market
        assert kwargs == {
            "api_key": "sk-xc-synthetic-unit-key",
            "api_base": xingchiapi_responses.XINGCHIAPI_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: xingchiapi_responses.XINGCHIAPI_BACKEND,
        }
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.base_url == "https://api.xingchiapi.com/v1"
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.endpoint == "https://api.xingchiapi.com/v1/responses"
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.chat_fallback_ok is False
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.preserve_response_items is True
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.store is False
        # 星驰网关 /v1/responses 客户端门控：仅带 Codex 交互式客户端标识（User-Agent + originator）
        _rh = xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.request_headers
        assert _rh is not None
        assert _rh('sk-xc-synthetic-unit-key') == {
            "User-Agent": xingchiapi_responses.XINGCHIAPI_CLIENT_USER_AGENT,
            "originator": "codex_cli_rs",
        }
        assert xingchiapi_responses.XINGCHIAPI_CLIENT_USER_AGENT.startswith("codex_cli_rs/")
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.payload_headers is None

        # 进程级代理不污染，出网由 httpx(trust_env=False) 按配置独立控制
        assert llm_model_needs_proxy(owned) is False
        with llm_proxy_env_for_model(owned):
            assert os.environ.get("HTTPS_PROXY") in (None, "")
        assert reasoning_wire.reasoning_history_policy_for_model(owned) == "omit"
        assert stream_extra_kwargs_for_usage(owned) == {"stream_options": {"include_usage": True}}
        assert aux.temperature_kwargs(lm_model, 0) == {}
        assert llm_probe.safe_parameters({"flops_backend": "xingchiapi", "max_output_tokens": 64}) == {
            "flops_backend": "xingchiapi",
            "max_output_tokens": 64,
        }
    finally:
        user_provider_keys.delete_user_provider_key(uid, "xingchiapi")


def test_xingchiapi_key_isolation_encryption_and_no_fallback(
    monkeypatch: pytest.MonkeyPatch, isolated_user_redis: redis.Redis
):
    monkeypatch.setattr(aux, "_LITELLM_OPENROUTER_API_KEY", "sk-openrouter-server-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai-must-never-leak")
    market = "xingchiapi/gpt-6.1-sol"

    # 绝不回落 OpenRouter 后台 key 或 OPENAI_API_KEY 环境变量
    assert aux._server_config_key_for_market(market) == ""
    assert aux.get_litellm_api_key(market) == ""
    assert aux.get_litellm_api_key(f"{OFFICIAL_OWNER}:{market}") == ""

    # 缺 key 时 fail-closed 401
    with pytest.raises(responses_backend.ResponsesUpstreamError) as exc_info:
        asyncio.run(
            responses_backend.open_responses_stream(
                xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG,
                model=market,
                messages=[{"role": "user", "content": "hi"}],
                api_key="",
            )
        )
    assert exc_info.value.status_code == 401

    # 非法格式（换行/超长/非 ASCII/控制字符）在保存与测试入口均被拒绝
    with pytest.raises(HTTPException) as bad_nl:
        asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": "sk-bad\nkey"}, "test-xc-bad"))
    assert bad_nl.value.status_code == 400
    with pytest.raises(HTTPException) as bad_len:
        asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": "sk-" + "a" * 4100}, "test-xc-bad"))
    assert bad_len.value.status_code == 400
    with pytest.raises(HTTPException) as bad_unicode:
        asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": "sk-中文-key"}, "test-xc-bad"))
    assert bad_unicode.value.status_code == 400
    with pytest.raises(HTTPException) as bad_ctrl:
        asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": "sk-ctrl\x07key"}, "test-xc-bad"))
    assert bad_ctrl.value.status_code == 400
    with pytest.raises(HTTPException) as bad_test:
        asyncio.run(api.test_provider_key({"provider": "xingchiapi", "api_key": "sk-bad\r\nkey"}, "test-xc-bad"))
    assert bad_test.value.status_code == 400
    with pytest.raises(HTTPException) as bad_test_unicode:
        asyncio.run(api.test_provider_key({"provider": "xingchiapi", "api_key": "sk-中文-test"}, "test-xc-bad"))
    assert bad_test_unicode.value.status_code == 400

    # 与 OpenAI / Codex / 其他用户密钥严格隔离，且仅落 AES-GCM 密文槽
    uid_a = "test-xc-iso-a"
    uid_b = "test-xc-iso-b"
    try:
        user_provider_keys.set_user_provider_key(uid_a, "openai", "sk-openai-alice-1111")
        user_provider_keys.set_user_provider_key(uid_a, "xingchiapi", "sk-xc-alice-2222")
        user_provider_keys.set_user_provider_key(uid_b, "xingchiapi", "sk-xc-bob-3333")

        # 密文槽存储，不落明文 user_provider_keys:{uid}
        assert isolated_user_redis.get(f"user_provider_keys:{uid_a}") is None
        enc_raw = isolated_user_redis.get(f"user_provider_key_encrypted:{uid_a}:xingchiapi")
        assert enc_raw is not None
        assert b"sk-xc-alice-2222" not in enc_raw

        # 跨供应商与跨用户零串用
        assert aux.get_litellm_api_key(f"{uid_a}:openai/gpt-6.2-sol") == "sk-openai-alice-1111"
        assert aux.get_litellm_api_key(f"{uid_a}:xingchiapi/gpt-6.1-sol") == "sk-xc-alice-2222"
        assert aux.get_litellm_api_key(f"{uid_b}:xingchiapi/gpt-6.1-sol") == "sk-xc-bob-3333"
        assert aux.get_litellm_api_key(f"{uid_b}:openai/gpt-6.2-sol") == ""
        assert codex_catalog.has_connection(uid_a) is False
    finally:
        user_provider_keys.delete_user_provider_key(uid_a, "openai")
        user_provider_keys.delete_user_provider_key(uid_a, "xingchiapi")
        user_provider_keys.delete_user_provider_key(uid_b, "xingchiapi")


def test_xingchiapi_parse_codex_and_openai_catalog_formats():
    # 1) Codex catalog 格式（models[]）：忽略 hide，仅采信显式正整数字段与有效推理档位
    codex_payload = {
        "models": [
            {
                "slug": "gpt-6.1-sol",
                "display_name": "GPT-6.1 Sol",
                "visibility": "list",
                "context_window": 400000,
                "max_input_tokens": 350000,
                "max_output_tokens": 32768,
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "high"},
                    {"effort": "ultra"},  # 非允许档位忽略
                ],
                "default_reasoning_level": "medium",
                "supports_reasoning_summary_parameter": True,
                "input_modalities": ["text", "image"],
            },
            {
                "slug": "hidden-internal-model",
                "display_name": "Hidden",
                "visibility": "hide",
            },
            {
                "slug": "gpt-6.1-sol",  # duplicate slug ignored
                "display_name": "Duplicate",
                "visibility": "list",
            },
            {
                "slug": "bad model with spaces",
                "visibility": "list",
            },
            {
                "slug": "bad:colon:slug",
                "visibility": "list",
            },
        ]
    }
    models, fmt = xingchiapi_responses.parse_models_catalog(codex_payload)
    assert fmt == "codex"
    assert len(models) == 1
    assert models[0]["slug"] == "gpt-6.1-sol"
    assert models[0]["context_window"] == 400000
    assert models[0]["max_input_tokens"] == 350000
    assert models[0]["supported_reasoning_levels"] == ["low", "medium", "high"]
    assert models[0]["default_reasoning_level"] == "medium"
    assert models[0]["supports_reasoning_summaries"] is True

    # 1b) display_name 消毒：剥离控制字符与 Bidi 方向覆盖字符
    bidi_models, _ = xingchiapi_responses.parse_models_catalog({
        "models": [{"slug": "clean-model", "display_name": "Good\u202e\x07  Name\nLine", "visibility": "list"}]
    })
    assert bidi_models[0]["display_name"] == "Good Name Line"

    # 2) 标准 OpenAI /v1/models 格式（data[]）：未知窗口与推理档位保持为空
    openai_payload = {
        "object": "list",
        "data": [
            {"id": "gpt-6.1-sol", "object": "model"},
            {"id": "gpt-6.1-mini", "object": "model", "context_length": 128000},
        ],
    }
    models2, fmt2 = xingchiapi_responses.parse_models_catalog(openai_payload)
    assert fmt2 == "openai"
    assert [m["slug"] for m in models2] == ["gpt-6.1-sol", "gpt-6.1-mini"]
    assert "context_window" not in models2[0]
    assert "supported_reasoning_levels" not in models2[0]
    assert models2[1]["context_window"] == 128000


def test_xingchiapi_discovery_on_save_refresh_failure_and_clear(monkeypatch: pytest.MonkeyPatch):
    uid = "test-xc-discovery"
    other_uid = "test-xc-discovery-other"
    captured_requests: List[Dict[str, Any]] = []

    class FakeStreamResponse:
        def __init__(self, status_code: int, payload: Any, content_type: str = "application/json") -> None:
            self.status_code = status_code
            self.headers = {"content-type": content_type}
            self._body = json.dumps(payload).encode("utf-8") if isinstance(payload, (dict, list)) else str(payload).encode("utf-8")

        def __enter__(self) -> "FakeStreamResponse":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def iter_bytes(self):
            yield self._body

    next_response: Dict[str, Any] = {
        "status": 200,
        "body": {
            "models": [
                {
                    "slug": "gpt-6.1-sol",
                    "display_name": "GPT-6.1 Sol",
                    "visibility": "list",
                    "context_window": 400000,
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                    "default_reasoning_level": "high",
                },
                {
                    "slug": "gpt-6.1-sol-fast",
                    "display_name": "GPT-6.1 Sol Fast",
                    "visibility": "list",
                },
            ]
        },
    }

    class FakeHttpxClient:
        def __init__(self, **kwargs: Any) -> None:
            self._init_kwargs = kwargs

        def __enter__(self) -> "FakeHttpxClient":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def stream(self, method: str, url: str, headers: Dict[str, str]):
            captured_requests.append({"method": method, "url": url, "headers": dict(headers), "init": dict(self._init_kwargs)})
            if next_response.get("raise"):
                raise httpx.ConnectError("simulated network error")
            return FakeStreamResponse(next_response["status"], next_response["body"])

    monkeypatch.setattr(xingchiapi_responses.httpx, "Client", FakeHttpxClient)

    try:
        # 老用户先保存一份只含 deepseek 的自定义白名单
        catalog.set_user_provider_allowlist(uid, ["deepseek"])
        catalog.set_user_allowlist(uid, [f"{uid}:deepseek/deepseek-chat"])

        # 首次保存星驰 key → 自动触发 /v1/models 发现并补进白名单
        saved = asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": "sk-xc-user-key-9999"}, uid))
        assert len(captured_requests) == 1
        req = captured_requests[0]
        assert req["method"] == "GET"
        assert req["url"] == "https://api.xingchiapi.com/v1/models"
        assert req["headers"] == {
            "Authorization": "Bearer sk-xc-user-key-9999",
            "Accept": "application/json",
        }
        # 绝不擅自发送任何第三方/Codex 内部头
        lower_hdrs = {k.lower() for k in req["headers"]}
        assert "x-openai-actor-authorization" not in lower_hdrs
        assert "x-codex-beta" not in lower_hdrs
        assert "openai-beta" not in lower_hdrs
        assert "originator" not in lower_hdrs
        assert req["init"]["trust_env"] is False
        assert req["init"]["follow_redirects"] is False

        # 配置载荷校验：仅发现目录归属 uid，不影响 other_uid；无重复 gpt-6.1-sol
        assert saved["provider_key_status"]["xingchiapi"]["configured"] is True
        assert saved["provider_key_status"]["xingchiapi"]["hint"] == "••••9999"
        sol_id = f"{uid}:xingchiapi/gpt-6.1-sol"
        fast_id = f"{uid}:xingchiapi/gpt-6.1-sol-fast"
        assert sol_id in saved["available_models"].values()
        assert fast_id in saved["available_models"].values()
        assert list(saved["all_models"].values()).count(sol_id) == 1
        assert saved["model_provider_keys"][sol_id] == "xingchiapi"
        assert saved["model_provider_keys"][fast_id] == "xingchiapi"
        assert any(
            entry["key"] == "xingchiapi" and "第三方" in entry["label"]
            for entry in saved["allowlist_provider_catalog"]
        )
        # 显式目录窗口 → source="third_party_catalog"（非官方查询，is_fallback=True），未声明窗口 → source="default"
        assert saved["catalog_discovery"]["status"] == "ok"
        assert saved["catalog_discovery"]["model_count"] == 2
        assert saved["provider_catalog_status"]["xingchiapi"]["model_count"] == 2
        assert saved["provider_catalog_status"]["xingchiapi"]["error"] is None
        assert saved["model_context_window_info"][sol_id]["tokens"] == 400000
        assert saved["model_context_window_info"][sol_id]["source"] == "third_party_catalog"
        assert saved["model_context_window_info"][sol_id]["is_fallback"] is True
        assert saved["model_context_window_info"][fast_id]["source"] == "default"
        assert saved["model_context_window_info"][fast_id]["is_fallback"] is True

        # 显式目录推理档位生效，未声明模型仍为空
        assert saved["model_thinking_strengths"]["xingchiapi/gpt-6.1-sol"] == ["low", "high"]
        assert saved["model_thinking_strengths"]["xingchiapi/gpt-6.1-sol-fast"] == []
        assert thinking_kwargs_smart(sol_id) == {"reasoning_effort": "high"}
        assert thinking_kwargs_smart(fast_id) == {}

        # 未验证模型即便目录含 input_modalities 也不自动声明 Flops 视觉已支持
        assert "xingchiapi/gpt-6.1-sol" not in saved["model_capabilities"]

        # 跨用户隔离：other_uid 看不到 uid 发现的模型
        other_payload = catalog.get_model_config_payload(other_uid)
        assert f"{other_uid}:xingchiapi/gpt-6.1-sol-fast" not in other_payload["all_models"].values()

        # 显式刷新端点 POST /api/models/provider_models/refresh
        next_response["body"] = {"object": "list", "data": [{"id": "gpt-6.1-sol"}, {"id": "gpt-6.1-extra"}]}
        refreshed = asyncio.run(api.refresh_provider_models({"provider": "xingchiapi"}, uid))
        assert refreshed["discovered_model_count"] == 2
        assert refreshed["source_format"] == "openai"
        assert f"{uid}:xingchiapi/gpt-6.1-extra" in refreshed["all_models"].values()

        # 更换 key 时若目录拉取失败：保存不失败，回传 catalog_discovery.status=="failed"，清空旧 key 发现的 extra，至少保底 gpt-6.1-sol
        next_response["raise"] = True
        rotated = asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": "sk-xc-rotated-1234"}, uid))
        assert rotated["provider_key_status"]["xingchiapi"]["hint"] == "••••1234"
        assert rotated["catalog_discovery"]["status"] == "failed"
        assert rotated["catalog_discovery"]["error"] == "catalog_unavailable"
        assert rotated["provider_catalog_status"]["xingchiapi"]["error"] == "catalog_unavailable"
        assert f"{uid}:xingchiapi/gpt-6.1-extra" not in rotated["all_models"].values()
        assert f"{uid}:xingchiapi/gpt-6.1-sol" in rotated["available_models"].values()
        assert rotated["model_context_window_info"][sol_id]["source"] == "default"

        # 清除 key → 同步清除缓存目录
        cleared = asyncio.run(api.set_provider_key({"provider": "xingchiapi", "api_key": ""}, uid))
        assert "xingchiapi" not in cleared["provider_key_status"]
        assert xingchiapi_responses.cached_models(uid) == []
    finally:
        user_provider_keys.delete_user_provider_key(uid, "xingchiapi")


def test_xingchiapi_responses_multiturn_tools_headers_and_native_history(monkeypatch: pytest.MonkeyPatch):
    """验证 Responses 流式工具调用、多轮 NativeHistory 加密思考回放、无第三方内部头、无静默回落。"""
    uid = "test-xc-multiturn"
    owned = f"{uid}:xingchiapi/gpt-6.1-sol"
    user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-tools-key")
    captured_posts: List[Dict[str, Any]] = []

    turn_events = [
        # 第一轮：思考摘要 + encrypted_content + function_call（超长 call_id）
        [
            {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "先查询工具"},
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "rs_turn1",
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": "先查询工具"}],
                    "encrypted_content": "enc_blob_turn_1_opaque",
                },
            },
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {
                    "id": "fc_turn1",
                    "type": "function_call",
                    "call_id": "call_" + "x" * 80,
                    "name": "read_file",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "output_index": 1,
                "item_id": "fc_turn1",
                "delta": '{"path":"/tmp/demo.txt"}',
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "id": "fc_turn1",
                    "type": "function_call",
                    "call_id": "call_" + "x" * 80,
                    "name": "read_file",
                    "arguments": '{"path":"/tmp/demo.txt"}',
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 120, "output_tokens": 35, "total_tokens": 155},
                    "output": [
                        {
                            "id": "rs_turn1",
                            "type": "reasoning",
                            "status": "completed",
                            "summary": [{"type": "summary_text", "text": "先查询工具"}],
                            "encrypted_content": "enc_blob_turn_1_opaque",
                        },
                        {
                            "id": "fc_turn1",
                            "type": "function_call",
                            "call_id": "call_" + "x" * 80,
                            "name": "read_file",
                            "arguments": '{"path":"/tmp/demo.txt"}',
                        },
                    ],
                },
            },
        ],
        # 第二轮：消费 tool output 后给出最终文本答复
        [
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "文件内容为 OK。"},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {"input_tokens": 200, "output_tokens": 12, "total_tokens": 212},
                    "output": [
                        {
                            "id": "msg_turn2",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "文件内容为 OK。"}],
                        }
                    ],
                },
            },
        ],
    ]

    class FakeAsyncResponse:
        def __init__(self, events: List[Dict[str, Any]]) -> None:
            self.status_code = 200
            self.headers = {"content-type": "text/event-stream"}
            self._events = events

        async def __aenter__(self) -> "FakeAsyncResponse":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def aiter_lines(self) -> AsyncGenerator[str, None]:
            for ev in self._events:
                yield "data: " + json.dumps(ev, ensure_ascii=False)
            yield "data: [DONE]"

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            self._init_kwargs = kwargs

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def stream(self, method: str, url: str, json: Dict[str, Any], headers: Dict[str, str]):
            idx = len(captured_posts)
            captured_posts.append({
                "method": method,
                "url": url,
                "json": json,
                "headers": dict(headers),
                "init": dict(self._init_kwargs),
            })
            return FakeAsyncResponse(turn_events[idx])

    monkeypatch.setattr(responses_backend.httpx, "AsyncClient", FakeAsyncClient)

    async def run_two_turns() -> None:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ]
        # Turn 1
        lm_model, lm_kw = aux.get_litellm_model_and_kwargs(owned)
        cfg = responses_backend.backend_for_completion_kwargs(lm_kw)
        assert cfg is xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG
        stream1 = await responses_backend.open_responses_stream(
            cfg,
            model=lm_model,
            messages=[{"role": "user", "content": "请读取 /tmp/demo.txt"}],
            tools=tools,
            tool_choice="auto",
            max_tokens=1024,
            temperature=0.7,  # 推理模型应剥除 temperature
            **lm_kw,
        )
        chunks1 = [c async for c in stream1]
        assert any(isinstance(c, ReasoningStreamChunk) and "先查询工具" in c.text for c in chunks1)
        tool_chunks = [c for c in chunks1 if isinstance(c, ToolCallStreamChunk)]
        assert len(tool_chunks) >= 1
        finish1 = next(c for c in chunks1 if isinstance(c, FinishStreamChunk))
        assert finish1.reason == "tool_calls"
        response_items = list(getattr(finish1, "output_items", ()) or ())
        assert len(response_items) == 2

        # 验证第一轮 POST 载荷与请求头
        post1 = captured_posts[0]
        assert post1["url"] == "https://api.xingchiapi.com/v1/responses"
        assert post1["headers"] == {
            "Authorization": "Bearer sk-xc-tools-key",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": xingchiapi_responses.XINGCHIAPI_CLIENT_USER_AGENT,
            "originator": "codex_cli_rs",
        }
        assert post1["init"]["trust_env"] is False
        assert post1["json"]["model"] == "gpt-6.1-sol"
        assert post1["json"]["store"] is False
        assert post1["json"]["instructions"] == "You are a helpful assistant."
        assert post1["json"]["max_output_tokens"] == 1024
        assert "temperature" not in post1["json"]
        assert "reasoning.encrypted_content" in post1["json"]["include"]
        assert post1["json"]["tools"][0]["type"] == "function"
        assert post1["json"]["tools"][0]["name"] == "read_file"

        # 打包/解包 NativeHistory（走产品层加密契约）
        long_call_id = "call_" + "x" * 80
        assistant_msg = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": long_call_id,
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"/tmp/demo.txt"}'},
                }
            ],
        }
        packed = responses_metadata.pack_history(
            assistant_msg, response_items, user_id=uid, model=owned, encrypted=False, k_conv=None
        )
        assistant_msg_with_meta = {**assistant_msg, "metadata": {"responses_history": packed}}
        projected = responses_metadata.add_projection_markers([assistant_msg], [assistant_msg_with_meta], owned)
        assert "_responses_history_key" in projected[0]
        native = responses_metadata.unpack_history(assistant_msg_with_meta, user_id=uid, model=owned, k_conv=None)
        assert native is not None

        # Turn 2：带 NativeHistory + function_call_output 回传
        stream2 = await responses_backend.open_responses_stream(
            cfg,
            model=lm_model,
            messages=[
                {"role": "system", "content": "You are Flops."},
                {"role": "user", "content": "请读取 /tmp/demo.txt"},
                {**assistant_msg, "_responses_history": native},
                {"role": "tool", "tool_call_id": long_call_id, "content": "OK"},
            ],
            tools=tools,
            **lm_kw,
        )
        chunks2 = [c async for c in stream2]
        texts = "".join(c.text for c in chunks2 if isinstance(c, TextStreamChunk))
        assert texts == "文件内容为 OK。"

        post2 = captured_posts[1]
        assert post2["json"]["instructions"] == "You are Flops."
        inp = post2["json"]["input"]
        types = [item["type"] for item in inp]
        assert types == ["message", "reasoning", "function_call", "function_call_output"]
        # id 与 status 均已剥除；超长 call_id 在 function_call 与 function_call_output 两侧一致哈希至 64 字符
        assert "id" not in inp[1] and "status" not in inp[1]
        assert inp[1]["encrypted_content"] == "enc_blob_turn_1_opaque"
        assert "id" not in inp[2]
        assert len(inp[2]["call_id"]) == 64
        assert inp[2]["call_id"] == inp[3]["call_id"]
        assert inp[3]["output"] == "OK"

    try:
        asyncio.run(run_two_turns())
    finally:
        user_provider_keys.delete_user_provider_key(uid, "xingchiapi")


def test_xingchiapi_auxiliary_tasks_stay_on_user_key_and_backend(monkeypatch: pytest.MonkeyPatch):
    uid = "test-xc-aux"
    main_model = f"{uid}:xingchiapi/gpt-6.1-sol"
    user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-aux-only")
    try:
        assert aux.uses_custom_backend_for_auxiliary(main_model) is True
        for purpose in ("web_read", "title", "recall", "sensitive"):
            aux_id = aux.auxiliary_task_model_id(main_model, purpose)  # type: ignore[arg-type]
            assert aux_id == main_model
            bundle = aux.auxiliary_task_litellm_bundle(main_model, purpose)  # type: ignore[arg-type]
            assert bundle.logical_model_id == main_model
            assert bundle.api_key == "sk-xc-aux-only"
            assert bundle.api_base == xingchiapi_responses.XINGCHIAPI_API_BASE

        # test_provider_api_key 端到端走真实 responses_backend SSE 解析（仅 mock httpx）
        seen_posts: List[Dict[str, Any]] = []
        seen_gets: List[Dict[str, Any]] = []
        mock_state: Dict[str, Any] = {
            "get_status": 200,
            "get_body": {"models": [{"slug": "gpt-6.1-sol", "visibility": "list"}]},
            "post_status": 200,
            "post_events": [
                {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "thinking"},
                {
                    "type": "response.incomplete",
                    "response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
                },
            ],
            "post_error_body": "",
        }

        class FakeSyncResp:
            def __init__(self, status_code: int, body: Any) -> None:
                self.status_code = status_code
                self.headers = {"content-type": "application/json"}
                self._body = json.dumps(body).encode("utf-8")

            def __enter__(self) -> "FakeSyncResp":
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def iter_bytes(self):
                yield self._body

        class FakeSyncClient:
            def __init__(self, **_kw: Any) -> None:
                pass

            def __enter__(self) -> "FakeSyncClient":
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def stream(self, method: str, url: str, headers: Dict[str, str]):
                seen_gets.append({"method": method, "url": url, "headers": dict(headers)})
                return FakeSyncResp(mock_state["get_status"], mock_state["get_body"])

        class FakeAsyncResp:
            def __init__(self) -> None:
                self.status_code = mock_state["post_status"]
                self.headers = {"content-type": "text/event-stream" if self.status_code == 200 else "text/html"}

            async def __aenter__(self) -> "FakeAsyncResp":
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

            async def aread(self) -> bytes:
                return str(mock_state["post_error_body"]).encode("utf-8")

            async def aiter_lines(self) -> AsyncGenerator[str, None]:
                for ev in mock_state["post_events"]:
                    yield "data: " + json.dumps(ev, ensure_ascii=False)
                yield "data: [DONE]"

        class FakeAsyncClient:
            def __init__(self, **_kw: Any) -> None:
                pass

            async def __aenter__(self) -> "FakeAsyncClient":
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

            def stream(self, method: str, url: str, json: Dict[str, Any], headers: Dict[str, str]):
                seen_posts.append({"method": method, "url": url, "json": dict(json), "headers": dict(headers)})
                return FakeAsyncResp()

        monkeypatch.setattr(xingchiapi_responses.httpx, "Client", FakeSyncClient)
        monkeypatch.setattr(responses_backend.httpx, "AsyncClient", FakeAsyncClient)

        # Case 1: 推理模型在上限内仅返回 reasoning summary + response.incomplete(max_output_tokens) 仍判连通成功
        ok, msg = aux.test_provider_api_key("xingchiapi", "sk-xc-probe-key", timeout=5)
        assert ok is True
        assert "连接成功" in msg
        assert len(seen_posts) == 1
        assert seen_posts[0]["json"]["model"] == "gpt-6.1-sol"
        assert seen_posts[0]["json"]["max_output_tokens"] == 256

        # Case 2: 用户 Key 不含 gpt-6.1-sol 仅含其他 slug 时自动改测首个发现模型
        mock_state["get_body"] = {"object": "list", "data": [{"id": "custom-model-x"}]}
        mock_state["post_events"] = [
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "ok"},
            {"type": "response.completed", "response": {"status": "completed", "output": []}},
        ]
        ok2, msg2 = aux.test_provider_api_key("xingchiapi", "sk-xc-other-model", timeout=5)
        assert ok2 is True
        assert "连接成功" in msg2
        assert seen_posts[-1]["json"]["model"] == "custom-model-x"

        # Case 3: 上游 /v1/models 401 时零 token 即时失败，不发 /v1/responses
        posts_before = len(seen_posts)
        mock_state["get_status"] = 401
        ok3, msg3 = aux.test_provider_api_key("xingchiapi", "sk-xc-bad-auth", timeout=5)
        assert ok3 is False
        assert "鉴权失败" in msg3
        assert len(seen_posts) == posts_before

        # Case 4: 上游 500 返回含密钥回显的 HTML 时被 safe_error 清洗，不泄露密钥与 HTML
        mock_state["get_status"] = 502
        mock_state["post_status"] = 500
        mock_state["post_error_body"] = "<html>Bearer sk-xc-secret-echo-999</html>"
        ok4, msg4 = aux.test_provider_api_key("xingchiapi", "sk-xc-secret-echo-999", timeout=5)
        assert ok4 is False
        assert "sk-xc-secret-echo-999" not in msg4
        assert "<html" not in msg4
    finally:
        user_provider_keys.delete_user_provider_key(uid, "xingchiapi")


def test_xingchiapi_network_proxy_overseas_and_domestic(monkeypatch: pytest.MonkeyPatch):
    # 默认海外域名 api.xingchiapi.com → resolve_use_proxy True（国内配 PROXY_URL 走代理，海外无 PROXY_URL 自然直连）
    monkeypatch.delenv("FLOPS_XINGCHIAPI_USE_PROXY", raising=False)
    assert xingchiapi_responses.resolve_use_proxy("https://api.xingchiapi.com/v1") is True
    assert xingchiapi_responses.resolve_use_proxy("http://127.0.0.1:8080/v1") is False
    assert xingchiapi_responses.resolve_use_proxy("https://api.aliyun.com/v1") is False

    # 显式环境变量覆盖
    monkeypatch.setenv("FLOPS_XINGCHIAPI_USE_PROXY", "0")
    assert xingchiapi_responses.resolve_use_proxy("https://api.xingchiapi.com/v1") is False
    monkeypatch.setenv("FLOPS_XINGCHIAPI_USE_PROXY", "1")
    assert xingchiapi_responses.resolve_use_proxy("http://127.0.0.1:8080/v1") is True

    # 目录 URL 解析：默认 /models，支持相对路径 /v1/models 与完整 URL
    monkeypatch.delenv("XINGCHIAPI_MODEL_CATALOG_URL", raising=False)
    assert xingchiapi_responses.resolve_catalog_url("https://api.xingchiapi.com/v1") == "https://api.xingchiapi.com/v1/models"
    monkeypatch.setenv("XINGCHIAPI_MODEL_CATALOG_URL", "/v1/models")
    assert xingchiapi_responses.resolve_catalog_url("https://api.xingchiapi.com/v1") == "https://api.xingchiapi.com/v1/models"
    monkeypatch.setenv("XINGCHIAPI_MODEL_CATALOG_URL", "https://api.xingchiapi.com/v1/codex/models")
    assert xingchiapi_responses.resolve_catalog_url("https://api.xingchiapi.com/v1") == "https://api.xingchiapi.com/v1/codex/models"


def test_xingchiapi_cross_tenant_context_usage_isolation():
    """阻断回归：用户 B 查看含 alice:xingchiapi/* 的会话时绝不读取 Alice 的私有发现目录窗口。"""
    alice = "test-xc-tenant-alice"
    bob = "test-xc-tenant-bob"
    secret_model = f"{alice}:xingchiapi/secret-private-model"
    user_provider_keys.set_user_provider_key(alice, "xingchiapi", "sk-xc-alice-tenant-key")
    try:
        xingchiapi_responses.store_user_models(
            alice,
            [{"slug": "secret-private-model", "display_name": "Secret", "context_window": 512_000}],
            source_format="codex",
        )
        conv = {
            "id": "conv-tenant-check",
            "message_count": 2,
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello", "metadata": {"llm": {"model": secret_model, "prompt_tokens": 100}}},
            ],
        }
        bob_view = context_usage.context_usage_for_api(
            conv, user_id=bob, conversation_id="conv-tenant-check", selected_model_id=secret_model
        )
        assert bob_view["window"]["source"] == "default"
        assert bob_view["window"]["is_fallback"] is True
        assert bob_view["window"]["tokens"] != 512_000

        alice_view = context_usage.context_usage_for_api(
            conv, user_id=alice, conversation_id="conv-tenant-check", selected_model_id=secret_model
        )
        assert alice_view["window"]["tokens"] == 512_000
        assert alice_view["window"]["source"] == "third_party_catalog"
        assert alice_view["window"]["is_fallback"] is True
    finally:
        user_provider_keys.delete_user_provider_key(alice, "xingchiapi")


def test_xingchiapi_unknown_pricing_never_marks_free_in_metering():
    """阻断回归：未收录价目的星驰模型在计量结果中为 estimated_cost_usd=None + price_unknown=True，绝不标为 0.0 免费。"""
    xc_model = "alice:xingchiapi/gpt-6.1-sol"
    assert has_known_price(catalog.MODEL_PRICE_REFERENCE, xc_model) is False
    assert has_known_price(catalog.MODEL_PRICE_REFERENCE, "flops/qwen3:8b") is True
    assert has_known_price(catalog.MODEL_PRICE_REFERENCE, "alice:openai/gpt-6.2-sol") is True

    tracker = ConversationUsageTracker(catalog.MODEL_PRICE_REFERENCE)
    tracker.add_step(xc_model, {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500})
    delta = tracker.to_dict()
    assert delta["estimated_cost_usd"] is None
    assert delta["price_unknown"] is True
    assert delta["by_model"][xc_model]["estimated_cost_usd"] is None
    assert delta["by_model"][xc_model]["price_unknown"] is True

    merged = merge_usage_stats(None, delta, catalog.MODEL_PRICE_REFERENCE)
    assert merged["estimated_cost_usd"] is None
    assert merged["price_unknown"] is True
    assert merged["by_model"][xc_model]["estimated_cost_usd"] is None

    # 混合已知价模型 + 未知价星驰模型：保留已知部分估算并显式标 price_unknown=True
    mixed_tracker = ConversationUsageTracker(catalog.MODEL_PRICE_REFERENCE)
    mixed_tracker.add_step("alice:openai/gpt-6.2-sol", {"prompt_tokens": 1000, "completion_tokens": 500})
    mixed_tracker.add_step(xc_model, {"prompt_tokens": 1000, "completion_tokens": 500})
    mixed = mixed_tracker.to_dict()
    assert isinstance(mixed["estimated_cost_usd"], float) and mixed["estimated_cost_usd"] > 0
    assert mixed["price_unknown"] is True
    assert mixed["by_model"][xc_model]["estimated_cost_usd"] is None
    assert mixed["by_model"]["alice:openai/gpt-6.2-sol"]["estimated_cost_usd"] > 0


def test_xingchiapi_refresh_never_returns_401_and_cas_prevents_concurrent_overwrite(monkeypatch: pytest.MonkeyPatch):
    """阻断回归：刷新接口绝不返回 401（防撞 Flops 登录态）；并发换 Key/删 Key 时慢请求绝不覆盖新缓存。"""
    uid = "test-xc-refresh-cas"
    try:
        # 1) 未配置 Key 时返回 400（而非 401）
        with pytest.raises(HTTPException) as exc_missing:
            asyncio.run(api.refresh_provider_models({"provider": "xingchiapi"}, uid))
        assert exc_missing.value.status_code == 400
        assert exc_missing.value.detail == "missing_api_key"

        # 2) 上游 /v1/models 返回 401 时映射为 422（而非 401）
        user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-key-v1")

        class Fake401Client:
            def __init__(self, **_kw: Any) -> None:
                pass

            def __enter__(self) -> "Fake401Client":
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def stream(self, _m: str, _u: str, headers: Dict[str, str]):
                resp = MagicMock()
                resp.status_code = 401
                resp.headers = {"content-type": "application/json"}
                resp.__enter__.return_value = resp
                resp.__exit__.return_value = None
                return resp

        monkeypatch.setattr(xingchiapi_responses.httpx, "Client", Fake401Client)
        with pytest.raises(HTTPException) as exc_unauth:
            asyncio.run(api.refresh_provider_models({"provider": "xingchiapi"}, uid))
        assert exc_unauth.value.status_code == 422
        assert exc_unauth.value.detail == "catalog_unauthorized"

        # 3) 并发 CAS：fetch_models(key_v1) 期间用户并发换成了 key_v2 并缓存了 v2 目录，慢 v1 绝不可覆盖 v2
        def slow_fetch_rotating(api_key: str, **_kw: Any):
            if api_key == "sk-xc-key-v1":
                # 模拟外网耗时期间并发换 Key 并写入 v2 缓存
                user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-key-v2")
                xingchiapi_responses.store_user_models(
                    uid,
                    [{"slug": "v2-only-model", "display_name": "V2 Model"}],
                    source_format="openai",
                    key_digest=xingchiapi_responses._key_digest("sk-xc-key-v2"),
                )
                return ([{"slug": "stale-v1-model", "display_name": "Stale V1"}], "openai")
            return ([{"slug": "v2-only-model", "display_name": "V2 Model"}], "openai")

        monkeypatch.setattr(xingchiapi_responses, "fetch_models", slow_fetch_rotating)
        with pytest.raises(xingchiapi_responses.XingchiCatalogError) as exc_cas:
            xingchiapi_responses.refresh_user_models(uid, "sk-xc-key-v1")
        assert exc_cas.value.code == "provider_key_changed"
        assert exc_cas.value.status == 409
        slugs = [m["slug"] for m in xingchiapi_responses.cached_models(uid)]
        assert slugs == ["v2-only-model"]

        # 4) 同 Key 瞬时失败保留上次成功目录
        def transient_fail(_api_key: str, **_kw: Any):
            raise xingchiapi_responses.XingchiCatalogError("catalog_unavailable", 502)

        monkeypatch.setattr(xingchiapi_responses, "fetch_models", transient_fail)
        with pytest.raises(xingchiapi_responses.XingchiCatalogError):
            xingchiapi_responses.refresh_user_models(uid, "sk-xc-key-v2")
        assert [m["slug"] for m in xingchiapi_responses.cached_models(uid)] == ["v2-only-model"]
        assert xingchiapi_responses.catalog_status(uid)["error"] == "catalog_unavailable"
    finally:
        user_provider_keys.delete_user_provider_key(uid, "xingchiapi")


def test_xingchiapi_non_openai_slug_allows_sampling_without_forced_encrypted_include():
    """第三方目录返回非 OpenAI 推理 slug 时，不强制塞入 reasoning.encrypted_content 且允许 temperature。"""
    payload, _ = responses_backend.build_responses_payload(
        {
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.4,
        },
        xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG,
    )
    assert payload["temperature"] == 0.4
    assert "include" not in payload


def test_xingchiapi_account_usage_aggregation_unknown_and_mixed():
    """B1 阻断回归：账号级按日/按月用量汇总必须透出未知价目（None + price_unknown=True），
    混合已知价 + 未知价时保留已知部分估算并标 price_unknown=True，且不影响已知免费模型。"""
    from datetime import datetime, timezone
    from agent.usage_system.aggregation import (
        _event_key,
        accumulate_user_usage_for_request,
        fetch_user_usage_summary,
    )
    from infra import redis_clients

    r = redis_clients.redis_client_user
    assert r is not None
    uid = "test-xc-usage-agg"
    xc_model = f"{uid}:xingchiapi/gpt-6.1-sol"
    oa_model = f"{uid}:openai/gpt-6.2-sol"
    free_model = "flops/qwen3:8b"
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    try:
        r.delete(_event_key(uid))
        r.set(f"user_timezone:{uid}", "UTC")

        # Day 1 (2026-12-13): 纯未知价目星驰模型
        accumulate_user_usage_for_request(
            r,
            uid,
            catalog.MODEL_PRICE_REFERENCE,
            {
                "prompt_tokens": 40_000,
                "completion_tokens": 20_000,
                "total_tokens": 60_000,
                "by_model": {xc_model: {"prompt_tokens": 40_000, "completion_tokens": 20_000}},
            },
            now=datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc),
        )
        # Day 2 (2026-12-14): 混合（先未知价后已知价）
        accumulate_user_usage_for_request(
            r,
            uid,
            catalog.MODEL_PRICE_REFERENCE,
            {
                "prompt_tokens": 10_000,
                "completion_tokens": 5_000,
                "total_tokens": 15_000,
                "by_model": {xc_model: {"prompt_tokens": 10_000, "completion_tokens": 5_000}},
            },
            now=datetime(2026, 12, 14, 9, 0, 0, tzinfo=timezone.utc),
        )
        accumulate_user_usage_for_request(
            r,
            uid,
            catalog.MODEL_PRICE_REFERENCE,
            {
                "prompt_tokens": 2_000,
                "completion_tokens": 1_000,
                "total_tokens": 3_000,
                "by_model": {oa_model: {"prompt_tokens": 2_000, "completion_tokens": 1_000}},
            },
            now=datetime(2026, 12, 14, 11, 0, 0, tzinfo=timezone.utc),
        )
        # Day 3 (2026-12-15): 纯已知免费模型
        accumulate_user_usage_for_request(
            r,
            uid,
            catalog.MODEL_PRICE_REFERENCE,
            {
                "prompt_tokens": 500,
                "completion_tokens": 200,
                "total_tokens": 700,
                "by_model": {free_model: {"prompt_tokens": 500, "completion_tokens": 200}},
            },
            now=datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc),
        )

        summary = fetch_user_usage_summary(r, uid, 5, now=now)
        by_date = {row["date"]: row for row in summary["daily"]}

        # 纯未知日：estimated_cost_usd 必须为 None 且 price_unknown=True
        d13 = by_date["2026-12-13"]
        assert d13["has_data"] is True
        assert d13["total_tokens"] == 60_000
        assert d13["estimated_cost_usd"] is None
        assert d13["price_unknown"] is True
        assert d13["by_model"][xc_model]["estimated_cost_usd"] is None
        assert d13["by_model"][xc_model]["price_unknown"] is True

        # 混合日：保留已知模型正数估算且 price_unknown=True
        d14 = by_date["2026-12-14"]
        assert isinstance(d14["estimated_cost_usd"], float) and d14["estimated_cost_usd"] > 0
        assert d14["price_unknown"] is True
        assert d14["by_model"][xc_model]["estimated_cost_usd"] is None
        assert d14["by_model"][xc_model]["price_unknown"] is True
        assert isinstance(d14["by_model"][oa_model]["estimated_cost_usd"], float)
        assert d14["by_model"][oa_model]["estimated_cost_usd"] > 0
        assert "price_unknown" not in d14["by_model"][oa_model]

        # 纯已知免费日：保持 0.0 且不带 price_unknown
        d15 = by_date["2026-12-15"]
        assert d15["estimated_cost_usd"] == 0.0
        assert "price_unknown" not in d15

        # 月汇总（混合）：保留已知模型正数成本 + price_unknown=True
        dec_month = [m for m in summary["monthly_totals"] if m["month"] == "2026-12"][0]
        assert dec_month["estimated_cost_usd"] == d14["estimated_cost_usd"]
        assert dec_month["price_unknown"] is True

        # 单独验证纯未知月汇总（无已知付费记录）→ estimated_cost_usd is None & price_unknown=True
        r.delete(_event_key(uid))
        accumulate_user_usage_for_request(
            r,
            uid,
            catalog.MODEL_PRICE_REFERENCE,
            {
                "prompt_tokens": 5_000,
                "completion_tokens": 1_000,
                "total_tokens": 6_000,
                "by_model": {xc_model: {"prompt_tokens": 5_000, "completion_tokens": 1_000}},
            },
            now=datetime(2026, 12, 15, 9, 0, 0, tzinfo=timezone.utc),
        )
        pure_summary = fetch_user_usage_summary(r, uid, 3, now=now)
        pure_month = [m for m in pure_summary["monthly_totals"] if m["month"] == "2026-12"][0]
        assert pure_month["estimated_cost_usd"] is None
        assert pure_month["price_unknown"] is True
    finally:
        r.delete(_event_key(uid), f"user_timezone:{uid}")


def test_xingchiapi_read_side_key_digest_and_rotation_cache_invalidation():
    """B2 阻断回归：换 Key 立即清空旧缓存，且读侧校验 key_digest 拒绝任何过期/无指纹缓存。"""
    from infra import redis_clients

    uid = "test-xc-read-digest"
    try:
        user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-key-alpha")
        xingchiapi_responses.store_user_models(
            uid,
            [{"slug": "alpha-only", "display_name": "Alpha Only", "context_window": 320_000}],
            source_format="codex",
        )
        assert [m["slug"] for m in xingchiapi_responses.cached_models(uid)] == ["alpha-only"]
        assert xingchiapi_responses.catalog_status(uid)["model_count"] == 1
        assert xingchiapi_responses.model_window_info(f"{uid}:xingchiapi/alpha-only")["tokens"] == 320_000

        # 1) 直接轮换 Key（不调 refresh）：旧 Key 目录必须立即失效
        user_provider_keys.set_user_provider_key(uid, "xingchiapi", "sk-xc-key-beta")
        assert xingchiapi_responses.cached_models(uid) == []
        assert xingchiapi_responses.catalog_status(uid)["model_count"] == 0
        assert xingchiapi_responses.model_window_info(f"{uid}:xingchiapi/alpha-only")["source"] == "default"

        # 2) 即使 Redis 中被写入带旧指纹或缺失指纹的脏记录，读侧也绝不返回
        r = redis_clients.redis_client_user
        assert r is not None
        r.set(
            xingchiapi_responses._catalog_redis_key(uid),
            json.dumps({
                "models": [{"slug": "stale-alpha", "display_name": "Stale Alpha", "context_window": 300_000}],
                "models_at": 1700000000,
                "source_format": "codex",
                "key_digest": xingchiapi_responses._key_digest("sk-xc-key-alpha"),
                "catalog_error": "old_err",
            }),
        )
        assert xingchiapi_responses.cached_models(uid) == []
        st = xingchiapi_responses.catalog_status(uid)
        assert st["model_count"] == 0
        assert st["error"] is None
        assert st["models_at"] is None
        assert xingchiapi_responses.model_window_info(f"{uid}:xingchiapi/stale-alpha")["source"] == "default"

        # 缺少 key_digest 字段的遗留记录同样拒绝
        r.set(
            xingchiapi_responses._catalog_redis_key(uid),
            json.dumps({
                "models": [{"slug": "untagged-legacy", "display_name": "Untagged"}],
                "models_at": 1700000000,
            }),
        )
        assert xingchiapi_responses.cached_models(uid) == []
        assert xingchiapi_responses.catalog_status(uid)["model_count"] == 0
    finally:
        user_provider_keys.delete_user_provider_key(uid, "xingchiapi")


def test_xingchiapi_probe_error_codes_strict_incomplete_and_budget(monkeypatch: pytest.MonkeyPatch):
    """复核第三节回归：探活保留 SSE response.failed 机器码、拒绝 0 输出空 incomplete、接受有产出的推理 incomplete、并遵守总超时预算。"""
    # 让 /v1/models 走非鉴权回退，集中测试 /v1/responses 探活路径
    def _no_catalog(_key: str, **_kw: Any):
        raise xingchiapi_responses.XingchiCatalogError("catalog_unavailable", 502)

    monkeypatch.setattr(xingchiapi_responses, "fetch_models", _no_catalog)

    sse_events: List[Dict[str, Any]] = []
    seen_timeouts: List[float] = []

    class FakeSseResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def __aenter__(self) -> "FakeSseResp":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def aiter_lines(self) -> AsyncGenerator[str, None]:
            for ev in sse_events:
                yield "data: " + json.dumps(ev, ensure_ascii=False)
            yield "data: [DONE]"

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            timeout_obj = kwargs.get("timeout")
            if isinstance(timeout_obj, httpx.Timeout) and timeout_obj.read is not None:
                seen_timeouts.append(float(timeout_obj.read))

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def stream(self, _m: str, _u: str, **_kw: Any):
            return FakeSseResp()

    monkeypatch.setattr(responses_backend.httpx, "AsyncClient", FakeAsyncClient)

    # 1) SSE response.failed: insufficient_quota → 保留机器码，绝不降级成 upstream_request_failed
    sse_events[:] = [
        {
            "type": "response.failed",
            "response": {
                "status": "failed",
                "error": {"code": "insufficient_quota", "message": "sk-secret-do-not-echo quota exceeded"},
            },
        }
    ]
    ok1, msg1 = xingchiapi_responses.probe_api_key("sk-xc-probe-1", timeout=30.0)
    assert ok1 is False
    assert msg1 == "星驰 API: insufficient_quota"
    assert "sk-secret-do-not-echo" not in msg1
    # 单一总超时上限 <= 20s（低于桌面端 30s 超时）
    assert seen_timeouts and seen_timeouts[-1] <= 20.0

    # 2) 空 response.incomplete(max_output_tokens)（0 正文、0 思考摘要、0 output_tokens）→ 必须判失败！
    sse_events[:] = [
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 5, "output_tokens": 0, "total_tokens": 5},
                "output": [],
            },
        }
    ]
    ok2, msg2 = xingchiapi_responses.probe_api_key("sk-xc-probe-2", timeout=10.0)
    assert ok2 is False
    assert msg2 == "星驰 API: empty_incomplete_response"

    # 3) 真实推理模型产出思考摘要后触达 max_output_tokens → 判连通成功
    sse_events[:] = [
        {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "thinking"},
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 10, "output_tokens": 64, "total_tokens": 74},
                "output": [],
            },
        },
    ]
    ok3, msg3 = xingchiapi_responses.probe_api_key("sk-xc-probe-3", timeout=10.0)
    assert ok3 is True
    assert "连接成功" in msg3


def test_xingchiapi_probe_observability_401_vs_403_waf_and_no_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """脱敏可观测性离线测试：区分 models/responses 阶段、401 vs 403/WAF、白名单错误码、代理模式、耗时与关联 ID，且零密钥/正文泄露。"""
    import logging

    canary_key = "sk-xc-CANARY-DO-NOT-LOG-987654"
    canary_body_secret = "SECRET_BODY_CANARY_XYZ"

    state: Dict[str, Any] = {
        "get_status": 200,
        "get_headers": {"content-type": "application/json", "x-request-id": "req-models-01"},
        "get_body": json.dumps({"object": "list", "data": [{"id": "gpt-6.1-sol"}]}).encode("utf-8"),
        "post_status": 403,
        "post_headers": {
            "content-type": "text/html; charset=utf-8",
            "cf-ray": "8f1234567890abcd-LAX",
            "cf-mitigated": "challenge",
        },
        "post_body": f"<html><title>Just a moment</title>{canary_key} {canary_body_secret}</html>".encode("utf-8"),
        "post_calls": 0,
    }

    class FakeSyncResp:
        def __init__(self) -> None:
            self.status_code = state["get_status"]
            self.headers = dict(state["get_headers"])

        def __enter__(self) -> "FakeSyncResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def iter_bytes(self):
            yield state["get_body"]

    class FakeSyncClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __enter__(self) -> "FakeSyncClient":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def stream(self, _m: str, _u: str, headers: Dict[str, str]):
            assert headers["Authorization"] == f"Bearer {canary_key}"
            return FakeSyncResp()

    class FakeAsyncResp:
        def __init__(self) -> None:
            self.status_code = state["post_status"]
            self.headers = dict(state["post_headers"])

        async def __aenter__(self) -> "FakeAsyncResp":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def aread(self) -> bytes:
            return state["post_body"]

    class FakeAsyncClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def stream(self, _m: str, _u: str, **_kw: Any):
            state["post_calls"] += 1
            return FakeAsyncResp()

    monkeypatch.setattr(xingchiapi_responses.httpx, "Client", FakeSyncClient)
    monkeypatch.setattr(responses_backend.httpx, "AsyncClient", FakeAsyncClient)

    def _diag_events() -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for rec in caplog.records:
            msg = rec.getMessage()
            if msg.startswith("XINGCHIAPI_DIAG "):
                out.append(json.loads(msg[len("XINGCHIAPI_DIAG "):]))
        return out

    all_messages: List[str] = []
    with caplog.at_level(logging.INFO, logger="flops.xingchiapi.diag"):
        # Scenario A: /v1/models 200 -> /v1/responses 403 Cloudflare/WAF HTML
        caplog.clear()
        ok_waf, msg_waf = xingchiapi_responses.probe_api_key(canary_key, timeout=10.0)
        all_messages.append(msg_waf)
        assert ok_waf is False
        assert "HTTP 403" in msg_waf
        assert "WAF" in msg_waf
        assert "不一定是 Key 无效" in msg_waf
        assert "Key 鉴权失败" not in msg_waf
        ev_a = _diag_events()
        assert len(ev_a) == 2
        assert ev_a[0]["phase"] == "models"
        assert ev_a[0]["outcome"] == "ok"
        assert ev_a[0]["http_status"] == 200
        assert ev_a[0]["upstream_request_id"] == "req-models-01"
        assert ev_a[0]["proxy_mode"] in ("proxy", "direct")
        assert isinstance(ev_a[0]["elapsed_ms"], int) and ev_a[0]["elapsed_ms"] >= 0
        assert ev_a[1]["phase"] == "responses"
        assert ev_a[1]["trace_id"] == ev_a[0]["trace_id"]
        assert ev_a[1]["http_status"] == 403
        assert ev_a[1]["content_type"] == "text/html"
        assert ev_a[1]["waf_suspected"] is True
        assert ev_a[1]["cf_ray"] == "8f1234567890abcd-LAX"
        assert ev_a[1]["probe_slug"] == "gpt-6.1-sol"
        assert f"[id:{ev_a[1]['trace_id']}]" in msg_waf

        # Scenario B: /v1/models 200 -> /v1/responses 403 JSON PERMISSION_DENIED (non-WAF)
        caplog.clear()
        state["post_status"] = 403
        state["post_headers"] = {"content-type": "application/json", "x-request-id": "req-resp-403"}
        state["post_body"] = json.dumps({
            "error": {"code": "PERMISSION_DENIED", "message": f"denied {canary_key} {canary_body_secret}"}
        }).encode("utf-8")
        ok_403, msg_403 = xingchiapi_responses.probe_api_key(canary_key, timeout=10.0)
        all_messages.append(msg_403)
        assert ok_403 is False
        assert "HTTP 403/permission_denied" in msg_403
        assert "不一定是 Key 无效" in msg_403
        assert "Key 鉴权失败" not in msg_403
        ev_b = _diag_events()
        assert ev_b[-1]["phase"] == "responses"
        assert ev_b[-1]["http_status"] == 403
        assert ev_b[-1]["safe_error_code"] == "permission_denied"
        assert ev_b[-1]["waf_suspected"] is False
        assert ev_b[-1]["upstream_request_id"] == "req-resp-403"

        # Scenario C: /v1/models 200 -> /v1/responses 401 JSON INVALID_API_KEY
        caplog.clear()
        state["post_status"] = 401
        state["post_headers"] = {"content-type": "application/json", "x-request-id": "req-resp-401"}
        state["post_body"] = json.dumps({
            "error": {"code": "INVALID_API_KEY", "message": f"bad key {canary_key} {canary_body_secret}"}
        }).encode("utf-8")
        ok_401, msg_401 = xingchiapi_responses.probe_api_key(canary_key, timeout=10.0)
        all_messages.append(msg_401)
        assert ok_401 is False
        assert "/v1/responses HTTP 401/invalid_api_key" in msg_401
        assert "Key 鉴权失败" in msg_401
        ev_c = _diag_events()
        assert ev_c[-1]["phase"] == "responses"
        assert ev_c[-1]["http_status"] == 401
        assert ev_c[-1]["safe_error_code"] == "invalid_api_key"
        assert ev_c[-1]["upstream_request_id"] == "req-resp-401"

        # Scenario D: /v1/models 403 WAF HTML short-circuits cleanly without calling /v1/responses
        caplog.clear()
        posts_before = state["post_calls"]
        state["get_status"] = 403
        state["get_headers"] = {"content-type": "text/html", "cf-ray": "9a11223344556677-SJC"}
        state["get_body"] = f"<html>blocked {canary_key} {canary_body_secret}</html>".encode("utf-8")
        ok_m403, msg_m403 = xingchiapi_responses.probe_api_key(canary_key, timeout=10.0)
        all_messages.append(msg_m403)
        assert ok_m403 is False
        assert state["post_calls"] == posts_before
        assert "/v1/models" in msg_m403
        assert "HTTP 403" in msg_m403
        assert "WAF" in msg_m403
        assert "Key 鉴权失败" not in msg_m403
        ev_d = _diag_events()
        assert len(ev_d) == 1
        assert ev_d[0]["phase"] == "models"
        assert ev_d[0]["http_status"] == 403
        assert ev_d[0]["waf_suspected"] is True
        assert ev_d[0]["cf_ray"] == "9a11223344556677-SJC"

        # 严格零泄露校验：所有返回消息与诊断日志中绝不含密钥、Authorization、Bearer 或响应正文
        combined = "\n".join(all_messages + [rec.getMessage() for rec in caplog.records])
        for forbidden in (canary_key, canary_body_secret, "Bearer", "Authorization", "<html"):
            assert forbidden not in combined


def test_xingchiapi_probe_only_direct_flag_is_scoped_and_auto_reverts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
):
    """受控直连对照：仅影响 probe_api_key，不改动全局配置或对话路由，且过期/删除标志文件后自动恢复代理。"""
    import logging
    import time

    flag_file = tmp_path / "xingchiapi_probe_direct.flag"
    seen_sync_proxies: List[Any] = []
    seen_async_proxies: List[Any] = []

    monkeypatch.setattr(xingchiapi_responses, "_probe_direct_flag_path", lambda: str(flag_file))
    monkeypatch.setattr(xingchiapi_responses, "get_proxy_url", lambda: "http://127.0.0.1:7890")
    monkeypatch.setattr(responses_backend, "get_proxy_url", lambda: "http://127.0.0.1:7890")

    class FakeSyncResp:
        status_code = 200
        headers = {"content-type": "application/json", "x-request-id": "req-m-dir"}

        def __enter__(self) -> "FakeSyncResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def iter_bytes(self):
            yield json.dumps({"object": "list", "data": [{"id": "gpt-6.1-sol"}]}).encode("utf-8")

    class FakeSyncClient:
        def __init__(self, **kwargs: Any) -> None:
            seen_sync_proxies.append(kwargs.get("proxy"))

        def __enter__(self) -> "FakeSyncClient":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def stream(self, _m: str, _u: str, **_kw: Any):
            return FakeSyncResp()

    class FakeAsyncResp:
        status_code = 403
        headers = {"content-type": "application/json", "x-request-id": "req-r-dir"}

        async def __aenter__(self) -> "FakeAsyncResp":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def aread(self) -> bytes:
            return json.dumps({"error": {"code": "client_not_allowed"}}).encode("utf-8")

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            seen_async_proxies.append(kwargs.get("proxy"))

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def stream(self, _m: str, _u: str, **_kw: Any):
            return FakeAsyncResp()

    monkeypatch.setattr(xingchiapi_responses.httpx, "Client", FakeSyncClient)
    monkeypatch.setattr(responses_backend.httpx, "AsyncClient", FakeAsyncClient)

    orig_backend_use_proxy = xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.use_proxy
    with caplog.at_level(logging.INFO, logger="flops.xingchiapi.diag"):
        # 1) 激活带 TTL 的直连对照标志 -> 两个探活阶段均走 direct（proxy=None），但不改动主配置
        flag_file.write_text(json.dumps({"use_proxy": False, "expires_at": time.time() + 600}), encoding="utf-8")
        ok1, msg1 = xingchiapi_responses.probe_api_key("sk-xc-direct-ab", timeout=10.0)
        assert ok1 is False
        assert "HTTP 403/client_not_allowed" in msg1
        assert "直连对照" in msg1
        assert seen_sync_proxies[-1] is None
        assert seen_async_proxies[-1] is None
        assert xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG.use_proxy == orig_backend_use_proxy
        events = [
            json.loads(r.getMessage()[len("XINGCHIAPI_DIAG "):])
            for r in caplog.records
            if r.getMessage().startswith("XINGCHIAPI_DIAG ")
        ]
        assert events[-2]["phase"] == "models" and events[-2]["proxy_mode"] == "direct"
        assert events[-1]["phase"] == "responses" and events[-1]["proxy_mode"] == "direct"
        assert events[-1]["probe_proxy_override"] == "direct_flag"

        # 2) 标志过期 -> 自动恢复默认代理路由
        caplog.clear()
        flag_file.write_text(json.dumps({"use_proxy": False, "expires_at": time.time() - 10}), encoding="utf-8")
        ok2, msg2 = xingchiapi_responses.probe_api_key("sk-xc-direct-ab", timeout=10.0)
        assert ok2 is False
        assert "直连对照" not in msg2
        assert seen_sync_proxies[-1] == "http://127.0.0.1:7890"
        assert seen_async_proxies[-1] == "http://127.0.0.1:7890"
        events2 = [
            json.loads(r.getMessage()[len("XINGCHIAPI_DIAG "):])
            for r in caplog.records
            if r.getMessage().startswith("XINGCHIAPI_DIAG ")
        ]
        assert events2[-1]["proxy_mode"] == "proxy"
        assert events2[-1]["probe_proxy_override"] is None


def test_xingchiapi_thinking_strength_end_to_end_openai_catalog_run_thinking_and_wire():
    """端到端回归：真实星驰 OpenAI data[] 目录（无 supported_reasoning_levels）下的思考强度展示、
    run_thinking 冻结校验、Responses 线报文下发、未知模型不编造、Codex 显式空声明覆盖与跨租户隔离。"""
    from agent.conversation_system import run_thinking

    alice = "test-xc-thinking-alice"
    bob = "test-xc-thinking-bob"
    user_provider_keys.set_user_provider_key(alice, "xingchiapi", "sk-xc-alice-thinking")
    user_provider_keys.set_user_provider_key(bob, "xingchiapi", "sk-xc-bob-thinking")
    try:
        # 1) 真实星驰 /v1/models 返回形态：OpenAI data[]，不含 supported_reasoning_levels
        openai_catalog, fmt = xingchiapi_responses.parse_models_catalog({
            "object": "list",
            "data": [
                {"id": "gpt-6.1-sol", "object": "model", "owned_by": "openai", "type": "model", "display_name": "GPT-6.1 Sol"},
                {"id": "gpt-6.1-terra", "object": "model", "owned_by": "openai", "display_name": "GPT-6.1 Terra"},
                {"id": "gpt-6.1-sol-fast", "object": "model", "display_name": "Unknown Fast Variant"},
                {"id": "claude-sonnet-4-6", "object": "model", "display_name": "Claude Sonnet"},
            ],
        })
        assert fmt == "openai"
        xingchiapi_responses.store_user_models(alice, openai_catalog, source_format=fmt)

        payload = catalog.get_model_config_payload(alice)
        strengths = payload["model_thinking_strengths"]
        assert strengths["xingchiapi/gpt-6.1-sol"] == ["low", "medium", "high", "xhigh", "max"]
        assert strengths["xingchiapi/gpt-6.1-terra"] == ["disabled", "low", "medium", "high", "xhigh", "max"]
        # 未知自定义变体与非 OpenAI 模型绝不编造档位
        assert strengths["xingchiapi/gpt-6.1-sol-fast"] == []
        assert strengths["xingchiapi/claude-sonnet-4-6"] == []

        # 2) run_thinking.capture -> get_litellm_model_and_kwargs -> Responses 线报文全链路（覆盖全部 5 档）
        sol_id = f"{alice}:xingchiapi/gpt-6.1-sol"
        sol_lm_model, sol_lm_kw = aux.get_litellm_model_and_kwargs(sol_id)
        for level in ("low", "medium", "high", "xhigh", "max"):
            sel = run_thinking.capture(sol_id, {"thinking_strength": level}, user_id=alice)
            assert sel.kwargs() == {"reasoning_effort": level}
            req_body, _ = responses_backend.chat_body_from_completion_kwargs(
                {
                    "model": sol_lm_model,
                    "messages": [{"role": "user", "content": "hi"}],
                    "temperature": 0.7,
                    **sol_lm_kw,
                    **sel.kwargs(),
                },
                xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG,
            )
            wire, _ = responses_backend.build_responses_payload(
                req_body,
                xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG,
            )
            assert wire["model"] == "gpt-6.1-sol"
            assert wire["reasoning"] == {"effort": level}
            assert "reasoning.encrypted_content" in wire["include"]
            assert "temperature" not in wire
            assert "summary" not in wire["reasoning"]

        # 3) gpt-6.1-terra 支持 disabled -> reasoning.effort="none" 且允许采样参数
        terra_id = f"{alice}:xingchiapi/gpt-6.1-terra"
        terra_lm_model, terra_lm_kw = aux.get_litellm_model_and_kwargs(terra_id)
        terra_sel = run_thinking.capture(terra_id, {"thinking_strength": "disabled"}, user_id=alice)
        assert terra_sel.kwargs() == {"reasoning_effort": "none"}
        terra_body, _ = responses_backend.chat_body_from_completion_kwargs(
            {
                "model": terra_lm_model,
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.3,
                **terra_lm_kw,
                **terra_sel.kwargs(),
            },
            xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG,
        )
        terra_wire, _ = responses_backend.build_responses_payload(
            terra_body,
            xingchiapi_responses.XINGCHIAPI_BACKEND_CONFIG,
        )
        assert terra_wire["reasoning"] == {"effort": "none"}
        assert terra_wire["temperature"] == 0.3
        assert "include" not in terra_wire

        # 4) Codex 目录显式声明 supported_reasoning_levels=[] 时必须覆盖本地已知回退，且不影响租户 Bob
        codex_empty_catalog, codex_fmt = xingchiapi_responses.parse_models_catalog({
            "models": [
                {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1 Sol", "supported_reasoning_levels": []},
            ]
        })
        assert codex_fmt == "codex"
        xingchiapi_responses.store_user_models(alice, codex_empty_catalog, source_format=codex_fmt)
        assert supported_strengths_for_model(sol_id) == []
        assert default_thinking_strength_for_model(sol_id) is None
        assert thinking_kwargs_smart(sol_id, user_strength="high") == {}

        # Bob 不受 Alice 私有 Codex 目录影响，仍按自身 OpenAI/保底目录解析 gpt-6.1-sol
        bob_sol_id = f"{bob}:xingchiapi/gpt-6.1-sol"
        assert supported_strengths_for_model(bob_sol_id) == ["low", "medium", "high", "xhigh", "max"]
        assert default_thinking_strength_for_model(bob_sol_id) == "medium"
    finally:
        user_provider_keys.delete_user_provider_key(alice, "xingchiapi")
        user_provider_keys.delete_user_provider_key(bob, "xingchiapi")





